#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""arrange_by_topic.py — 把批量提取结果按内容主题整理成「扁平文案库」。

上游：douyin_transcript.py batch 产出的 <src>/NN_标题/ 目录树
下游：<out>/NN_类别/<标题>.txt
      —— txt 直接以视频标题命名，类别目录下一层就是文案本身，没有中间层文件夹。

设计要点（踩坑换来的，改动前先读）：
1. **txt 是「上提并改名」，不是复制**：先把 <src>/NN_标题/文案_纯文本.txt 移到类别目录下
   并改名为 <NN_标题>.txt，再把剩下的原文件夹整体挪走 —— 顺序反了就拿不到文案了。
2. **原文件夹里还有值钱的东西**（字幕核对图、meta.json、segments.json…），不是空壳。
   默认整体移进 <out>/_原始数据（隐藏）/ 并给它设 Hidden 属性（资源管理器里看不见），
   而不是直接删。要真删得显式写 --raw delete。
3. **索引里的链接必须同步改**，否则全变死链。文件名里的空格会被写成 %20、
   `#` 会被写成 %23，所以匹配时要同时试「原样」「%20 编码」「%23 编码」几种形式
   —— 实测空格漏过一次、`#` 又漏过一次（标题带 `#` 的条目链接会被当成页内锚点，
   点开必失效，而文件在磁盘上确实存在，纯翻目录发现不了）。
4. 本脚本**只用标准库**，不依赖 httpx/playwright/whisper，没装依赖的机器也能跑。

用法：
    python arrange_by_topic.py --src ./唐Sir文案_最新30条 \\
                               --out ./唐Sir文案_分类 \\
                               --plan ./分类计划.json

分类计划 JSON（assignments 的 key = 原批次序号）：
    {
      "categories":     ["新手入门", "设备实操", "..."],
      "category_notes": {"新手入门": "开播前的准备动作"},
      "assignments":    {"05": "新手入门", "11": "新手入门"},
      "reasons":        {"05": "在 App 内设置流量反馈的六步操作"}
    }
