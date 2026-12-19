"""1218 第一批：评论证据不漂移——「值得看 / 噪音」跟着评论 id 走；命中楼号报真正含关键词的那一楼。
全程合成数据，不联网、不调模型。"""

from __future__ import annotations

import pytest

from link_brain import ask, llm

from test_agentmd_1008 import _comment, _render


def _v1_labels():
    """v1 时：c1 = B（干货，值得看），c2 = C（广告，噪音）。"""
    v1 = [_comment("bb02", "B：先焯水再炖两小时，汤才清"), _comment("cc03", "C：加我微信领优惠券")]
    data = {"valuable_comments": [{"id": "c1", "why": "B 有实操"}], "ads_or_noise": ["c2"]}
    return llm.attach_comment_ids(data, v1)


def test_labels_follow_comment_ids_after_reorder_and_insert():
    data = _v1_labels()
    assert data["valuable_comments"][0]["cid"] == "bb02" and data["ads_or_noise_cids"] == ["cc03"]
    # v2：插进一条新楼、C 排到 B 前面
    v2 = [_comment("ee05", "新楼：收藏了"), _comment("cc03", "C：加我微信领优惠券"),
          _comment("bb02", "B：先焯水再炖两小时，汤才清")]
    labeled = llm.comment_labels(v2)
    valuable, noise = llm.aligned_comment_labels({**data, "_source_version": 1}, labeled, 2)
    assert valuable == {"c3": "B 有实操"} and noise == {"c2"}, "按 id 找回现在的楼号"
    text = _render(source={"note": {"title": "t", "author": {"nickname": "作者", "user_id": "u-author"}}, "comments": v2},
                   vision={"images": []}, extracted={**data, "_source_version": 1})
    body = text.split("## 评论", 1)[1]
    assert "- [c3] 路人：B：先焯水再炖两小时，汤才清\n" in body + "\n", "按 id 对上的那楼被选中"
    assert "值得看" not in body and "B 有实操" not in body, "只用来挑楼，行尾不写模型理由"
    assert "加我微信" not in body, "广告楼照旧剔除"


def test_reply_inserted_does_not_shift_label_to_neighbour():
    v1 = [_comment("a1", "楼主问", subs=[_comment("r1", "第一条回复"), _comment("r2", "第二条：关键步骤")])]
    data = llm.attach_comment_ids({"valuable_comments": [{"id": "c1.2", "why": "关键"}], "ads_or_noise": []}, v1)
    v2 = [_comment("a1", "楼主问", subs=[_comment("r0", "新插进来的回复"), _comment("r1", "第一条回复"),
                                       _comment("r2", "第二条：关键步骤")])]
    valuable, _ = llm.aligned_comment_labels({**data, "_source_version": 1}, llm.comment_labels(v2), 2)
    assert valuable == {"c1.3": "关键"}, "楼中楼插入后不错位到邻居"


def test_legacy_labels_without_ids_only_apply_to_the_same_version():
    legacy = {"valuable_comments": [{"id": "c1", "why": "旧"}], "ads_or_noise": ["c2"], "_source_version": 1}
    labeled = llm.comment_labels([_comment("x1", "甲"), _comment("x2", "乙")])
    assert llm.aligned_comment_labels(legacy, labeled, 1) == ({"c1": "旧"}, {"c2"})
    assert llm.aligned_comment_labels(legacy, labeled, 2) == ({}, set()), "版本对不上：不硬套，宁可不标"


def test_hit_labels_put_the_floor_that_actually_contains_the_term_first():
    labels = [f"c{i}" for i in range(1, 13)]
    texts = {l: f"第{l}楼随便聊聊" for l in labels}
    texts["c8"] = "第c8楼：用 ZQXKEYWORD 这个牌子"
    assert ask._hit_labels_first(labels, texts, ["zqxkeyword"])[:1] == ["c8"]
    assert ask._hit_labels_first(labels, texts, []) == labels


# ---------------------------------------------------------------- 1219：数字 / 否定词不同的句子不是重复；位置不确定就不标说话人

def test_dedupe_keeps_sentences_whose_numbers_or_negation_differ():
    from link_brain.render import dedupe_lines
    for first, second in (("浅烘的豆子我一般建议大家用九十二度左右的热水来慢慢冲煮。", "深烘的豆子我一般建议大家用八十二度左右的热水来慢慢冲煮。"),
                          ("大火煮15分钟就好。", "5分钟就好。"), ("每次加1.5克盐。", "每次加15克盐。"),
                          ("这种豆子开封以后不可以放进冰箱冷藏。", "可以放进冰箱冷藏。"),
                          ("这种豆子开封以后一定不可以放进冰箱里面冷藏保存超过三天。", "这种豆子开封以后一定可以放进冰箱里面冷藏保存超过三天。")):
        assert dedupe_lines(first + second).split("\n") == [first, second]
        assert dedupe_lines(second, first) == second, "正文里说的是另一个数，文字稿这句也要留"
    same = "浅烘的豆子我一般建议大家用九十二度左右的热水来慢慢冲煮。"
    assert dedupe_lines(same + same) == same
    assert dedupe_lines(same.replace("我一般", "我一班"), same) == "", "只是错一个字的重复照旧去掉"


