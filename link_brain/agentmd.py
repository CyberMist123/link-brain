"""机读版 agent.md 的精简规则（2026-10-08 批次 B）。

`render.render_agent_md` 只管按节拼；这里放各节的清洗 / 去重 / 限额，全是纯函数，不读盘：
- 图片：原图目录只写一次；OCR 去二进制串 / 乱码行 / 每张图都有的水印；识图描述去掉和 OCR 重复的句子，
  和前面某张图差不多的写「同图N」。图号（图3 = image-003）照旧，问答证据身份读 vision.json 不读这里。
- 评论：去水话、按「作者回复 / 值得看 / 带图片文字」优先精选、限条数和字数；楼号 c3 / c3.1 用原编号，略去的楼不让号。
- 视频：转写合并口吃重复、长稿分段；画面文字去乱码、和转写交叉去重。
1209 她：机读版里图 11–31 整张只剩「略」是 bug——只去噪、不截字：图上文字 / 按图校对的文字 / 视频画面文字 /
评论图里的字一律全写；只有模型写的识图描述留句末安全上限，只有评论按条数和字数挑。
"""
from __future__ import annotations

import bisect
import math
import re
from pathlib import Path
from typing import Any, Callable

from . import domain
from .ocrtext import clean_ocr

# ---------------------------------------------------------------- 通用

_PUNCT = re.compile(r"[\s，。！？、,.!?；;：:“”\"'‘’（）()「」『』【】\[\]《》<>…·—\-~～*#/|]+")
_EFFECTIVE = re.compile(r"[0-9A-Za-z一-鿿぀-ヿ가-힯]")
_CJK = re.compile(r"[一-鿿぀-ヿ가-힯]")
_WORDY = re.compile(r"[A-Za-z一-鿿぀-ヿ가-힯]")


_WIDE = str.maketrans("：，。～—", ":,.--")


def _keep_between_digits(m: re.Match) -> str:
    s, gap = m.string, m.group()
    if not (s[m.start() - 1:m.start()].isdigit() and s[m.end():m.end() + 1].isdigit()):
        return ""
    return (gap.strip()[:1] or ("\n" if "\n" in gap else " ")).translate(_WIDE)


def norm(text: Any) -> str:
    """去空白和标点，比较用。夹在两个数字中间的留一个（1219）：1.5 毫升不能变成 15 毫升，1/2 勺、1-2 勺不能变成 12 勺。"""
    return _PUNCT.sub(_keep_between_digits, str(text or ""))


def junk_line(line: str) -> bool:
    """OCR 乱码 / 装饰行：二进制串、≤2 个有效字符（两个汉字的词保留）、只有数字和符号的短行。"""
    s = (line or "").strip()
    effective = _EFFECTIVE.findall(s)
    if len(effective) <= 2 and len(_CJK.findall(s)) < 2:
        return True
    if len(re.sub(r"\s", "", s)) >= 8 and re.fullmatch(r"[01\s]+", s):
        return True
    if not _WORDY.search(s):
        digits = re.sub(r"\D", "", s)
        if len(effective) <= 6:
            return True
        if len(digits) >= 8 and digits.count("0") + digits.count("1") >= 0.75 * len(digits):
            return True   # OCR 把二进制装饰认错几位（1100013100131）
    return False


_DIGIT = "0-9零〇一二两三四五六七八九十百千万亿半"
_NUM = rf"[{_DIGIT}]+(?:(?:[^\w\s]|点)[{_DIGIT}]+)*"
_NEG = r"[不没别勿未无非莫禁忌否避]|not|never|dont|cant|wont"
_NEG_RE = re.compile(_NEG, re.I)
_FACTS = re.compile(rf"{_NUM}|{_NEG}", re.I)
_NUM_TAIL = re.compile(rf"[{_DIGIT}](?:[^\w\s]|点)?$")
_NUM_HEAD = re.compile(rf"(?:[^\w\s]|点)?[{_DIGIT}]")
_CLAUSE = re.compile(r"(?<![0-9])[。！？!?；;，,、\n]+|[。！？!?；;，,、\n]+(?![0-9])")
_NEAR = 4    # 紧挨着的这么多字里有否定词（「不建议放…」「…冷藏不行」），就不是同一句