"""
import argparse
import csv
import ctypes
import json
import os
import re
import shutil
import sys
import time

FILE_ATTRIBUTE_HIDDEN = 0x2
ARCHIVE_NAME = "_原始数据（隐藏）"
UNCATEGORIZED = "未归类"
NAME_LIMIT = 60


# ---------------------------------------------------------------- 小工具

def log(*a):
    print(*a, flush=True)


def enc(name: str) -> str:
    """Markdown 链接里必须转义「空格」和「#」，否则链接会断。

    - 空格 → `%20`：文件名带空格是常态
    - `#` → `%23`：**实测踩过**。视频标题里出现 `#` 时（例如
      「我的老板唐sir是个渣男 #」），原样写进链接会被 Markdown/浏览器
      当成**页内锚点分隔符**，`#` 之后的部分被当作 fragment 丢掉，
      点开必 404。文件在磁盘上确实存在，所以纯看目录发现不了。
    """
    return (name or "").strip().replace(" ", "%20").replace("#", "%23")


def cell(s) -> str:
    """表格单元格转义：竖线会破坏 Markdown 表格。"""
    return (s or "").replace("|", "｜").replace("\n", " ").strip()


def read_json(path, default=None):
    if not path or not os.path.exists(path):
        return default
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def hide(path) -> bool:
    try:
        return bool(ctypes.windll.kernel32.SetFileAttributesW(str(path),
                                                              FILE_ATTRIBUTE_HIDDEN))
    except Exception:
        return False


def norm_tag(k) -> str:
    k = str(k).strip()
    return k.zfill(2) if k.isdigit() else k


# ---------------------------------------------------------------- 计划文件

def load_plan(path):
    d = read_json(path)
    if not isinstance(d, dict):
        sys.exit(f"❌ 读不到分类计划：{path}")
    asg_raw = d.get("assignments") or {}
    if not asg_raw:
        sys.exit("❌ 分类计划里 assignments 是空的，不知道每条归哪一类。")
    asg = {norm_tag(k): str(v).strip() for k, v in asg_raw.items()}
    cats = [str(c).strip() for c in (d.get("categories") or []) if str(c).strip()]
    notes = {str(k).strip(): str(v).strip()
             for k, v in (d.get("category_notes") or {}).items()}
    reasons = {norm_tag(k): str(v).strip()
               for k, v in (d.get("reasons") or {}).items()}
    return cats, asg, notes, reasons


def category_order(cats, asg):
    """类别顺序：以计划里的 categories 为准，没列到的按 assignments 出现顺序补在后面。"""
    order = []
    for c in cats:
        if c not in order:
            order.append(c)
    for c in asg.values():
        if c not in order:
            order.append(c)
    if UNCATEGORIZED not in order:
        order.append(UNCATEGORIZED)
    return order


# ---------------------------------------------------------------- 扫描上游

def scan_folders(src):
    """找出 <src>/NN_标题/ 形态的成果文件夹，带上它的纯文本稿路径。"""
    items = []
    for name in sorted(os.listdir(src)):
        p = os.path.join(src, name)
        if not os.path.isdir(p) or name.startswith("_"):
            continue
        m = re.match(r"^(\d{1,4})_(.+)$", name)
        if not m:
            continue
        txt = None
        for cand in ("文案_纯文本.txt", "transcript_plain.txt"):
            fp = os.path.join(p, cand)
            if os.path.exists(fp):
                txt = fp
                break
        items.append({"tag": m.group(1).zfill(2), "folder": name,
                      "path": p, "txt": txt})
    return items


def parse_batch_index(src):
    """解析 batch 的 00_总目录.md 表格 → {tag: {title, author, duration}}。"""
    fp = os.path.join(src, "00_总目录.md")
    if not os.path.exists(fp):
        return {}
    out = {}
    row = re.compile(r"^\|\s*(\d{1,4})\s*\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|\s*$")
    with open(fp, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            m = row.match(line.strip())
            if not m:
                continue
            tag, title, author, dur = (m.group(1).zfill(2), m.group(2).strip(),
                                       m.group(3).strip(), m.group(4).strip())
            if not re.match(r"^[\d.]+s$", dur):       # 时长列才认，过滤失败表格
                continue
            out[tag] = {"title": title, "author": author,
                        "duration": dur.rstrip("s")}
    return out


def folder_meta(d):
    """从成果文件夹里补元数据（总目录缺失或没写全时用）。"""
    m = read_json(os.path.join(d, "meta.json"), {}) or {}
    meta = m.get("meta") or {}
    dur = None
    try:
        with open(os.path.join(d, "segments.json"), encoding="utf-8") as f:
            dur = json.load(f).get("duration")
    except Exception:
        pass
    return {"video_id": m.get("video_id") or "",
            "title": meta.get("title") or "",
            "author": meta.get("author") or "",
            "date": meta.get("publish_date") or "",
            "duration": dur}


# ---------------------------------------------------------------- 归一化链接

def safe_stem(folder):
    """文件夹名本身就是标题（含两位序号前缀），这里只做长度保护。"""
    return folder if len(folder) <= NAME_LIMIT + 12 else folder[:NAME_LIMIT + 12]


def fix_links_in(path, folder, new_target):
    """把索引文件里指向「原视频文件夹」的链接改成指向扁平后的 txt。

    ⚠️ 文件夹名里的空格在旧链接中可能是 %20，**`#` 可能是 %23**，
    三种形式都要匹配（实测空格漏过一次、`#` 也漏过一次）。
    """
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        txt = f.read()
    orig, n = txt, 0
    stems = {folder, folder.replace(" ", "%20"),
             folder.replace("#", "%23"), enc(folder)}
    for stem in stems:
        for tail in ("/文案.md", "/"):
            old = f"](./{stem}{tail})"
            c = txt.count(old)
            if c:
                txt = txt.replace(old, f"]({new_target})")
                n += c
    if txt != orig and n:
        write_text(path, txt)
    return n


# ---------------------------------------------------------------- 生成索引

def write_overview(order, grouped, order_meta, notes, archives, raw_mode, src):
    L = ["# 口播文案分类总览", "",
         f"- 来源：`{os.path.basename(src.rstrip(os.sep))}`"
         f"（{sum(len(v) for v in grouped.values())} 条已归档）",
         f"- 整理时间：{time.strftime('%Y-%m-%d %H:%M')}",
         "- 归档位置：本目录", "",
         "## 目录结构（已扁平化，无中间层文件夹）", "",
         "```",
         "本目录/",
         "├── 00_分类总览.md        ← 本文件",
         "├── 00_分类清单.csv       ← 序号 / 分类 / 标题 / 时长 / 作者 / 文件路径",
         "├── 00_分类映射.json      ← 每条归到哪一类、依据是什么",
         "├── 01_<类别>/",
         "│   ├── 00_本类文案合集.md",
         "│   └── <标题>.txt        ← 文件名就是视频标题，点开即读",
         "└── " + ARCHIVE_NAME + "/   ← 原始素材（已设隐藏属性）",
         "```", "",
         "**每个 `.txt` 的文件名就是这条视频的标题**（保留原序号前缀），"
         "类别目录下不再有同名子文件夹。", ""]

    if archives:
        L += ["## `" + ARCHIVE_NAME + "` 里放了什么", "",
              "整理时把每个视频文件夹中**除纯文本稿之外**的内容整体移到了这里"
              "（并设了隐藏属性，资源管理器默认看不见）：", "",
              "| 内容 | 为什么留着 |", "|---|---|",
              "| `字幕核对图/` | 从抽帧里裁出的字幕带放大图，"
              "是核对、订正机器识别错字（品牌名、行业术语）的唯一材料 |",
              "| `meta.json` | 溯源用：视频 ID、原始链接、发布时间、互动数据 |",
              "| `segments.json` | 识别分段原始数据，可重新生成带时间戳的稿子 |",
              "| `文案.md` / `文案_带时间戳.txt` | 排版版与带时间戳版文案 |",
              "| `page.png` | 抓取时的视频页截图，作为来源佐证 |", "",
              "> 想看隐藏数据：资源管理器「查看」选项卡勾上**隐藏的项目**。",
              "> 确认不需要的话，直接删掉整个目录即可。", ""]
    elif raw_mode == "delete":
        L += ["## 原始素材", "",
              "> 本次以 `--raw delete` 运行，**原始素材（字幕核对图、meta.json 等）已被删除**。",
              "> 如需保留，下次改用默认的 `--raw hide`。", ""]

    L += ["## 分类统计", "", "| # | 分类 | 条数 | 本类文案合集 |", "|---|---|---|---|"]
    for i, cat in enumerate(order, 1):
        items = grouped.get(cat) or []
        if not items:
            continue
        d = order_meta[cat]
        L.append(f"| {i} | {cat} | {len(items)} | "
                 f"[00_本类文案合集.md](./{enc(d)}/00_本类文案合集.md) |")
    L += [f"| | **合计** | **{sum(len(v) for v in grouped.values())}** | |", ""]

    for i, cat in enumerate(order, 1):
        items = grouped.get(cat) or []
        if not items:
            continue
        L += [f"## {i}. {cat}　（{len(items)} 条）", ""]
        note = notes.get(cat)
        if note:
            L += [f"> {note}", ""]
        for it in items:
            d = order_meta[cat]
            L.append(f"- [{it['tag']} {it['title_plain']}]"
                     f"(./{enc(d)}/{enc(it['stem'])}.txt)　— {it['duration'] or '-'}s")
        L.append("")
    return "\n".join(L)


def write_csv(path, order, grouped, order_meta):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "分类", "标题", "时长(s)", "作者", "发布日期", "相对路径"])
        for cat in order:
            d = order_meta[cat]
            for it in (grouped.get(cat) or []):
                w.writerow([it["tag"], cat, it["title_plain"], it["duration"] or "",
                            it["author"], it["date"],
                            f"{d}/{it['stem']}.txt"])


def write_plan_out(path, cats, asg, notes, reasons, src):
    data = {
        "source": os.path.basename(src.rstrip(os.sep)),
        "created": time.strftime("%Y-%m-%d"),
        "categories": cats,
        "category_notes": notes,
        "note": "assignments 的 key 为原批次序号，value 为归入的分类名。"
                "要调整分类：把 _原始数据（隐藏） 里的原文件夹移回上游目录，"
                "改本文件的 assignments 后重跑 arrange_by_topic.py；"
                "只改个别条目也可以直接手工移动 txt。",
        "assignments": dict(sorted(asg.items())),
        "reasons": dict(sorted(reasons.items())),
    }
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def write_digest(path, cat, note, items, cat_dirname):
    L = [f"# {cat}　（{len(items)} 条）", ""]
    if note:
        L += [f"> 归类说明：{note}", ""]
    for it in items:
        L += [f"## {it['tag']}　{it['title_full']}", "",
              f"*作者：{it['author'] or '未知'}　时长 {it['duration'] or '-'}s　"
              f"[{it['stem']}](./{enc(it['stem'])}.txt)*", "",
              it["text"] or "（无文案）", ""]
    write_text(path, "\n".join(L))


def scan_library(out, order_meta):
    """扫描**已归档好的库**，反推出 items —— 供 --reindex 与分批续跑后重建索引用。

    为什么不直接用上游目录扫：分批续跑时上游目录里的条目已被逐批搬空，
    只能从成品库里反推。tag 取扁平 txt 的 `NNNN_` 前缀，stem 就是 txt 去掉后缀，
    元数据优先读隐藏归档里那份 `meta.json`（还在），读不到就留空。
    """
    grouped = {}
    for cat, dirname in order_meta.items():
        cdir = os.path.join(out, dirname)
        if not os.path.isdir(cdir):
            continue
        rows = []
        for fn in sorted(os.listdir(cdir)):
            if not fn.lower().endswith(".txt") or fn.startswith("00_"):
                continue
            stem = fn[:-4]
            m = re.match(r"^(\d{1,4})_", stem)
            if not m:
                continue
            raw = os.path.join(out, ARCHIVE_NAME, dirname, stem)
            meta = (folder_meta(raw) if os.path.isdir(raw) else
                    {"title": "", "author": "", "date": "", "duration": ""})
            full = meta.get("title") or stem
            plain = re.sub(r"#[^\s#]+", " ", full)
            plain = re.sub(r"\s+", " ", plain).strip() or stem
            txt = os.path.join(cdir, fn)
            rows.append({
                "tag": m.group(1).zfill(2), "folder": stem, "stem": stem,
                "path": raw, "txt": txt,
                "title_full": full, "title_plain": plain,
                "author": meta.get("author") or "",
                "duration": meta.get("duration") or "",
                "date": meta.get("date") or "",
                "text": open(txt, encoding="utf-8", errors="replace").read().strip(),
            })
        grouped[cat] = rows
    return grouped


def rebuild_index(out, order_meta, notes, asg, reasons, src_label):
    """按当前库内实际内容重写全部索引文件（不动任何 txt / 原素材）。"""
    grouped = scan_library(out, order_meta)
    order = [c for c in order_meta if grouped.get(c)]
    archived = 0
    root = os.path.join(out, ARCHIVE_NAME)
    if os.path.isdir(root):
        for _r, _d, fs in os.walk(root):
            archived += len([x for x in fs if x == "meta.json"])
    os.makedirs(out, exist_ok=True)
    write_text(os.path.join(out, "00_分类总览.md"),
               write_overview(order, grouped, order_meta, notes, archived,
                              "hide", src_label))
    write_csv(os.path.join(out, "00_分类清单.csv"), order, grouped, order_meta)
    write_plan_out(os.path.join(out, "00_分类映射.json"), order, asg, notes,
                   reasons, src_label)
    for cat in order:
        write_digest(os.path.join(out, order_meta[cat], "00_本类文案合集.md"),
                     cat, notes.get(cat), grouped[cat], order_meta[cat])
    total = sum(len(v) for v in grouped.values())
    log(f"✅ 索引已重建：{total} 条 / {len(order)} 类")
    for cat in order:
        log(f"   [{order_meta[cat]}] {len(grouped[cat])} 条")
    return total


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(
        description="把批量文案按内容主题整理成扁平文案库")
    ap.add_argument("--src", required=True,
                    help="batch 的输出目录（内含 NN_标题/ 文件夹）")
    ap.add_argument("--out", required=True, help="分类库输出目录")
    ap.add_argument("--plan", required=True,
                    help="分类计划 JSON：categories / assignments / reasons")
    ap.add_argument("--raw", choices=["hide", "keep", "delete"], default="hide",
                    help="原视频文件夹的去向：hide=移入隐藏归档（默认）｜"
                         "keep=留在类别目录里｜delete=直接删除")
    ap.add_argument("--reveal", action="store_true",
                    help="归档目录不设隐藏属性（--raw hide 时生效）")
    ap.add_argument("--no-link-fix", action="store_true",
                    help="不改写上游索引（00_总目录.md / 00_全部文案合集.md）的链接")
    ap.add_argument("--force", action="store_true",
                    help="输出目录非空时也继续")
    ap.add_argument("--limit", type=int, default=0,
                    help="本次最多处理多少条（0=全部）。用于**分批续跑**：一次性挪上千个"
                         "文件夹很容易被运行环境掐断（实测 1350 条挪到第 616 条时进程被杀），"
                         "分批跑就不会白费，索引最后用 --reindex 重建")
    ap.add_argument("--reindex", action="store_true",
                    help="只按当前库内实际内容重建 00_分类总览/清单/映射 与各类合集，"
                         "不做任何文件移动。分批续跑收尾时用")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不动文件")
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    out = os.path.abspath(args.out)

    cats, asg, notes, reasons = load_plan(args.plan)
    order = category_order(cats, asg)
    order_meta = {c: f"{i:02d}_{c}" for i, c in enumerate(order, 1)}

    if args.reindex:
        if not os.path.isdir(out):
            sys.exit(f"❌ 库目录不存在：{out}")
        rebuild_index(out, order_meta, notes, asg, reasons,
                      os.path.basename(src.rstrip(os.sep)) or "(已归档)")
        return

    if not os.path.isdir(src):
        sys.exit(f"❌ 上游目录不存在：{src}")
    if os.path.exists(out) and os.listdir(out) and not (args.force or args.limit):
        sys.exit(f"❌ 输出目录非空：{out}\n   确认要往里写就加 --force")

    items = scan_folders(src)
    if args.limit and len(items) > args.limit:
        log(f"--limit {args.limit}：本次只处理 {args.limit} 条，"
            f"剩余 {len(items) - args.limit} 条下次续跑")
        items = items[:args.limit]
    if not items:
        sys.exit(f"❌ 在 {src} 里没找到 NN_标题/ 形态的成果文件夹。\n"
                 "   可能原因：① 还没跑 batch 提取文案；"
                 "② 这个目录已经整理过了（成果文件夹已移走）。\n"
                 f"   若是想调整分类，请先把 {ARCHIVE_NAME} 里的原文件夹"
                 "移回上游目录再重跑。")

    idx = parse_batch_index(src)
    log(f"上游目录：{os.path.basename(src)}")
    log(f"发现成果文件夹 {len(items)} 个，分类计划覆盖 "
        f"{len(set(asg) & {i['tag'] for i in items})} 个")

    # 补齐元数据
    for it in items:
        m = folder_meta(it["path"])
        row = idx.get(it["tag"]) or {}
        full = row.get("title") or m["title"] or it["folder"]
        plain = re.sub(r"#[^\s#]+", " ", full)
        plain = re.sub(r"\s+", " ", plain).strip() or it["folder"]
        it.update({
            "title_full": full,
            "title_plain": plain,
            "author": row.get("author") or m["author"],
            "duration": row.get("duration") or m["duration"] or "",
            "date": m["date"],
            "stem": safe_stem(it["folder"]),
            "text": (open(it["txt"], encoding="utf-8",
                          errors="replace").read().strip() if it["txt"] else ""),
        })

    # 分派
    grouped = {c: [] for c in order}
    for it in items:
        cat = asg.get(it["tag"]) or UNCATEGORIZED
        grouped.setdefault(cat, []).append(it)
    # ⚠️ 类别编号必须按**计划里的完整顺序**算，不能按「本次实际有条目的类别」算。
    #    否则用 --limit 分批续跑时，某一批里恰好没有某类（例如这一批全是「话术技巧」），
    #    后面的类别编号就会整体前移，凭空长出第二个「03_场景搭建」这种重复目录。
    order_all = list(order)
    if grouped.get(UNCATEGORIZED):
        order_all.append(UNCATEGORIZED)
    order_meta = {c: f"{i:02d}_{c}" for i, c in enumerate(order_all, 1)}
    order = [c for c in order_all if grouped.get(c)]

    no_txt = [i["folder"] for i in items if not i["txt"]]
    if no_txt:
        log(f"⚠️  {len(no_txt)} 个文件夹里没有纯文本稿，只会归档原素材：")
        for n in no_txt:
            log("     " + n)

    for cat in order:
        names = ", ".join(x["tag"] for x in grouped[cat])
        log(f"  [{order_meta[cat]}]  {len(grouped[cat])} 条  {names}")

    if args.dry_run:
        log("\n--dry-run：以上为预览，未改动任何文件。")
        return

    # ---- 落盘
    os.makedirs(out, exist_ok=True)
    archive_root = os.path.join(out, ARCHIVE_NAME)
    archived = 0
    for cat in order:
        cdir = os.path.join(out, order_meta[cat])
        os.makedirs(cdir, exist_ok=True)
        for it in grouped[cat]:
            # 1) 整个文件夹先挪进类别目录
            moved = os.path.join(cdir, it["folder"])
            if os.path.exists(moved):
                shutil.rmtree(moved, ignore_errors=True)
            shutil.move(it["path"], moved)
            # 2) 把纯文本稿「上提并改名」—— 必须在挪走文件夹之前做
            if it["txt"]:
                src_txt = os.path.join(moved, "文案_纯文本.txt")
                if not os.path.exists(src_txt):
                    src_txt = os.path.join(moved, "transcript_plain.txt")
                if os.path.exists(src_txt):
                    shutil.move(src_txt, os.path.join(cdir, it["stem"] + ".txt"))
            # 3) 剩下的原文件夹按 --raw 处理
            if args.raw == "hide":
                dst = os.path.join(archive_root, order_meta[cat], it["folder"])
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(moved, dst)
                archived += 1
            elif args.raw == "delete":
                shutil.rmtree(moved, ignore_errors=True)
            # keep: 原地不动

    if archived:
        os.makedirs(archive_root, exist_ok=True)
        if not args.reveal:
            hide(archive_root)
        log(f"原始素材已归档：{ARCHIVE_NAME}/（{archived} 个文件夹"
            f"{'' if args.reveal else '，已设隐藏属性'}）")

    # ---- 生成索引
    # --limit 分批时不写索引：这时 grouped 只是一批的残缺内容，
    # 写出去反而造成「清单比实际少」的误导。索引留给收尾的 --reindex 一次性重建。
    if args.limit:
        log("（--limit 分批模式：跳过索引生成，全部挪完后用 --reindex 重建）")
    else:
        write_text(os.path.join(out, "00_分类总览.md"),
                   write_overview(order, grouped, order_meta, notes,
                                  archived, args.raw, src))
        write_csv(os.path.join(out, "00_分类清单.csv"), order, grouped, order_meta)
        write_plan_out(os.path.join(out, "00_分类映射.json"), order,
                       {k: v for k, v in asg.items()}, notes, reasons, src)
        for cat in order:
            write_digest(os.path.join(out, order_meta[cat], "00_本类文案合集.md"),
                         cat, notes.get(cat), grouped[cat], order_meta[cat])

    # ---- 改写上游索引的链接
    if not args.no_link_fix:
        fixed = 0
        for it in items:
            cat = asg.get(it["tag"]) or UNCATEGORIZED
            if cat not in order_meta:
                continue
            target = os.path.join(out, order_meta[cat], it["stem"] + ".txt")
            rel = os.path.relpath(target, src).replace(os.sep, "/")
            link = "./" + enc(rel)
            for name in ("00_总目录.md", "00_全部文案合集.md"):
                fixed += fix_links_in(os.path.join(src, name), it["folder"], link)
        if fixed:
            log(f"上游索引链接已改写 {fixed} 处")

    log("")
    log(f"✅ 完成：{len(items)} 条 → {out}")
    log(f"   {len(order)} 个类别目录，每类含 00_本类文案合集.md + <标题>.txt")
    log("   入口：00_分类总览.md")
    if args.limit:
        left = len(scan_folders(src))
        log(f"   上游还剩 {left} 条，重复跑同一条命令即可续；"
            "全部挪完后执行一次 --reindex 重建索引。")


if __name__ == "__main__":
    main()
