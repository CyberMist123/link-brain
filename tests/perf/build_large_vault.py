"""造 3500 篇规模的合成测试库（大库目录体验实测用，完全离线、不碰真库/真号）。

用法：
  # 造库（默认 3500 篇：~72% 小红书图文、~13% 小红书视频、~15% B 站视频，带标签、专辑、评论、OCR/概要/文字稿、星标与批注）
  python tests/perf/build_large_vault.py --out <vault_dir> --n 3500 --python <venv_python>

  # 复用同一个合成库切换待测版本（部署目标仓的插件与 CSS，并用目标仓代码重跑 catalog.build）
  python tests/perf/build_large_vault.py --switch-repo <repo_root> --out <vault_dir> --python <venv_python>

注意：
- 所有路径均由命令行参数指定，不写死任何本机路径或真实账号/笔记 ID。
- 图片用 Pillow 预生成 32 张不同宽高比（3:4 / 9:16 / 4:3 / 1:1 / 长截图 / 16:9）的带噪点 webp 模板，按篇复制为独立文件，
  3500 篇整库体积控制在约 300 MB，约 20–40 秒生成完毕。
- 可见笔记格式与 link_brain/render.py 保持一致（frontmatter + .lb-note 两栏 HTML + lb-page 批注块），
  并调用目标仓真实的 `link_brain.catalog.build()` 生成 catalog-data.json、catalog-search-index.json 与页面入口。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TZ = timezone(timedelta(hours=10))

# 覆盖 BIG_CATS 全部 10 个大类 + 其他，每类配真实感标签与标题词库
DOMAINS: list[dict[str, Any]] = [
    {
        "name": "AI·数码",
        "tags": ["AI", "大模型", "提示词", "Agent", "MCP", "LLM", "数码", "耳机", "相机", "开源"],
        "titles": [
            "本地大模型部署避坑指南", "Agent 工作流实战拆解", "提示词结构化模板整理",
            "开源语音转文字工具横评", "长上下文记忆层设计思路", "降噪耳机通勤实测对比",
            "微单入门参数与镜头搭配", "个人知识库接 MCP 踩坑记录",
        ],
        "snippets": [
            "重点看延迟、显存占用和量化精度，4bit 量化在 16G 显存上跑得最稳。",
            "工具调用失败大多不是模型笨，而是 schema 字段描述有歧义，精简后准确率明显提升。",
            "先用轻量检索召回候选，再做重排比直接全量塞进上下文省一半以上成本。",
        ],
    },
    {
        "name": "编程·效率",
        "tags": ["编程", "Python", "前端", "Obsidian", "效率工具", "知识库", "自动化", "GitHub", "代码"],
        "titles": [
            "Obsidian 大库卡顿排查记录", "Python 异步任务队列写法", "前端长列表虚拟滚动方案",
            "命令行效率工具十件套", "自动化同步脚本防重入实践", "个人知识库双链整理原则",
            "SQLite 索引调优与锁竞争", "跨平台终端配色与快捷键",
        ],
        "snippets": [
            "批处理写盘前先做字节级比对，没变化就不落盘，可以避免触发整库重索引。",
            "DOM 节点超过三千时全量重建必然掉帧，需要按视口分片并复用已有节点。",
            "状态持久化要分清会话级和跨设备级，临时筛选态放 sessionStorage 最轻。",
        ],
    },
    {
        "name": "学习·读书",
        "tags": ["学习", "读书", "英文", "论文", "写作", "公开课", "笔记", "法学", "考试"],
        "titles": [
            "英文长论文三遍速读法", "案例法复习框架与时间轴", "每周非虚构阅读书单",
            "学术写作段落衔接句型", "考试周高效回顾错题本", "公开课笔记结构化模版",
            "精读精听材料整理合集", "复杂概念费曼复述技巧",
        ],
        "snippets": [
            "先看摘要、结论和图表标题，把作者的核心主张压缩成三句话再决定要不要精读。",
            "把易混淆判例按争议焦点建对比表，比按章节线性背诵效率高得多。",
            "读完一章立刻合书凭记忆写五条要点，能马上暴露真正没理解的地方。",
        ],
    },
    {
        "name": "职场·理财",
        "tags": ["职场", "面试", "简历", "理财", "投资", "省钱", "副业", "商业"],
        "titles": [
            "项目复盘如何讲出量化结果", "技术面试系统设计思路", "月度现金流记账分类表",
            "低门槛指数定投复盘笔记", "远程协作异步沟通规范", "简历一页纸排版反例与改法",
            "年度大件消费避坑清单", "独立产品冷启动观察记录",
        ],
        "snippets": [
            "写复盘先给结论与指标变化，再讲取舍边界，不要流水账式列过程。",
            "把固定支出和弹性消费拆开核算，每个月留出应急备用金心态会稳很多。",
            "沟通需求时先写明现状、预期和截止时间，减少来回追问的隐性摩擦。",
        ],
    },
    {
        "name": "美食·做饭",
        "tags": ["做饭", "美食", "家常菜", "咖啡", "烘焙", "减脂餐", "空气炸锅", "甜品"],
        "titles": [
            "电饭煲一锅出香菇鸡肉饭", "十分钟快手番茄肥牛锅", "手冲浅烘咖啡研磨与水温",
            "空气炸锅免油脆皮鸡腿", "一人食工作日备餐清单", "低糖巴斯克芝士蛋糕配方",
            "周末慢炖牛腩软烂秘诀", "超市常备冷冻食材搭配",
        ],
        "snippets": [
            "鸡腿提前用姜片料酒生抽腌二十分钟，铺在米上一起焖，出锅淋一勺葱油很香。",
            "水温控制在九十一度左右，闷蒸三十秒后分两段注水，酸甜平衡不容易过萃。",
            "周末集中切配分装三天的蔬菜和蛋白，工作日下班十五分钟就能吃上热饭。",
        ],
    },
    {
        "name": "家居·日常",
        "tags": ["家居", "收纳", "租房", "家电", "清洁", "灯光", "绿植", "猫咪"],
        "titles": [
            "小户型出租屋桌面理线方案", "厨房台面零杂物收纳法则", "色温三千K暖光氛围布置",
            "洗碗机与烘干机三年真实体验", "低维护耐阴室内绿植推荐", "卫生间水垢除霉实用工具",
            "换季衣物真空压缩避坑", "小空间折叠餐桌改造实录",
        ],
        "snippets": [
            "所有插线板藏进桌下理线槽，只留一根磁吸快充线在桌面，视觉立马清爽。",
            "高频物品放在伸手一秒拿到的黄金区，低频囤货统一贴标签收进顶柜。",
            "主灯换成无频闪吸顶灯，再配一盏落地灯照墙面，晚上看书眼睛舒服不少。",
        ],
    },
    {
        "name": "穿搭·美妆",
        "tags": ["穿搭", "ootd", "护肤", "美妆", "通勤", "配色", "配饰", "显瘦"],
        "titles": [
            "早秋基础款叠穿公式合集", "通勤大托特包轻便实测", "敏感肌精简护肤早晚步骤",
            "白衬衫五种不同场合穿法", "低饱和莫兰迪配色参考", "小个子高腰裤版型挑选",
            "秋冬大衣面料含毛量怎么看", "防晒搓泥原因与叠涂顺序",
        ],
        "snippets": [
            "全身颜色不超过三种，用同色系深浅层次拉出质感，配件选哑光金属最百搭。",
            "换季先停掉高浓度酸类，把重点放回温和清洁和封闭保湿，泛红很快退下来。",
            "挑裤子先看裆深和臀围余量，版型合身比单纯追流行款更耐穿。",
        ],
    },
    {
        "name": "旅行·探店",
        "tags": ["旅行", "探店", "徒步", "摄影", "咖啡店", "看展", "自驾", "攻略"],
        "titles": [
            "悉尼海岸线周末轻徒步路线", "墨尔本巷弄独立咖啡地图", "东京美术馆一日看展动线",
            "新西兰南岛七天自驾补给", "雨天城市扫街胶片模拟参数", "轻量化三天两夜背包清单",
            "海边日落机位与潮汐查询", "老城区安静书店与茶馆记录",
        ],
        "snippets": [
            "早八点前出发能避开大部分游客，顺光拍海面层次最通透，记得带防风外套。",
            "把想去的店按街区标在离线地图里，临近午饭直接看步行十分钟内的备选。",
            "长途飞行带降噪耳机、颈枕和保温杯，落地后尽量按当地时间吃晚饭倒时差。",
        ],
    },
    {
        "name": "影音·游戏",
        "tags": ["电影", "剧集", "游戏", "独立游戏", "播客", "音乐", "动漫", "书影音"],
        "titles": [
            "高分冷门悬疑电影片单", "肉鸽独立游戏百小时评测", "通勤必听深度科技播客",
            "周末沉浸式解谜神作推荐", "经典动画分镜与配乐赏析", "Switch 掌机双人合作清单",
            "适合写代码听的器乐歌单", "年度最佳纪录片观后整理",
        ],
        "snippets": [
            "叙事节奏克制，前半段埋下的道具伏笔在结尾全部回收，适合二刷细看。",
            "局内构筑流派丰富，每局二十分钟正合适，手感和反馈音做得特别利落。",
            "这期播客从产品史讲到工程取舍，信息密度很高，值得配笔记慢慢听。",
        ],
    },
    {
        "name": "健康·运动",
        "tags": ["健身", "运动", "拉伸", "睡眠", "跑步", "力量训练", "养生", "心理"],
        "titles": [
            "久坐肩颈放松十分钟跟练", "新手哑铃居家全身力量计划", "五公里慢跑心率区间控制",
            "改善浅睡早醒的晚间习惯", "体态圆肩驼背针对性强化", "跑步前动态热身与跑后拉伸",
            "高蛋白低脂日常饮水与补给", "高压期情绪降温呼吸练习",
        ],
        "snippets": [
            "保持在有氧二区能边跑边说完整句子，坚持六周后静息心率会明显下降。",
            "睡前一小时调暗室内灯光并放下强刺激信息流，比硬躺着数羊管用得多。",
            "动作先求稳定控制再加重量，核心收紧避免腰椎代偿。",
        ],
    },
    {
        "name": "其他",
        "tags": ["杂记", "灵感", "清单", "观察", "随笔"],
        "titles": [
            "本周偶得的好句子摘抄", "生活中的微小巧思记录", "值得反复回看的问题清单",
            "奇怪但实用的冷知识收集", "季节交替时的小事备忘",
        ],
        "snippets": [
            "把模糊的念头写成一句话放进收件箱，隔一周再看往往能迅速判断值不值得做。",
            "好工具的共同点是平时几乎感觉不到它的存在，只在需要时稳稳接住你。",
        ],
    },
]

XHS_ALBUMS = [
    "周末灵感", "做饭常看", "AI 工程", "书影音单", "租房改造", "效率系统",
    "咖啡探店", "穿搭参考", "体态拉伸", "读书方法", "好物备选", "旅行路线",
    "开源项目", "摄影构图", "收纳方案", "面试复盘", "播客精听", "待实践清单",
]
BILI_FOLDERS = ["稍后再看精选", "技术长视频", "做饭教学", "深度科普", "纪录片与影评", "运动跟练"]
PALETTE = ["#e8b4a0", "#a0c4e8", "#b8e0a0", "#e0d0a0", "#c8a0e0", "#a0e0d8", "#e0a0b8", "#c8ccd4"]
XHS_SIZES = [(600, 800), (1080, 1920), (1200, 900), (900, 900), (1080, 2400)]
BILI_SIZE = (1280, 720)
VIDEO_SIZE = (1080, 1920)
HIGHLIGHT_PHRASE = "重点结论先看这里"
# 仅出现在评论区或仅出现在图片 OCR 的词（正文/标题不含），供后端检索命中定位压测
COMMENT_ONLY_TERMS = [
    "冷萃冰滴", "防蓝光镀膜", "静音机械轴", "双层真空杯",
    "便携三脚架", "折叠蓝牙键盘", "磁吸滤镜环", "陶瓷研磨芯",
]
OCR_ONLY_TERMS = [
    "保质期十八个月", "功率一千二百瓦", "纯棉高支面料", "铝合金阳极氧化",
    "低温慢煮六十五度", "无糖零脂配方", "双向快充协议", "防泼水涂层工艺",
]


def _make_image_pool(seed: int) -> dict[tuple[int, int], list[tuple[bytes, str]]]:
    """预生成不同宽高比的 webp 模板池，避免 3500 篇逐张 PIL 编码耗时过长。"""
    from PIL import Image, ImageDraw

    rnd = random.Random(seed)
    pool: dict[tuple[int, int], list[tuple[bytes, str]]] = {}
    all_sizes = list(dict.fromkeys(XHS_SIZES + [BILI_SIZE, VIDEO_SIZE]))
    for sz in all_sizes:
        w, h = sz
        variants: list[tuple[bytes, str]] = []
        # 按较小画布画完缩放到展示尺寸或直接中等分辨率存 webp（文件 ~12-28KB，真实可解码）
        # 注意 manifest 里写实测像素宽高，保持与图片真实宽高一致
        for v in range(6):
            img = Image.new("RGB", (w, h), rnd.choice(PALETTE))
            draw = ImageDraw.Draw(img)
            # 画色块 + 网格纹理，让每张封面视觉可辨且 webp 压缩体积贴近真实缩略图
            step = max(80, min(w, h) // 6)
            accent = rnd.choice(PALETTE)
            for x in range(0, w, step * 2):
                draw.rectangle([x, 0, min(w, x + step), h // 3], fill=accent)
            draw.rectangle([w // 12, h - h // 4, w - w // 12, h - h // 12], fill="#ffffff")
            draw.rectangle([w // 12 + 12, h - h // 4 + 12, w - w // 12 - 12, h - h // 4 + 28], fill="#333333")
            draw.rectangle([w // 12 + 12, h - h // 4 + 44, w // 2, h - h // 4 + 58], fill="#777777")
            buf = io.BytesIO()
            img.save(buf, "WEBP", quality=72)
            blob = buf.getvalue()
            variants.append((blob, hashlib.sha256(blob).hexdigest()))
        pool[sz] = variants
    return pool


def _sanitize_filename(title: str, suffix: str) -> str:
    cleaned = "".join("_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in title).strip(" .")
    cleaned = cleaned[:52].strip(" .") or "untitled"
    return f"{cleaned}__{suffix}.md"


def _escape_html(s: str) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _make_bvid(idx: int) -> str:
    # 仅用数字 + 小写字母，避免 Windows 大小写不敏感文件系统下目录名碰撞
    alphabet = "123456789abcdefghjkmnpqrstuvwxyz"
    x = idx + 100000
    chars = []
    for _ in range(9):
        chars.append(alphabet[x % len(alphabet)])
        x //= len(alphabet)
    return "BV1" + "".join(chars)


def _render_visible_md(
    *,
    item_id: str,
    source: str,
    source_id: str,
    canonical_url: str,
    title: str,
    author_nick: str,
    tags: list[str],
    body_paragraphs: list[str],
    cover_rel: str,
    cover_w: int,
    cover_h: int,
    extra_imgs: list[tuple[str, int, int]],
    comments: list[dict[str, Any]],
    archived_iso: str,
    is_video: bool,
    highlight: bool,
    note_rel: str,
    catalog_name: str,
) -> str:
    tags_yaml = ", ".join(tags)
    fm = (
        "---\n"
        "cssclasses: [link-brain]\n"
        f"tags: [{tags_yaml}]\n"
        "link_brain:\n"
        f"  item_id: {item_id}\n"
        f"  source: {source}\n"
        f"  source_id: {source_id}\n"
        f"  canonical_url: {canonical_url}\n"
        "  origin: synth\n"
        "  ingest_kind: favorite\n"
        "  actor: human\n"
        "  actor_id: null\n"
        f"  first_archived: {archived_iso}\n"
        "  current_version: 1\n"
        "  images_complete: true\n"
        "  comments_complete: unknown\n"
        "---\n\n"
    )
    top_bar = ""
    if source != "bilibili":
        top_bar = f"← [[{catalog_name}|目录]] · [原文]({canonical_url})\n\n"

    imgs_html = [f'<img src="{_escape_html(cover_rel)}" width="{cover_w}" height="{cover_h}">']
    for rel, w, h in extra_imgs:
        imgs_html.append(f'<img src="{_escape_html(rel)}" width="{w}" height="{h}">')
    media_html = f'<div class="lb-imgs">{"".join(imgs_html)}</div>'
    if is_video:
        media_html = f'<div class="lb-imgs"><div class="lb-video-cover"><img src="{_escape_html(cover_rel)}" width="{cover_w}" height="{cover_h}"></div></div>'

    body_html_parts = []
    for k, para in enumerate(body_paragraphs):
        safe = _escape_html(para)
        if highlight and k == 0:
            safe = safe.replace(HIGHLIGHT_PHRASE, f"<mark>{HIGHLIGHT_PHRASE}</mark>", 1)
        body_html_parts.append(f"<p>{safe}</p>")
    cmt_html_parts = []
    if comments:
        cmt_html_parts.append('<div class="lb-comments"><h3>评论</h3>')
        for c in comments[:15]:
            nick = _escape_html(c["author"]["nickname"])
            txt = _escape_html(c["text"])
            cmt_html_parts.append(f'<div class="lb-cmt"><strong>{nick}</strong>：{txt}')
            for sc in c.get("sub_comments") or []:
                snick = _escape_html(sc["author"]["nickname"])
                stxt = _escape_html(sc["text"])
                cmt_html_parts.append(f'<div class="lb-subcmt"><strong>{snick}</strong>：{stxt}</div>')
            cmt_html_parts.append("</div>")
        cmt_html_parts.append("</div>")

    title_html = (
        f'<h2 class="lb-note-title"><a class="external-link lb-title-link" href="{_escape_html(canonical_url)}" target="_blank" rel="noopener">{_escape_html(title)}</a></h2>'
        if source == "bilibili"
        else f'<h2 class="lb-note-title">{_escape_html(title)}</h2>'
    )
    author_html = f'<div class="lb-author">{_escape_html(author_nick)}</div>'
    note_html = (
        f'<div class="lb-note" data-lb-item="{_escape_html(item_id)}">'
        f'<div class="lb-side">{media_html}{author_html}</div>'
        f'<div class="lb-detail">{title_html}<div class="lb-body">{"".join(body_html_parts)}</div>{"".join(cmt_html_parts)}</div>'
        f"</div>"
    ).replace("\r", "").replace("\n", "<br>")

    annot_block = (
        "```lb-page\n"
        "annotate-view.js\n"
        f'itemId: {json.dumps(item_id, ensure_ascii=False)}\n'
        f'notePath: {json.dumps(note_rel, ensure_ascii=False)}\n'
        "```\n"
    )
    return (
        fm
        + "<!-- link-brain:comments:start -->\n<!-- link-brain:comments:end -->\n\n"
        + "<!-- link-brain:content:start -->\n"
        + top_bar
        + note_html
        + "\n\n"
        + annot_block
        + "<!-- link-brain:content:end -->\n"
    )


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def _deploy_plugin_and_config(vault: Path, repo: Path, python_exe: str | None) -> None:
    ob = vault / ".obsidian"
    plugins = ob / "plugins"
    target = plugins / "link-brain-actions"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(repo / "obsidian-plugins" / "link-brain-actions", target)

    data_json: dict[str, Any] = {
        "onboarding": {"done": True},
        "pageFormats": ["lb-page", "dataviewjs"],
        "pageBlock": "lb-page",
        "voice": {"capsLock": False},
        "features": {
            "bilibili": True,
            "personalWiki": False,
            "categoryWiki": False,
            "arrange": False,
        },
    }
    if python_exe:
        data_json["pythonPath"] = python_exe
    (target / "data.json").write_text(json.dumps(data_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    (ob / "community-plugins.json").write_text(json.dumps(["link-brain-actions"], indent=2) + "\n", encoding="utf-8")
    (ob / "app.json").write_text(
        json.dumps({"defaultViewMode": "preview", "livePreview": True}, indent=2) + "\n",
        encoding="utf-8",
    )
    (ob / "snippets").mkdir(parents=True, exist_ok=True)
    css_src = repo / "link_brain" / "assets" / "link-brain.css"
    if css_src.is_file():
        shutil.copy2(css_src, ob / "snippets" / "link-brain.css")
    (ob / "appearance.json").write_text(json.dumps({"enabledCssSnippets": ["link-brain"]}) + "\n", encoding="utf-8")


def _run_catalog_build(vault: Path, repo: Path, python_exe: str, lb_home: Path) -> float:
    env = os.environ.copy()
    env["LINK_BRAIN_VAULT"] = str(vault)
    env["LINK_BRAIN_HOME"] = str(lb_home)
    env["LINK_BRAIN_OBSIDIAN_DIR"] = str(vault / ".obsidian")
    env["LINK_BRAIN_PAGE_BLOCK"] = "lb-page"
    env["LINK_BRAIN_XHS_EXE"] = str(lb_home / "no-such-reader.exe")
    env["PYTHONUTF8"] = "1"
    env.pop("LINK_BRAIN_ALERT_CMD", None)
    env.pop("LINK_BRAIN_XHS_ENDPOINT", None)
    t0 = time.perf_counter()
    proc = subprocess.run(
        [python_exe, "-m", "link_brain", "catalog"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dt = time.perf_counter() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"catalog build failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return dt


def build_vault(
    out: Path,
    n: int,
    repo: Path,
    python_exe: str,
    *,
    seed: int = 42,
    lb_home: Path | None = None,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    out = out.resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} 已存在且非空，请先清理后再造库")
    out.mkdir(parents=True, exist_ok=True)
    lb_home = (lb_home or (out.parent / ".lbhome-perf")).resolve()
    lb_home.mkdir(parents=True, exist_ok=True)

    rnd = random.Random(seed)
    img_pool = _make_image_pool(seed)
    base_dt = datetime(2025, 1, 1, 10, 0, 0, tzinfo=TZ)

    # 专辑结构
    xhs_boards: dict[str, dict[str, Any]] = {
        f"board{k:03d}": {
            "name": name,
            "total": 0,
            "privacy": "private",
            "desc": f"合成专辑：{name}",
            "notes": [],
            "checked_at": "2026-12-18T12:00:00+10:00",
            "checked_total": 0,
            "partial": False,
        }
        for k, name in enumerate(XHS_ALBUMS, 1)
    }
    bili_relations: dict[str, dict[str, Any]] = {}

    counts = {
        "total": n,
        "xhs_image": 0,
        "xhs_video": 0,
        "bilibili": 0,
        "starred": 0,
        "annotated": 0,
        "comments_empty": 0,
        "comments_short": 0,
        "comments_medium": 0,
        "comments_long": 0,
    }

    (out / "Web" / "Xiaohongshu").mkdir(parents=True, exist_ok=True)
    (out / "Web" / "Bilibili").mkdir(parents=True, exist_ok=True)
    arc = out / "_archive"
    (arc / "xiaohongshu").mkdir(parents=True, exist_ok=True)
    (arc / "bilibili").mkdir(parents=True, exist_ok=True)

    for i in range(n):
        # 分布：~72% 小红书图文, ~13% 小红书视频, ~15% B 站视频
        r = rnd.random()
        if r < 0.72:
            source, kind = "xiaohongshu", "image"
            counts["xhs_image"] += 1
        elif r < 0.85:
            source, kind = "xiaohongshu", "video"
            counts["xhs_video"] += 1
        else:
            source, kind = "bilibili", "video"
            counts["bilibili"] += 1

        # 领域偏向常见知识收藏分布（最后「其他」占比约 5%）
        dom = DOMAINS[-1] if rnd.random() < 0.05 else DOMAINS[i % (len(DOMAINS) - 1)]
        dom_tags = dom["tags"]
        picked_tags = rnd.sample(dom_tags, k=min(len(dom_tags), rnd.randint(2, 4)))
        if rnd.random() < 0.25:
            extra_dom = DOMAINS[rnd.randrange(len(DOMAINS) - 1)]
            t_extra = rnd.choice(extra_dom["tags"])
            if t_extra not in picked_tags:
                picked_tags.append(t_extra)

        base_title = dom["titles"][(i // len(DOMAINS)) % len(dom["titles"])]
        title = f"{base_title} #{i:04d}"
        author_nick = f"UP主{i % 73:02d}" if source == "bilibili" else f"博主{i % 97:02d}"
        archived_dt = base_dt + timedelta(hours=i * 3 + rnd.randint(0, 2))
        pub_dt = archived_dt - timedelta(days=rnd.randint(1, 90))
        archived_iso = archived_dt.isoformat()
        pub_iso = pub_dt.isoformat()

        if source == "bilibili":
            source_id = _make_bvid(i)
            item_id = f"bili-{source_id}"
            canonical_url = f"https://www.bilibili.com/video/{source_id}"
            vis_sub = "Web/Bilibili"
            suffix = source_id[-8:]
        else:
            source_id = f"aa{i:022x}"
            item_id = f"xhs-{source_id}"
            canonical_url = f"https://www.xiaohongshu.com/explore/{source_id}"
            vis_sub = "Web/Xiaohongshu"
            suffix = source_id[-8:]

        vis_name = _sanitize_filename(title, suffix)
        visible_rel = f"{vis_sub}/{vis_name}"
        obj_dir = arc / source / source_id
        raw_dir = obj_dir / "raw" / "v0001"
        assets_dir = raw_dir / "assets"
        derived_dir = obj_dir / "derived"
        assets_dir.mkdir(parents=True, exist_ok=True)
        derived_dir.mkdir(parents=True, exist_ok=True)

        # 图片资产（每篇至少 1 张真实 webp 封面；部分图文带 2–3 张图）
        if source == "bilibili":
            cover_sz = BILI_SIZE
            img_count = 1
        elif kind == "video":
            cover_sz = VIDEO_SIZE
            img_count = 1
        else:
            cover_sz = XHS_SIZES[i % len(XHS_SIZES)]
            img_count = 1 if rnd.random() < 0.55 else (2 if rnd.random() < 0.75 else 3)

        media_entries: list[dict[str, Any]] = []
        note_images: list[dict[str, Any]] = []
        extra_imgs_for_md: list[tuple[str, int, int]] = []
        cover_rel = ""
        for k in range(img_count):
            sz = cover_sz if k == 0 else XHS_SIZES[(i + k) % len(XHS_SIZES)]
            blob, sha = img_pool[sz][(i + k) % len(img_pool[sz])]
            fname = f"image-{k + 1:03d}.webp"
            (assets_dir / fname).write_bytes(blob)
            rel_in_obj = f"raw/v0001/assets/{fname}"
            vault_img_rel = f"_archive/{source}/{source_id}/{rel_in_obj}"
            if k == 0:
                cover_rel = vault_img_rel
            else:
                extra_imgs_for_md.append((vault_img_rel, sz[0], sz[1]))
            media_entries.append({
                "role": "video_cover" if (k == 0 and kind == "video") else "note_image",
                "index": k + 1,
                "file": rel_in_obj,
                "original_url": f"https://example.invalid/{source_id}/{k + 1}.webp",
                "requested_url": f"https://example.invalid/{source_id}/{k + 1}.webp",
                "mime": "image/webp",
                "width": sz[0],
                "height": sz[1],
                "bytes": len(blob),
                "sha256": sha,
                "download_status": "ok",
                "error": None,
            })
            note_images.append({
                "index": k + 1,
                "url": f"https://example.invalid/{source_id}/{k + 1}.webp",
                "width": sz[0],
                "height": sz[1],
            })

        # 正文
        snip = dom["snippets"][i % len(dom["snippets"])]
        body_paras = [
            f"{HIGHLIGHT_PHRASE}：{title}。{snip}",
            f"核心关键词：{'、'.join(picked_tags)}。适合在「{dom['name']}」主题下复盘查阅。",
            f"实操记录第 {i % 19 + 1} 条：先搭最小闭环，再按真实使用频率逐步补充细节，避免过度折腾。",
        ]
        if i % 4 == 0:
            body_paras.append("补充一条对比观察：不同设备与窗口宽度下的表现差异往往藏在滚动和缓存命中里。")
        body_text = "\n\n".join(body_paras) + "\n" + " ".join(f"#{t}" for t in picked_tags)

        # 评论分布（~18% 空，~45% 短 1-4 楼，~27% 中 5-15 楼含楼中楼，~10% 长 16-28 楼）
        rc = rnd.random()
        comments: list[dict[str, Any]] = []
        comment_load: dict[str, Any] | None = None
        if rc < 0.18:
            counts["comments_empty"] += 1
            cmt_total = 0 if rnd.random() < 0.6 else rnd.randint(20, 150)
        elif rc < 0.63:
            counts["comments_short"] += 1
            n_floors = rnd.randint(1, 4)
            cmt_total = n_floors + rnd.randint(0, 5)
            for f in range(1, n_floors + 1):
                comments.append({
                    "comment_id": f"c{i:04d}f{f:02d}",
                    "floor": f,
                    "author": {"user_id": f"u{f:03d}", "nickname": f"网友{(i + f) % 50:02d}"},
                    "text": f"第 {f} 楼：这个「{picked_tags[0]}」方法试过，确实顺手。",
                    "created_at": archived_iso,
                    "like_count": (f * 7 + i) % 80,
                    "sub_comment_count": 0,
                    "sub_comments": [],
                })
        elif rc < 0.90:
            counts["comments_medium"] += 1
            n_floors = rnd.randint(5, 14)
            cmt_total = n_floors * 2 + rnd.randint(5, 40)
            for f in range(1, n_floors + 1):
                subs = []
                if f % 3 == 1:
                    for s in range(1, 3):
                        subs.append({
                            "comment_id": f"c{i:04d}f{f:02d}s{s}",
                            "floor": 2,
                            "author": {"user_id": f"r{s}", "nickname": author_nick if s == 1 else f"路人{f}"},
                            "target_nickname": f"网友{(i + f) % 50:02d}",
                            "text": f"补充细节 {s}：关于 {picked_tags[min(1, len(picked_tags) - 1)]} 的实测经验。",
                            "created_at": archived_iso,
                            "like_count": s * 3,
                        })
                comments.append({
                    "comment_id": f"c{i:04d}f{f:02d}",
                    "floor": f,
                    "author": {"user_id": f"u{f:03d}", "nickname": f"网友{(i + f) % 50:02d}"},
                    "text": f"第 {f} 楼讨论：{snip[:26]} 另外想问下具体参数怎么选？",
                    "created_at": archived_iso,
                    "like_count": (f * 11 + i) % 240,
                    "sub_comment_count": len(subs) + (2 if f == 2 else 0),
                    "sub_comments": subs,
                })
            if i % 5 == 0:
                comment_load = {
                    "floor_limit": 10,
                    "floors_loaded": n_floors,
                    "floors_expanded": min(10, n_floors),
                    "has_more": True,
                    "stop_reason": "cap",
                    "replies_missing": 2,
                    "gaps": [{"floor": 2, "comment_id": f"c{i:04d}f02", "shown": 4, "loaded": 2, "missing": 2, "reason": "cap"}],
                }
        else:
            counts["comments_long"] += 1
            n_floors = rnd.randint(16, 28)
            cmt_total = n_floors * 3 + rnd.randint(30, 200)
            for f in range(1, n_floors + 1):
                subs = [{
                    "comment_id": f"c{i:04d}f{f:02d}s1",
                    "floor": 2,
                    "author": {"user_id": "r1", "nickname": author_nick},
                    "target_nickname": f"楼友{f:02d}",
                    "text": f"谢谢反馈，{picked_tags[0]} 这块我后面再补一篇详解。",
                    "created_at": archived_iso,
                    "like_count": 5,
                }] if f % 4 == 0 else []
                comments.append({
                    "comment_id": f"c{i:04d}f{f:02d}",
                    "floor": f,
                    "author": {"user_id": f"u{f:03d}", "nickname": f"楼友{f:02d}"},
                    "text": f"长评第 {f} 楼：围绕「{title[:16]}」补充一个踩坑点，实测比原方案省时间。",
                    "created_at": archived_iso,
                    "like_count": (f * 13 + i) % 500,
                    "sub_comment_count": len(subs),
                    "sub_comments": subs,
                })

        # 在约 1/3 带评论的笔记里把评论专属词放到某一层（覆盖浅/深楼与楼中楼），方便测检索评论定位
        if comments and i % 3 == 0:
            cterm = COMMENT_ONLY_TERMS[(i // 3) % len(COMMENT_ONLY_TERMS)]
            target_c = comments[min(len(comments) - 1, (i // 7) % len(comments))]
            if target_c.get("sub_comments") and i % 2 == 0:
                target_c["sub_comments"][0]["text"] += f" 另外推荐留意「{cterm}」这个细节。"
            else:
                target_c["text"] += f" 亲测搭配「{cterm}」效果稳很多。"

        engagement: dict[str, Any] = {
            "liked": (i * 97 + 13) % 45000,
            "collected": (i * 53 + 7) % 18000,
            "comment_count": cmt_total,
            "shared": (i * 17) % 2400,
        }
        video_obj = None
        if kind == "video":
            dur = rnd.randint(120, 2400) if source == "bilibili" else rnd.randint(18, 240)
            video_obj = {"video_url": f"https://example.invalid/{source_id}/v.mp4", "cover_url": note_images[0]["url"], "duration_sec": dur, "downloaded": False}
            if source == "bilibili":
                engagement["viewed"] = (i * 1733 + 5000) % 2_500_000

        meta = {
            "schema_version": 1,
            "item_id": item_id,
            "source": source,
            "source_id": source_id,
            "canonical_url": canonical_url,
            "input_url": canonical_url,
            "kind": kind,
            "title": title,
            "author": {"user_id": f"auth{i % 97:03d}", "nickname": author_nick, "profile_url": f"https://example.invalid/u/{i % 97}"},
            "published_at": pub_iso,
            "first_archived_at": archived_iso,
            "last_checked_at": archived_iso,
            "current_version": 1,
            "versions": [1],
            "visible_note": visible_rel,
            "images_complete": True,
            "comments_complete": "unknown",
            "attachments_status": "none",
            "origin": "synth",
            "actor": "human",
            "ingest_kind": "favorite",
            "favorited_by": [{"nickname": "测试号A", "user_id": "u_synth_1", "first_seen": archived_iso}],
            "note": None,
            "project": None,
            "tool_versions": {"link_brain": "0.2.0", "adapter": f"{source}/1"},
        }
        source_doc = {
            "schema_version": 1,
            "source": source,
            "source_id": source_id,
            "note": {
                "note_id": source_id,
                "canonical_url": canonical_url,
                "kind": kind,
                "title": title,
                "body": body_text,
                "hashtags": picked_tags,
                "links": [],
                "author": meta["author"],
                "published_at": pub_iso,
                "ip_location": "示例",
                "engagement": engagement,
                "images": note_images,
                "video": video_obj,
                "attachments": [],
            },
            "comments": comments,
            "capture": {
                "captured_at": archived_iso,
                "input_url": canonical_url,
                "input_kind": "url",
                "adapter": f"{source}/1",
                "comments_complete": "unknown",
                "comment_load": comment_load,
                "notes": [],
            },
        }
        manifest = {
            "schema_version": 1,
            "version": 1,
            "created_at": archived_iso,
            "images_declared": len(media_entries),
            "images_ok": len(media_entries),
            "images_complete": True,
            "media": media_entries,
        }
        extracted = {
            "schema_version": 1,
            "status": "ok",
            "version": 1,
            "model": "synth",
            "generated_at": archived_iso,
            "data": {
                "summary": f"{title}：{snip}"[:88],
                "key_points": [snip, f"关联标签：{' / '.join(picked_tags)}"],
                "tags": picked_tags,
                "links_worth_opening": [],
                "valuable_comments": [],
                "ads_or_noise": [],
            },
        }
        ocr_term = OCR_ONLY_TERMS[(i // 3) % len(OCR_ONLY_TERMS)] if i % 3 == 1 else ""
        ocr_target_idx = media_entries[-1]["index"] if media_entries else 1
        vision_doc = {
            "schema_version": 1,
            "version": 1,
            "images": [
                {
                    "asset": m["file"],
                    "status": "ok",
                    "ocr": (
                        f"图{m['index']} 文字：{title} {' '.join(picked_tags)} {snip}"
                        + (f" 包装参数标明：{ocr_term}。" if ocr_term and m["index"] == ocr_target_idx else "")
                    ),
                    "visual": {"kind": "text", "status": "ok", "text": f"{dom['name']} 图示与要点说明（第{m['index']}张）"},
                }
                for m in media_entries
            ],
        }

        _write_json(obj_dir / "meta.json", meta)
        _write_json(raw_dir / "source.json", source_doc)
        _write_json(raw_dir / "manifest.json", manifest)
        _write_json(derived_dir / "extracted.json", extracted)
        _write_json(derived_dir / "vision.json", vision_doc)
        if kind == "video":
            _write_json(
                derived_dir / "transcript.json",
                {
                    "schema_version": 1,
                    "status": "ok",
                    "text": f"大家好，这期来聊{title}。{snip} 接下来看三个最常遇到的细节问题以及对应排查步骤。" * 3,
                    "screen": {"v": 2, "text": f"{title}\n要点一：{picked_tags[0]}\n要点二：{snip[:24]}"},
                },
            )
        agent_parts = [
            f"# {title}",
            f"原图在 `_archive/{source}/{source_id}/raw/v0001/assets/`（共 {len(media_entries)} 张），需要看原图用 image。",
            f"## 概要\n{extracted['data']['summary']}",
            f"## 原文\n{body_text}",
        ]
        if vision_doc["images"]:
            img_lines = [f"### 图{idx}\n{im['ocr']}" for idx, im in enumerate(vision_doc["images"], 1)]
            agent_parts.append("## 图片文字\n" + "\n\n".join(img_lines))
        if comments:
            cmt_lines = [f"- **c{c['floor']} {c['author']['nickname']}**：{c['text']}" for c in comments[:8]]
            agent_parts.append("## 评论\n" + "\n".join(cmt_lines))
        (derived_dir / "agent.md").write_text("\n\n".join(agent_parts) + "\n", encoding="utf-8")

        # 星标与批注
        starred = (i % 8 == 0)
        annotated = (i % 10 == 3)
        if starred:
            counts["starred"] += 1
        if annotated:
            counts["annotated"] += 1
        if starred or annotated:
            notes_doc: dict[str, Any] = {
                "starred": starred,
                "starred_at": archived_iso if starred else None,
                "annotations": (
                    [{"id": f"a{i}-1", "ts": archived_iso, "text": f"批注：{picked_tags[0]} 这条值得复用", "author": ""}]
                    if annotated
                    else []
                ),
            }
            _write_json(obj_dir / "notes.json", notes_doc)

        # 专辑归属
        if source == "xiaohongshu" and rnd.random() < 0.45:
            bkeys = rnd.sample(list(xhs_boards.keys()), k=1 if rnd.random() < 0.8 else 2)
            for bk in bkeys:
                xhs_boards[bk]["notes"].append(source_id)
        elif source == "bilibili" and rnd.random() < 0.80:
            fidx = i % len(BILI_FOLDERS)
            bili_relations[f"1000|{2000 + fidx}|{source_id}"] = {
                "owner_mid": 1000,
                "media_id": 2000 + fidx,
                "folder_title": BILI_FOLDERS[fidx],
                "bvid": source_id,
                "active": True,
                "first_seen": archived_iso,
                "last_seen": archived_iso,
            }

        # 可见笔记 .md
        md_text = _render_visible_md(
            item_id=item_id,
            source=source,
            source_id=source_id,
            canonical_url=canonical_url,
            title=title,
            author_nick=author_nick,
            tags=picked_tags,
            body_paragraphs=body_paras,
            cover_rel=cover_rel,
            cover_w=cover_sz[0],
            cover_h=cover_sz[1],
            extra_imgs=extra_imgs_for_md,
            comments=comments,
            archived_iso=archived_iso,
            is_video=(kind == "video"),
            highlight=annotated,
            note_rel=f"_archive/{source}/{source_id}/notes.json",
            catalog_name="小红书收藏目录",
        )
        (out / visible_rel).write_text(md_text, encoding="utf-8")

        if (i + 1) % 500 == 0 or i + 1 == n:
            print(f"[build_large_vault] generated {i + 1}/{n} ({time.perf_counter() - t_start:.1f}s)", file=sys.stderr)

    # 写入专辑与 B 站收藏关系
    for b in xhs_boards.values():
        b["total"] = len(b["notes"])
        b["checked_total"] = len(b["notes"])
    _write_json(
        arc / "albums.json",
        {"schema": 1, "listed_at": "2026-12-18T12:00:00+10:00", "expected": len(xhs_boards), "list_partial": False, "boards": xhs_boards},
    )
    _write_json(arc / "bilibili-sync" / "relations.json", {"schema": 1, "relations": bili_relations})

    # 部署插件配置并调用目标仓真实 catalog.build()
    _deploy_plugin_and_config(out, repo, python_exe)
    build_s = _run_catalog_build(out, repo, python_exe, lb_home)

    catalog_data = arc / "catalog-data.json"
    search_index = arc / "catalog-search-index.json"
    summary = {
        "vault": str(out),
        "repo": str(repo),
        "counts": counts,
        "xhs_albums": len(xhs_boards),
        "bili_folders": len(BILI_FOLDERS),
        "gen_total_s": round(time.perf_counter() - t_start, 2),
        "catalog_build_s": round(build_s, 2),
        "catalog_data_mb": round(catalog_data.stat().st_size / 1_048_576, 2) if catalog_data.exists() else None,
        "search_index_mb": round(search_index.stat().st_size / 1_048_576, 2) if search_index.exists() else None,
    }
    _write_json(lb_home / "large-vault-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


def switch_repo(out: Path, repo: Path, python_exe: str, lb_home: Path | None = None, *, skip_catalog: bool = False) -> dict[str, Any]:
    """在同一个合成库上切换待测仓库的插件与 catalog 产物，保证跨版本对比数据完全一致（兼容可见/隐藏布局）。"""
    out = out.resolve()
    repo = repo.resolve()
    lb_home = (lb_home or (out.parent / ".lbhome-perf")).resolve()
    lb_home.mkdir(parents=True, exist_ok=True)
    _deploy_plugin_and_config(out, repo, python_exe)
    build_s = 0.0 if skip_catalog else _run_catalog_build(out, repo, python_exe, lb_home)
    arc = out / "._archive" if (out / "._archive").is_dir() else out / "_archive"
    catalog_data = arc / "catalog-data.json"
    search_index = arc / "catalog-search-index.json"
    res = {
        "vault": str(out),
        "repo": str(repo),
        "layout": "hidden" if arc.name == "._archive" else "visible",
        "catalog_build_s": round(build_s, 2),
        "catalog_data_mb": round(catalog_data.stat().st_size / 1_048_576, 2) if catalog_data.exists() else None,
        "search_index_mb": round(search_index.stat().st_size / 1_048_576, 2) if search_index.exists() else None,
    }
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="生成或切换 3500 篇大库性能压测用合成库")
    ap.add_argument("--out", type=Path, required=True, help="合成库目录路径")
    ap.add_argument("--n", type=int, default=3500, help="笔记篇数（默认 3500）")
    ap.add_argument("--repo", type=Path, default=ROOT, help="待测代码仓根目录（默认当前仓）")
    ap.add_argument("--python", dest="python_exe", default=sys.executable, help="用于运行 link_brain catalog 的 Python 路径")
    ap.add_argument("--lb-home", type=Path, default=None, help="隔离的 LINK_BRAIN_HOME 临时目录")
    ap.add_argument("--seed", type=int, default=42, help="随机种子")
    ap.add_argument("--switch-repo", type=Path, default=None, help="不重建文章，仅把现有合成库切换到指定仓库并重跑 catalog")
    args = ap.parse_args()
    if args.switch_repo is not None:
        switch_repo(args.out, args.switch_repo, args.python_exe, args.lb_home)
    else:
        build_vault(args.out, args.n, args.repo, args.python_exe, seed=args.seed, lb_home=args.lb_home)


if __name__ == "__main__":
    main()