class Said:
    """已经写出来的话：归一化后连成一串，另记每个小句断在哪（看前后有没有否定词时不越过小句）。"""

    def __init__(self, text: Any = "") -> None:
        self.text, self.cuts = "", [0]
        self.add(text)

    def add(self, text: Any) -> None:
        for part in _CLAUSE.split(str(text or "")):
            n = norm(part)
            if n:
                if self.text[-1:].isdigit() and n[0].isdigit():
                    self.text += "\n"   # 「…加 1」和「5 克盐」是两句，别连成 15 克
                self.text += n
                self.cuts.append(len(self.text))

    def same(self, piece: str, start: int, end: int) -> bool:
        """text[start:end] 和 piece 说的是不是同一件事：数字、否定词逐个对得上，前后也没有被切掉的半个数字 / 否定词。"""
        here = self.text[start:end]
        left = self.text[max(self.cuts[bisect.bisect_right(self.cuts, start) - 1], start - _NEAR):start]
        right = self.text[end:min(self.cuts[bisect.bisect_left(self.cuts, end)], end + _NEAR)]
        if _NEG_RE.findall(left + here + right) != _NEG_RE.findall(piece):   # 连着前后一起找：切口可能正好在否定词中间
            return False
        if re.match(rf"[{_DIGIT}]", here) and _NUM_TAIL.search(left) or re.search(rf"[{_DIGIT}]$", here) and _NUM_HEAD.match(right):
            return False
        return _FACTS.findall(piece) == _FACTS.findall(here)


def _covered(piece: str, pool: "Said | str", threshold: int = 90, fuzzy_from: int = 4) -> bool:
    """piece（已归一化）是否已在 pool 里说过：短的只认原样包含，≥ fuzzy_from 字按 partial_ratio。
    1219：数字或否定词对不上的不算说过——「深烘…八十二度」和「浅烘…九十二度」27 个字只差 2 个，以前后一句整句被删，
    读到的是相反的参数。机读版里所有「差不多就删」的地方都走这里或 near_dup。拿不准就留着（顶多重复一句）。"""
    from rapidfuzz import fuzz
    if not piece:
        return True
    said = pool if isinstance(pool, Said) else Said(pool)
    if any(said.same(piece, m.start(), m.end()) for m in re.finditer(re.escape(piece), said.text)):
        return True
    if len(piece) < fuzzy_from or not said.text:
        return False
    best = fuzz.partial_ratio_alignment(piece, said.text, score_cutoff=threshold)
    return best is not None and said.same(piece, best.dest_start, best.dest_end)


def near_dup(n: str, kept: list[str], cutoff: int) -> bool:
    """n（已归一化）和 kept 里某一行几乎一样（ratio ≥ cutoff），而且数字、否定词逐个相同。"""
    from rapidfuzz import fuzz, process
    if n in kept:
        return True
    facts = _FACTS.findall(n)
    return any(_FACTS.findall(k) == facts for k, _, _ in process.extract(n, kept, scorer=fuzz.ratio, score_cutoff=cutoff, limit=None))


# ---------------------------------------------------------------- 图片

_TRANSCRIBE_HEAD = re.compile(r"[^。\n]*文字(?:转录|内容|如下)[^。\n]*?[:：]")
_TEXT_WORDS = ("文字", "字幕", "写着", "配文", "标题", "文案", "署名", "水印", "栏目")
_QUOTE = re.compile(r"[“\"「『]([^”\"」』]{1,80})[”\"」』]")
DESC_LIMIT = 400        # 识图描述安全上限：按句子边界截，不截半句（10-15 前是 60 字硬截，把「挎…」截在半句）
# 1209：图上文字 / 按图校对的文字 / 评论图文字原先每图 600 / 800 / 300 字、全节 3000 字的上限已撤（作者内容不截）


def image_no(asset: str) -> int | None:
    m = re.search(r"image-(\d+)", asset or "")
    return int(m.group(1)) if m else None


