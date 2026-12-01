#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""classify_by_rules.py — 按关键词打分，给批量成果做主题归类，产出 arrange 计划。

为什么需要它
------------
条目上到几百上千条时，逐条人工归类不现实（1161 条 ≈ 92 万字）。本脚本按
「标题 + 文案首段」打分归类，把结果落成 `arrange_by_topic.py` 能直接吃的计划文件，
再用 `--report` 打印分布、抽样与**低置信条目**——低置信的少数派交给人复核即可。

打分规则
--------
- 每个类别一张关键词表，权重 4=定义性、3=强、2=中、1=弱。
- 一条条目对每个类别求和，**分高者胜**；同分按 CATEGORIES 的先后顺序定
  （越靠前的类别越"专属"，越靠后越像兜底）。
- 一个关键词都没命中 → 落到 FALLBACK（默认 `起号涨粉`：人设/情感/日常类按既定口径
  都并入这一类），并在报告里单独列出。

踩坑记录
--------
1. **别用「首命中即归类」的级联写法**。标题常常同时含多个主题词
   （如「产品自带流量需要进行投流么」同时有 产品 / 流量 / 投流），级联会让
   先声明的类别吃掉一切。打分制才能让"更相关"的那一类赢。
2. **`手机` 不能当设备的关键词**。`如何通过手机做直播复盘` 的主话题是复盘，
   标题里的"手机"只是载体。同理 `大屏` 权重必须低于 `复盘/数据`，
   否则「直播复盘大屏怎么看」会被归到设备去。
3. **类别口径一旦定下就不要自作主张增删**（见 SKILL.md 的 arrange 章节）。
   本脚本只认 `--categories` 给的类别，不自己发明类别。

用法：
    python classify_by_rules.py --src ./唐Sir文案_剩余全量 \\
        --out-classify ./merge_plan_items.json --report