def test_uncertain_hit_reports_a_range_and_no_speaker():
    part = {"comment_labels": ["c1", "c1.1", "c2", "c3"], "speakers": ["评论者：甲（不是作者）", "作者本人回复"]}
    assert ask._hit_where(part, 3) == ("c1–c3", ""), "只知道摘录盖住这几楼：不挑一个人安上去"
    assert ask._hit_where({**part, "matched": 1}, 3) == ("c1", "评论者：甲（不是作者）")
    assert ask._hit_where({"images": ["图5", "图1"], "matched": 1}, 3) == ("图5", "")


def test_segments_hit_uses_the_offset_when_the_same_words_appear_twice():
    segs = [("c1", "同一句话"), ("c2", "别的"), ("c3", "同一句话")]
    text = "\n".join(t for _, t in segs)
    assert ask._segments_hit(segs, text, "同一句话", "\n", text.rfind("同一句话")) == ["c3"]
    assert ask._segments_hit(segs, text, "同一句话", "\n") == ["c1"]


def test_floor_read_keeps_noise_and_comment_image_description():
    from link_brain import render
    comments = [_comment("aa01", "第一楼"), _comment("bb02", "加我领券", subs=[_comment("cc03", "哈哈")])]
    vision = {"images": [{"asset": "raw/v0001/assets/comment-cc03-1.webp", "status": "ok", "ocr": "",
                          "visual": {"status": "ok", "kind": "photo", "text": "一把钛合金地钉"}}]}
    text = render.render_agent_md(source={"note": {"title": "t"}, "comments": comments}, vision=vision,
                                  meta={"source_id": "x1", "current_version": 1}, all_comments=True, floor="c2",
                                  extracted={"ads_or_noise": ["c2"]})
    body = text.split("## 评论\n", 1)[1]
    assert "[c1]" not in body and "加我领券" in body and "哈哈" in body
    assert "一把钛合金地钉（原图：" in body and "comment-cc03-1.webp" in body
    assert "略去" not in body


# 1219 GPT 独立验收退回：近似去重的每个入口都按同一条规则，数字 / 小数 / 否定词不同就都留着
@pytest.mark.parametrize("said, new", [
    ("不能放入冰箱冷藏超过二十四个小时", "能放进冰箱冷藏超过二十四个小时"),     # 模糊匹配从「不」后面开始
    ("不建议放入冰箱冷藏保存", "放入冰箱冷藏保存"),                             # 原样包含，前面是「不建议」
    ("放入冰箱冷藏保存不行", "放入冰箱冷藏保存"),                               # 否定在后面
    ("每次使用15毫升", "每次使用1.5毫升"), ("每次使用1.5毫升", "每次使用5毫升"),
    ("每次加入1-2勺白糖", "每次加入12勺白糖"), ("每次加入1/2勺白糖", "每次加入1-2勺白糖"),
    ("每次先加1\n5克盐再搅拌均匀", "15克盐再搅拌均匀"),                          # 上一行的尾数和下一行的开头不连成一个数
    ("请不要在阳光下直接暴晒", "请在阳光下直接暴晒"),
    ("Do not store it in the fridge", "Do store it in the fridge"),
])
def test_near_duplicate_rules_are_the_same_everywhere(said, new):
    from link_brain import agentmd
    from link_brain.render import dedupe_lines
    assert dedupe_lines(new, said) == new
    assert agentmd.screen_units(new, said, legacy=False) == [new], "画面文字 vs 正文 / 转写"
    both = said.split("\n") + [new]
    assert agentmd.screen_units("\n".join(both), "", legacy=False)[-1] == new, "画面文字自己和自己比"
    assert agentmd.clean_description(new, said) == new, "识图描述 vs 图上文字"


def test_real_duplicates_are_still_dropped():
    from link_brain import agentmd
    from link_brain.render import dedupe_lines
    for said, new in [("烤箱提前预热至180度，再放入面包。", "烤箱提前预热至180度 再放入面包"), ("今天不急。面包要放入冰箱冷藏保存", "面包要放入冰箱冷藏保存"),
                      ("早上8：30开门营业", "早上8:30开门营业"), ("加两勺糖拌匀，不要太多", "加两勺糖拌匀"), ("开封后不建议放入冰箱冷藏", "开封后不建议放入冰箱冷葳")]:
        assert dedupe_lines(new, said) == "" and agentmd.screen_units(new, said, legacy=False) == [], (said, new)