def asset_name(asset: str) -> str:
    return str(asset or "").rsplit("/", 1)[-1]


def ocr_lines(image: dict[str, Any]) -> list[str]:
    """一张图的 OCR 行：去统计行、乱码行，同图内重复行只留一次。段落间隔（按行框的竖向空隙判断）用空串表示。"""
    boxed = [x for x in image.get("lines") or [] if isinstance(x, dict) and str(x.get("text") or "").strip()]
    if boxed and all(isinstance(x.get("box"), (list, tuple)) and len(x["box"]) == 4 for x in boxed):
        rows = [(str(x["text"]).strip(), x["box"]) for x in boxed]
    else:
        rows = [(line.strip(), None) for line in clean_ocr(image.get("ocr")).splitlines()]
    heights = sorted(b[3] - b[1] for _, b in rows if b) or [0]
    gap_need = 1.2 * heights[len(heights) // 2]
    out: list[str] = []
    seen: set[str] = set()
    prev_bottom = None
    for s, box in rows:
        if not s or junk_line(s):
            continue
        key = norm(s)
        if not key or key in seen:
            continue
        seen.add(key)
        if box and prev_bottom is not None and out and box[1] - prev_bottom > gap_need > 0:
            out.append("")
        out.append(s)
        if box:
            prev_bottom = box[3]
    return out


def cut_sentences(text: str, limit: int) -> str:
    """按句子边界截到 limit 字以内，不截半句；第一句就超长时整句保留。截了末尾加「…（略）」。"""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    parts = [x for x in re.split(r"(?<=[。！？!?；;])", text) if x]
    out = ""
    for part in parts:
        if out and len(out) + len(part) > limit:
            return out.rstrip() + "…（略）"
        out += part
    return out


def watermarks(per_image: list[list[str]]) -> list[str]:
    """≥3 张图时，在 ≥50% 的图里都出现的短行（≤12 字）= 水印 / 栏目名。按首次出现的顺序返回原样文字。"""
    if len(per_image) < 3:
        return []
    count: dict[str, int] = {}
    first: dict[str, str] = {}
    for lines in per_image:
        for line in lines:
            if line:
                first.setdefault(norm(line), line)
        for key in {norm(x) for x in lines if x and len(x) <= 12 and norm(x)}:
            count[key] = count.get(key, 0) + 1
    need = max(2, math.ceil(len(per_image) * 0.5))
    return [line for key, line in first.items() if count.get(key, 0) >= need]


def clean_description(text: str, ocr: str) -> str:
    """识图描述去掉和 OCR 重复的部分：「图内文字转录如下：…」整段、和 OCR 几乎一样的句子、只是在复述图上文字的句子。"""
    text = str(text or "")
    said, ocr_norm = Said(ocr), norm(ocr)
    if ocr_norm:
        m = _TRANSCRIBE_HEAD.search(text)
        if m:
            text = text[: m.start()]
    kept = []
    for raw in re.split(r"(?<=[。；;])|\n", text):   # 不按！？切：引号里常有，切开就配不上引号
        sent = raw.strip()
        n = norm(sent)
        if not n:
            continue
        if ocr_norm:
            if len(n) >= 4 and _covered(n, said):
                continue
            quotes = [norm(q) for q in _QUOTE.findall(sent) if norm(q)]
            if quotes and any(w in sent for w in _TEXT_WORDS) and all(set(q) <= set(ocr_norm) for q in quotes):
                continue
        kept.append(sent)
    return "".join(kept)


def _structured_label(image: dict[str, Any]) -> tuple[str, list[str]] | None:
    """精细识别 / 按图校对的文字、表格、流程图：返回（标签, 行）；普通图片返回 None。"""
    refined = image.get("refined") or {}
    if refined.get("status") == "ok":
        label = {"table": "表格·精细识别", "diagram": "流程图·精细识别", "text": "文字·精细识别"}.get(refined.get("kind"), "精细识别")
        return label, str(refined.get("text") or "").splitlines()
    visual = image.get("visual") or {}
    if visual.get("status") == "ok" and visual.get("v") and visual.get("kind") in ("table", "diagram", "text"):
        label = {"table": "表格", "diagram": "流程图要点", "text": "文字（按图校对）"}[visual["kind"]]
        if (image.get("refine") or {}).get("status") == "pending":
            label += "，待精细识别"
        rows = str(visual.get("text") or "").splitlines()
        if visual["kind"] == "text":   # 按图校对的文字也去掉 UI 控件之类的乱码行（表格 / 流程图的行不动，分隔行要留）
            rows = [r for r in rows if not junk_line(re.sub(r"^\s*[-*]\s+", "", r))]
        return label, rows
    return None


# 1017 识图存疑（作者裁决：识不准不是故障、不进问题面板，改在机读版上标一句，让读的 AI 知道以原图为准）
DOUBT_LOW_SCORE = 0.65        # OCR 一行的信心低于它 = 这行没认准
DOUBT_RATIO = 0.5             # 留下来的字里 ≥ 一半出自没认准的行 → 「OCR 大半没认准」
DOUBT_RATIO_HANDWRITE = 0.3   # 识图自己说图上是手写字时放宽到 30%
DOUBT_MIN_CHARS = 30          # 有效字少于这么多不判（一句配文的表情包、几个字的图片不标）
DOUBT_UNREADABLE = 3          # 识图文字里 [看不清] / [无法辨认] ≥ 这么多处、
DOUBT_UNREADABLE_PER = 80     # 且平均每 80 个有效字至少一处 → 「多处看不清」（长截图里零星几处不标，文字里本来就带着标记）
_UNREADABLE = re.compile(r"\[(?:看不清|无法辨认)\]")


def ocr_garble(image: dict[str, Any]) -> tuple[float, int]:
    """OCR 没认准的比例（按有效字算）和参与计算的有效字数。

    在 junk_line 的基础上扩展：junk_line 判掉的装饰行（二进制串、键盘单字、表盘数字）只要认得很有把握就不算，
    它们机读版里本来就不出现；信心低于 DOUBT_LOW_SCORE 的行（不管是不是 junk）算「没认准」。没有逐行信心的旧结果返回 (0, 0)。"""
    rows = [x for x in image.get("lines") or [] if isinstance(x, dict) and str(x.get("text") or "").strip()]
    if not rows or not all(isinstance(x.get("score"), (int, float)) for x in rows):
        return 0.0, 0
    total = bad = 0
    for x in rows:
        text = str(x["text"])
        n = len(_EFFECTIVE.findall(text))
        low = float(x["score"]) < DOUBT_LOW_SCORE
        if junk_line(text) and not low:
            continue
        total += n
        bad += n if low else 0
    return (bad / total if total else 0.0), total


def _many_unreadable(text: str) -> bool:
    marks = len(_UNREADABLE.findall(text))
    return marks >= DOUBT_UNREADABLE and marks * DOUBT_UNREADABLE_PER >= len(_EFFECTIVE.findall(text))


def doubt_reasons(image: dict[str, Any]) -> list[str]:
    """这张图的识图 / OCR 文字靠不住的原因（短语，按重要程度排）；靠得住返回空列表。纯函数，vision.json 的 doubt 字段也由它算。

    来源：识别失败 · 精细识别阶梯全部不合格退回第一层（refine failed）· 第一层输出有毛病（visual.shaky）/ 第一层失败 ·
    识图文字里 [看不清] 又多又密（_many_unreadable） · OCR 大半没认准（ocr_garble ≥ DOUBT_RATIO；识图说是手写时 ≥ DOUBT_RATIO_HANDWRITE，原因写「疑似手写」）。
    精细识别成功的只看它自己的 [看不清]（强模型看过原图，OCR 的毛病不再算）；标题图不判。"""
    if image.get("status") != "ok":
        return ["识别失败"]
    visual = image.get("visual") or {}
    refined = image.get("refined") or {}
    if visual.get("kind") == "title":
        return []
    if refined.get("status") == "ok":
        return ["多处看不清"] if _many_unreadable(str(refined.get("text") or "")) else []
    out: list[str] = []
    ratio, chars = ocr_garble(image)
    text = str(visual.get("text") or "")
    handwrite = "手写" in text
    if chars >= DOUBT_MIN_CHARS and ratio >= (DOUBT_RATIO_HANDWRITE if handwrite else DOUBT_RATIO):
        out.append("疑似手写" if handwrite else "OCR 大半没认准")
    if (image.get("refine") or {}).get("status") == "failed":
        out.append("精细识别没过")
    if visual.get("shaky"):
        out.append(str(visual["shaky"]))
    elif visual and visual.get("status") not in (None, "", "ok", "skipped"):
        out.append("识图没成功")
    if visual.get("status") == "ok" and _many_unreadable(text):
        out.append("多处看不清")
    return out


def shaky(image: dict[str, Any]) -> str:
    """识图结果没把握的原因（doubt_reasons 拼成一句）；有把握返回空串。"""
    return "，".join(doubt_reasons(image))


def doubt_note(image: dict[str, Any], path: str) -> str:
    """机读版里存疑图的一句提示（一图一句；识别失败的那张前面已写原因，这里只给原图）。"""
    why = shaky(image)
    if not why:
        return ""
    if image.get("status") != "ok":
        return f"原图：{path}"
    return f"识图存疑（{why}），文字仅供参考，以原图为准。原图：{path}"


def _safe(value: Any) -> str:
    import html
    return html.escape("" if value is None else str(value), quote=True)


def _diagram_raw(image: dict[str, Any], indent: str) -> list[str]:
    """R2 10-04：二层 Mermaid 会丢非结构文字，图下折叠附一层 OCR 原文（每行缩进、不留空行，别跳出列表项）。"""
    raw = [str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in image.get("lines") or []] \
        or str(image.get("ocr") or "").splitlines()
    raw = [row for row in (r.strip() for r in raw) if row]
    if not raw:
        return []
    out = [f"{indent}  <details><summary>一层 OCR 原文（识别结果，未经精细识别）</summary>",
           f"{indent}  <pre>" + _safe(raw[0])] + [f"{indent}  {_safe(row)}" for row in raw[1:]]
    out[-1] += "</pre>"
    out.append(f"{indent}  </details>")
    return out


def image_entries(images: list[dict[str, Any]], origin: Callable[[str], str]) -> tuple[list[str], list[dict[str, Any]]]:
    """正文图片 → (水印行, 每张图一条 {no, lines, cap, fixed})。lines 已按每图上限截好；fixed=True 的（精细识别）不再压缩。"""
    plain = [ocr_lines(im) for im in images]
    marks = watermarks([lines for im, lines in zip(images, plain) if im.get("status") == "ok"])
    mark_keys = {norm(x) for x in marks}
    entries: list[dict[str, Any]] = []
    descs: list[tuple[int | str, str]] = []
    for image, lines in zip(images, plain):
        asset = str(image.get("asset") or "")
        no = image_no(asset)
        head = f"### 第{no}张（图{no} · {asset_name(asset)}）" if no is not None else f"### {asset_name(asset)}"
        note = doubt_note(image, origin(asset))
        tail = [note] if note else []
        if image.get("status") != "ok":
            entries.append({"head": head, "lines": [head, "", f"（识别失败：{image.get('error')}）"] + tail, "fixed": True,
                            "tail": tail})
            continue
        structured = _structured_label(image)
        if structured:
            label, rows = structured
            fixed = (image.get("refined") or {}).get("status") == "ok"
            body = [row.rstrip() for row in rows]
            while body and not body[-1]:
                body.pop()
            out =[head, "", f"{label}：", ""] + [_no_heading(r) for r in body]
            if fixed and (image.get("refined") or {}).get("kind") == "diagram":
                out += [""] + [r[2:] for r in _diagram_raw(image, "")]
            entries.append({"head": head, "lines": out + ([""] + tail if tail else []), "fixed": fixed,
                            "tail": tail})
            continue
        text_lines = [x for x in lines if not x or norm(x) not in mark_keys]
        while text_lines and not text_lines[0]:
            text_lines.pop(0)
        text_lines = [x for i, x in enumerate(text_lines) if x or (i + 1 < len(text_lines) and text_lines[i - 1])]
        visual = image.get("visual") or {}
        desc = ""
        if visual.get("status") == "ok":
            desc = clean_description(visual.get("text") or "", clean_ocr(image.get("ocr")))
        entries.append({"head": head, "ocr": text_lines, "desc": desc, "tail": tail,
                        "kind": visual.get("kind"), "no": no if no is not None else asset_name(asset)})
    # 和前面某张图描述差不多（≥80%）的写「同图N」
    for entry in entries:
        if not entry.get("desc"):
            continue
        n = norm(entry["desc"])
        same = next((no for no, prev in descs if near_dup(n, [prev], 80)), None)
        if same is not None:
            entry["same"] = same
        else:
            descs.append((entry["no"], n))
    return marks, entries


def _no_heading(row: str) -> str:
    """图上文字顶格的「# 标题」会变成机读版里的真小标题、打乱分节（read 按 ## 取节），转义成字面井号。"""
    stripped = row.lstrip()
    return row[: len(row) - len(stripped)] + "\\" + stripped if stripped.startswith("#") else row


_TIGHT_HASH = re.compile(r"(?m)^([ \t]*)(?=#+[^#\s])")


def escape_tight_hash(text: str) -> str:
    """1218：正文行首紧跟文字的井号（小红书正文末尾换行后的「#话题[话题]#」）在宽松的 Markdown 解析里会被当成一级标题，
    前面加一个反斜杠变成字面井号。只动这一种；「# 标题」这种井号后带空格的、行中间的井号都不动。"""
    return _TIGHT_HASH.sub(lambda m: m.group(1) + "\\", text or "")


def render_entry(entry: dict[str, Any]) -> list[str]:
    """一张普通图片：小标题「第N张」，下面先「描述」（不硬截，按句子边界设安全上限），再「图上文字」（保留原换行和段落）。"""
    if "lines" in entry:
        return entry["lines"]
    label = {"table": "表格", "title": "标题图"}.get(entry.get("kind"), "描述")
    out = [entry["head"], ""]
    if entry.get("same") is not None:
        out += [f"{label}：同第{entry['same']}张", ""]
    elif entry.get("desc"):
        out += [f"{label}：" + cut_sentences(entry["desc"], DESC_LIMIT), ""]
    if entry["ocr"]:
        out += ["图上文字：", ""] + [_no_heading(r) for r in entry["ocr"]] + [""]
    if len(out) == 2:
        out += ["（没认出文字）", ""]
    if entry["tail"]:
        out += entry["tail"] + [""]
    return out[:-1] if out[-1] == "" else out


def image_section(images: list[dict[str, Any]], origin: Callable[[str], str]) -> list[str]:
    """「图片 OCR」节的正文行（不含节标题）。每张图都写全（1209 起不再有全节字数上限和「略」）。"""
    if not images:
        return []
    marks, entries = image_entries(images, origin)
    folder = origin(str(images[0].get("asset") or "")).rsplit("/", 1)[0] + "/"
    out = [f"原图在 `{folder}`（image-NNN.webp 按图号；评论图 comment-<评论id>-N.webp），需要看原图用 image。"]
    if marks:
        out.append("每张图都带：" + "、".join(marks))
    for entry in entries:
        out += [""] + render_entry(entry)
    return out


def comment_image_text(image: dict[str, Any]) -> str:
    """评论图片只留有文字的：按图校对 / 精细识别的文字，或去掉乱码后的 OCR；表情包、（无文字）、识图描述都不要。"""
    structured = _structured_label(image)
    if structured:
        rows = [re.sub(r"^\s*[-*]\s+", "", r).replace("**", "").strip() for r in structured[1]]
        text = " / ".join(r for r in rows if r and not r.startswith("```") and not r.startswith("|-") and not junk_line(r))
    else:
        text = " / ".join(x for x in ocr_lines(image) if x)
    return text if len(norm(text)) >= 4 else ""


# ---------------------------------------------------------------- 评论

_EMOJI = re.compile(r"\[[^\[\]\s]{1,10}\]")
_MENTION = re.compile(r"@\S+")
_CHATTER_WORDS = ("哈哈", "笑死", "绝了", "救命", "好好笑", "太好笑", "好可爱", "可爱", "同问", "码住", "马住", "蹲", "收藏了", "我也是")
_FILLER = set("哈呵嘿嘻hHaA啊呀哇哦噢嗯唔呜哭笑草好的了么吗呢吧嘛啦耶草")


def chatter(text: Any) -> bool:
    """没信息的水话：表情码 / @ 去掉后 ≤10 字，且去掉「哈哈 / 笑死」这类词和语气字后剩不到 3 个字。"""
    core = norm(_MENTION.sub("", _EMOJI.sub("", str(text or ""))))
    if len(core) > 10:
        return False
    rest = core
    for word in _CHATTER_WORDS:
        rest = rest.replace(word, "")
    rest = "".join(c for c in rest if c not in _FILLER)
    return len(rest) <= 2


def voice_text(c: dict[str, Any]) -> str:
    """语音评论的站点转写（audio.asr_text）。1209：语音评论正文常是空的，字只在这里——以前机读版和检索都没读它。"""
    audio = c.get("audio") if isinstance(c.get("audio"), dict) else {}
    return str(audio.get("asr_text") or "").strip()


def said(c: dict[str, Any]) -> str:
    """这条评论说了什么：正文 + 语音转写（判水话、算字数用）。"""
    return " ".join(x for x in (str(c.get("text") or "").strip(), voice_text(c)) if x)


def select_comments(labeled: list[tuple[str, dict[str, Any]]], *, author_id: str, valuable: set[str],
                    noise: set[str], with_text: set[str], max_count: int = 30, max_chars: int = 3000
                    ) -> tuple[set[str], dict[str, int]]:
    """挑要写进机读版的楼号。优先：作者自己 / 作者回复过的楼 / 值得看 / 带图片文字；水话和小模型标的广告噪音不要（优先的除外）。
    返回（选中的楼号, {"chatter": n, "over": n}）。楼号是原编号，略去的不让号。"""
    replied = {label.split(".")[0] for label, c in labeled
               if author_id and str((c.get("author") or {}).get("user_id") or "") == author_id}

    def size(label: str, c: dict[str, Any]) -> int:
        return len(said(c)) + 10

    first, rest, dropped = [], [], 0
    for label, c in labeled:
        own = bool(author_id) and str((c.get("author") or {}).get("user_id") or "") == author_id
        empty = chatter(said(c))
        # 作者回复过的楼：楼主那句留；作者自己的回复不是水话才算优先
        priority = (label in valuable or label in with_text or (own and not empty)
                    or ("." not in label and label in replied and not (own and empty)))
        if priority:
            first.append((label, c))
        elif label in noise or empty:
            dropped += 1
        else:
            rest.append((label, c))
    chosen: set[str] = set()
    used = 0
    for i, (label, c) in enumerate(first + rest):
        if len(chosen) >= max_count:
            break
        # 字数上限只拦普通楼；优先的楼（值得看 / 作者 / 带图片文字）照留，只占额度
        if i >= len(first) and used + size(label, c) > max_chars:
            continue
        chosen.add(label)
        used += size(label, c)
    # 选中了楼中楼、没选中它那一楼的：楼主那句不是水话就带上，给上下文
    by_label = dict(labeled)
    for label in list(chosen):
        top = label.split(".")[0]
        if top != label and top not in chosen and top not in noise and not chatter(said(by_label[top])):
            chosen.add(top)
    over = len(labeled) - dropped - len(chosen)
    return chosen, {"chatter": dropped, "over": max(0, over)}


# ---------------------------------------------------------------- 视频

_STUTTER = re.compile(r"\b((?:[A-Za-z']+\s+){0,3}[A-Za-z']+)(?:[\s,]+\1\b)+", re.I)
TRANSCRIPT_PARAGRAPH = 3000
PARAGRAPH = 400
def merge_stutter(text: str) -> str:
    """转写里连着重复的词 / 短语只留一次：we we → we，it's also it's also → it's also。"""
    return _STUTTER.sub(r"\1", text or "")


def paragraphs(text: str, limit: int = PARAGRAPH) -> str:
    """按句切成 ≤ limit 字的段落，段间空行。"""
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?；])|(?<=[.;])\s+|\n", text or "") if s and s.strip()]
    paras: list[str] = []
    cur = ""
    for s in sentences:
        if cur and len(cur) + len(s) > limit:
            paras.append(cur)
            cur = ""
        joint = " " if cur and cur[-1:].isascii() and s[:1].isascii() else ""
        cur = cur + joint + s if cur else s
    if cur:
        paras.append(cur)
    return "\n\n".join(paras)