"""
import argparse
import json
import os
import re
import sys

CATEGORIES = ["违规合规", "设备实操", "场景搭建", "带货转化",
              "话术技巧", "新手入门", "起号涨粉"]

FALLBACK = "起号涨粉"

# 权重：4=定义性  3=强  2=中  1=弱
# ⚠️ 打分只在**标题**上乘 3 倍，正文只认权重≥3 的词（见 score）。
#    实测：正文里 `工具` `手机` `大屏` `背景` 这类泛词遍地都是，
#    放开正文弱词会把「希希老师开播啦！」这种日常视频打进「设备实操」。
RULES = {
    "违规合规": {
        "违规": 4, "违禁": 4, "限流": 4, "封号": 4, "封禁": 4, "处罚": 4,
        "扣分": 4, "风控": 4, "申诉": 4, "禁词": 4, "红线": 4, "偷梁换柱": 4,
        "举报": 3, "黑粉": 3, "比价违规": 3, "口碑分": 3, "罚款": 3,
        "规避": 3, "新规": 3, "辟谣": 3, "玄学": 3, "避坑": 3, "踩坑": 3,
        "内幕": 3, "税": 2,
    },
    "设备实操": {
        "设备": 4, "相机": 4, "补光灯": 4, "麦克风": 4, "话筒": 4, "声卡": 4,
        "支架": 4, "绿幕": 4, "电脑": 4, "网线": 4, "提词": 4, "装机": 4,
        "直播伴侣": 4, "工具": 3, "网速": 3, "黑科技": 3, "配置": 2,
    },
    "场景搭建": {
        "场景": 4, "置景": 4, "构图": 4, "陈列": 4, "货架": 4, "贴片": 4,
        "布置": 3, "装修": 3, "背景": 3, "灯光": 3,
        "实景": 3, "人货场": 2, "仓库": 2, "工厂": 2, "户外": 2,
    },
    "带货转化": {
        "选品": 4, "货源": 4, "供应链": 4, "卖点": 4, "买点": 4, "成交": 4,
        "下单": 4, "付款": 4, "涨价": 4, "正价": 4, "客单价": 4, "福袋": 4,
        "优惠券": 4, "排品": 4, "过款": 4, "换品": 4, "换款": 4, "库存": 4,
        "爆款": 4, "爆品": 4, "复购": 4, "尾货": 4, "比价": 4, "清仓": 4,
        "转款": 4, "转品": 4, "客单": 3, "产品": 3, "利润": 3, "GMV": 3,
        "选爆": 3, "选货": 3, "转化": 2, "卖货": 2, "卖不动": 3,
        "卖不出": 3, "出单": 3, "打爆": 3, "卖点打造": 4,
        "白牌": 3, "意向客户": 3, "订单": 3, "核销": 3,
    },
    "话术技巧": {
        "话术": 4, "踢单": 4, "逼单": 4, "憋单": 4, "塑品": 4, "留人": 4,
        "停留": 4, "互动": 4, "播感": 4, "感染力": 4, "信任": 4, "共情": 4,
        "点对点": 4, "沟通": 4, "语速": 4, "控场": 4, "开场": 4, "人话": 4,
        "松弛感": 4, "表现力": 4, "情绪价值": 4, "交流感": 4, "应变力": 4,
        "圈人": 3, "分享感": 3, "穿透力": 3, "抑扬顿挫": 3, "圈人群": 3,
        "怎么说": 3, "说话": 3, "表达": 3, "讲解": 3, "节奏": 3, "逻辑": 3,
        "状态": 3, "声音": 3, "背话术": 3, "五步": 3,
        "留不住": 4, "脚本": 3, "话说": 3, "空洞": 3, "背书": 3, "框架": 3,
        "感情": 3, "人性": 3, "福利感": 3,
    },
    "新手入门": {
        "新手": 4, "新人": 4, "小白": 4, "零基础": 4, "萌新": 4, "入门": 4,
        "全步骤": 4, "全流程": 4, "养号": 4, "准备工作": 4, "开播前": 4,
        "第一步": 4, "头像": 4, "简介": 4, "全攻略": 4, "保姆级": 4,
        "赛道": 3, "流程": 3, "步骤": 3, "准备": 3, "必备条件": 3,
        "怎么开始": 3, "快速上手": 3, "从0": 3, "注意什么": 3,
        "需要注意": 3, "什么是": 3, "适合做什么": 3, "阶段": 3,
        "要不要": 2, "复播": 3, "上播": 3,
    },
    "起号涨粉": {
        "起号": 5, "随心推": 5, "千川": 5, "投流": 5, "全域": 5,
        "涨粉": 4, "层级": 4, "极速流": 4, "自然流": 4, "标签": 4, "复盘": 4,
        "数据大屏": 4, "建模": 4, "场观": 4, "流速": 4, "破流": 4,
        "推流": 4, "曝光": 4, "进入率": 4, "拉新": 4, "截流": 4,
        "洗标签": 4, "微付费": 4, "付费": 4, "流量": 3, "在线": 3,
        "人群": 3, "数据": 3, "承接": 3, "诊断": 3, "IP": 3, "人设": 3,
        "同城": 3, "老号": 3, "重启": 3, "高返": 3, "平播": 3, "实体": 3,
        "加团": 3, "短视频": 3, "搜索": 3, "活动": 3, "挂铁": 3,
        "创业": 2, "团队": 2, "学员": 2, "团建": 2, "周年": 2,
    },
}

# 冲突消解：标题出现这些词时，把某类别得分打折
# 实测「卖点场景化」会被「场景」捎带进场景搭建，其实主题是话术。
DEMOTE = [
    ("场景化", "场景搭建", 0.0),
]

NORM = re.compile(r"[\s#、，,。.！!？?【】\[\]（）()…～~·:：;；\-—_/\\'\"“”‘’]+")


def norm(s: str) -> str:
    return NORM.sub("", s or "")


def read_text(path, limit=400):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


BODY_MIN = 9   # 只靠正文定类时，得分必须达到这个门槛（否则算兜底）


def score(title: str, body: str):
    """返回 (类别, 分数, 命中词列表, 判定来源)

    判定来源：`title` / `body` / `fallback`。两段式设计（实测踩过）：
    先只按**标题**打分；标题一个词都没命中（多为「唐Sir·主播培训…」这类通用标题、
    或纯日常文案）才退回**正文**，并且正文得分要过 `BODY_MIN` 门槛。
    一锅端地把标题和正文混在一起打分，会让正文里的 `工具`/`背景`/`工厂` 等泛词
    把「希希老师开播啦！」这种视频硬塞进「设备实操」。
    """
    hay_t, hay_b = norm(title), norm(body)

    def calc(hay, min_w):
        out = {}
        for cat in CATEGORIES:
            s, hits = 0, []
            for kw, w in RULES.get(cat, {}).items():
                if w < min_w:
                    continue
                if kw in hay:
                    s += w
                    hits.append(kw)
            if cat == "场景搭建" and "场景化" in hay_t:
                s = 0                     # 「卖点场景化」≠ 场景搭建
            out[cat] = (s, hits)
        return out

    t = calc(hay_t, 1)
    best_t = max(t.values(), key=lambda v: v[0])[0]
    if best_t > 0:
        for cat in CATEGORIES:            # CATEGORIES 顺序即同分优先级
            s, hits = t[cat]
            if s == best_t and s > 0:
                return cat, s * 3, hits[:4], "title"

    b = calc(hay_b, 3)
    best_b = max(b.values(), key=lambda v: v[0])[0]
    if best_b >= BODY_MIN:
        for cat in CATEGORIES:
            s, hits = b[cat]
            if s == best_b and s >= BODY_MIN:
                return cat, s, hits[:4], "body"

    return FALLBACK, 0, [], "fallback"


def scan(src):
    items = []
    for name in sorted(os.listdir(src)):
        p = os.path.join(src, name)
        if not os.path.isdir(p) or name.startswith("_"):
            continue
        m = re.match(r"^(\d{1,4})_(.+)$", name)
        if not m:
            continue
        txt = os.path.join(p, "文案_纯文本.txt")
        if not os.path.exists(txt):
            continue
        items.append({"tag": f"{int(m.group(1)):04d}", "title": m.group(2),
                      "body": read_text(txt)})
    return items


def main():
    ap = argparse.ArgumentParser(description="按关键词规则给批量成果归类")
    ap.add_argument("--src", required=True, help="batch 输出目录")
    ap.add_argument("--out-classify", required=True,
                    help="输出的 items 映射 JSON（供 merge_plan 的 batch.items 用）")
    ap.add_argument("--categories", default=",".join(CATEGORIES))
    ap.add_argument("--report", action="store_true", help="打印分布/抽样/低置信")
    ap.add_argument("--low-out", default="_low_confidence.txt",
                    help="低置信清单落盘路径（交人工复核）")
    ap.add_argument("--overrides", default="",
                    help="人工覆盖 JSON：{\"0548\": {\"cat\": \"起号涨粉\", \"why\": \"老师开播日常\"}}。"
                         "规则命中不了的少数派（日常/励志/招生类）在这里点名修正，"
                         "覆盖记录会写进 why，日后可追溯")
    ap.add_argument("--sample", type=int, default=8, help="每类抽样条数")
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    if not os.path.isdir(src):
        sys.exit(f"❌ 目录不存在：{src}")
    cats = [c.strip() for c in args.categories.split(",") if c.strip()]
    for c in cats:
        if c not in RULES:
            sys.exit(f"❌ 类别「{c}」没有规则表，请先在 RULES 里定义关键词")

    items = scan(src)
    if not items:
        sys.exit("❌ 没有扫到任何条目（检查序号位宽正则）")

    over = {}
    if args.overrides:
        op = args.overrides if os.path.isabs(args.overrides) \
            else os.path.join(os.getcwd(), args.overrides)
        if os.path.exists(op):
            over = {f"{int(k):04d}" if str(k).isdigit() else str(k): v
                    for k, v in (json.load(open(op, encoding="utf-8-sig")) or {}).items()}
            print(f"载入人工覆盖 {len(over)} 条")
        else:
            print(f"⚠️ 覆盖文件不存在，跳过：{op}")

    out, dist, low, src_stat = {}, {}, [], {}
    for it in items:
        ov = over.get(it["tag"])
        if ov:
            cat = str(ov.get("cat", "")).strip()
            if cat not in cats:
                sys.exit(f"❌ 覆盖里 {it['tag']} 归到未声明类别「{cat}」")
            out[it["tag"]] = {"cat": cat,
                              "why": "人工判定：" + str(ov.get("why", "")).strip()}
            dist[cat] = dist.get(cat, 0) + 1
            src_stat["override"] = src_stat.get("override", 0) + 1
            continue
        cat, sc, hits, source = score(it["title"], it["body"])
        src_stat[source] = src_stat.get(source, 0) + 1
        if hits:
            why = ("标题命中：" if source == "title" else "正文命中：") + "、".join(hits)
        else:
            why = "(无关键词命中，按既定口径兜底)"
        out[it["tag"]] = {"cat": cat, "why": why}
        dist[cat] = dist.get(cat, 0) + 1
        if source != "title":
            low.append((it["tag"], cat, sc, it["title"], it["body"]))

    with open(args.out_classify, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

    print(f"共 {len(items)} 条 → {args.out_classify}")
    for c in cats:
        n = dist.get(c, 0)
        print(f"  {c}: {n}  ({n / len(items) * 100:.1f}%)")
    print(f"判定依据：标题 {src_stat.get('title', 0)} 条 / "
          f"正文 {src_stat.get('body', 0)} 条 / 兜底 {src_stat.get('fallback', 0)} 条 / "
          f"人工覆盖 {src_stat.get('override', 0)} 条")

    # 低置信清单单独落盘，交人工复核
    with open(args.low_out, "w", encoding="utf-8") as f:
        f.write(f"# 低置信条目（共 {len(low)} 条）：标题没给信号，靠正文或口径兜底\n")
        f.write("# 格式：序号\t当前类别\t判定依据\t标题\t正文首段\n\n")
        for t, c, s, ti, bd in low:
            snip = re.sub(r"\s+", " ", bd)[:120]
            f.write(f"{t}\t{c}\t{'正文' if s else '兜底'}\t{ti}\t{snip}\n")
    print(f"低置信清单 → {args.low_out}（{len(low)} 条）")

    if args.report:
        print(f"\n===== 每类抽样 {args.sample} 条 =====")
        title_of = {i["tag"]: i["title"] for i in items}
        for c in cats:
            picks = sorted((t, title_of[t]) for t, v in out.items() if v["cat"] == c)
            print(f"\n--- {c} ---")
            step = max(1, len(picks) // args.sample)
            for t, ti in picks[::step][:args.sample]:
                print(f"    {t}  {ti[:40]}")


if __name__ == "__main__":
    main()