def screen_units(text: str, seen: str, *, legacy: bool) -> list[str]:
    """视频画面文字 → 要写的行：去乱码、和已留下的行比（ratio ≥ 85 算重复）、和正文 / 转写比（partial_ratio ≥ 90 算重复）；数字、否定词不同的不算。
    legacy=True：旧版抽取把一帧里的各行用空格拼成了一行，这里按空格拆回小块再比，留下的块按帧拼回一行。"""
    pool = Said(seen)
    kept: list[str] = []
    out: list[str] = []
    for line in (text or "").splitlines():
        pieces = line.split() if legacy else [line]
        fresh = []
        for piece in pieces:
            piece = piece.strip()
            n = norm(piece)
            if not n or junk_line(piece) or _covered(n, pool):
                continue
            if near_dup(n, kept, 85):
                continue
            kept.append(n)
            fresh.append(piece)
        if fresh:
            out.append(" ".join(fresh))
    return out


# ---------------------------------------------------------------- 1015 水话统计（作者 C11：多少被判水话、有没有误伤）

_SUSPECT = re.compile(r"[0-9０-９A-Za-z？?]|多少|哪|怎么|什么|链接|价格")


def chatter_suspect(text: Any) -> bool:
    """判成水话、但可能误伤的：带数字 / 英文 / 问号，或「多少 / 哪 / 怎么」这种在问东西的字眼。"""
    core = _MENTION.sub("", _EMOJI.sub("", str(text or "")))
    return bool(_SUSPECT.search(core))


def chatter_report(vault: Path | None = None, *, samples: int = 20) -> dict[str, Any]:
    """全库评论过一遍 chatter()：总条数、判成水话几条（占比）、其中可能误伤几条 + 例子。只读 RAW，不改任何东西。
    结果写一份 `_archive/chatter-report.json`（面板 / 以后对比用），日志一行由调用方打。"""
    import json as _json

    from . import llm as llm_mod
    from . import storage
    base = storage.archive_root(vault)
    total = hit = posts = 0
    suspects: list[dict[str, Any]] = []
    n_suspect = 0
    for meta_path in sorted(p for src in domain.PREFIX for p in (base / src).glob("*/meta.json")):
        try:
            meta = _json.loads(meta_path.read_text(encoding="utf-8"))
            ver = int(meta.get("current_version") or 1)
            src = _json.loads((meta_path.parent / "raw" / storage.version_name(ver) / "source.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        labeled = llm_mod.comment_labels(src.get("comments") or [])
        if not labeled:
            continue
        posts += 1
        for label, c in labeled:
            total += 1
            text = str(c.get("text") or "")
            if not chatter(text):
                continue
            hit += 1
            if chatter_suspect(text):
                n_suspect += 1
                if len(suspects) < samples:
                    suspects.append({"item": domain.item_id(meta_path.parent.parent.name, meta_path.parent.name), "floor": label, "text": text[:40]})
    pct = (hit / total * 100) if total else 0.0
    msg = (f"评论 {total} 条（{posts} 篇），判成水话略去 {hit} 条（{pct:.1f}%）；其中可能误伤 {n_suspect} 条"
           f"（带数字 / 英文 / 问句）") if total else "库里还没有评论"
    out = {"ok": True, "message": msg, "total": total, "posts": posts, "chatter": hit, "percent": round(pct, 1),
           "suspect": n_suspect, "samples": suspects,
           "at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds")}
    try:
        storage.write_json(base / "chatter-report.json", out)
    except OSError:
        pass
    return out
