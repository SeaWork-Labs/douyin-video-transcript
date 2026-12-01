#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""merge_into_library.py — 把「已有分类库」与「新的 batch 输出」合并成一个统一编号的上游目录。

解决的问题
----------
`douyin_transcript.py batch` 每跑一批，成果文件夹的编号都是从 001 开始的。
跑了第二批以后，两批的编号会撞车（都是 001_标题、002_标题…），
直接往同一个分类库里塞会出现重号、乱序。

本脚本负责：先把两批**按时间倒序重新统一编号**，收进一个 staging 目录，
再交给 arrange_by_topic.py 一次性归档 —— 这样类别目录里的排序才是连贯的。

典型链路
--------
    # 1) 先做一批新的
    python douyin_transcript.py batch 新清单.txt -o 唐Sir文案_第31-130条
    # 2) 写好合并计划（见下），合并成统一编号的上游目录
    python merge_into_library.py --plan merge_plan.json \\
        --stage ./唐Sir_合并源 --arrange-plan ./分类计划.json
    # 3) 归档（旧库先改名让位，新库再用回原名）
    python arrange_by_topic.py --src ./唐Sir_合并源 --out ./唐Sir文案_合并 \\
        --plan ./分类计划.json

合并计划 merge_plan.json
------------------------
    {
      "categories":     ["新手入门", "设备实操", "..."],
      "category_notes": {"新手入门": "开播前的准备动作"},
      "sources": [
        { "lib": "唐Sir文案_分类" },
        { "batch": "唐Sir文案_第31-130条",
          "items": {
            "001": {"cat": "新手入门", "why": "新人最容易踩的六个坑"},
            "003": {"cat": "话术技巧", "why": "用数字描述颜色促单"}
          } }
      ]
    }

- `lib` 来源会**自动**读它自己的 `00_分类映射.json`（拿分类与理由）和
  `_原始数据（隐藏）/` 里的原文件夹 + 各类别目录下的扁平 txt。
- `batch` 来源的 `items` 的 key 是**该批次里的原序号**（就是 001/002…），
  值里的 `cat` 必须在 `categories` 里。
- 没有 `items` 条目的批次序号会被跳过（比如失败的、没有纯文本稿的）。

踩坑记录（改动前先读）
----------------------
1. **旧库归档目录名带序号前缀**（`04_话术技巧`），取分类名时必须先剥掉 `\\d+_`，
   否则会凭空多出一批「04_话术技巧」这种脏类别。
2. **txt 是「先上提改名、再挪文件夹」**：先把 `文案_纯文本.txt` 挪到新文件夹里改名，
   再移动原文件夹，顺序反了就拿不到文案。
3. 统一编号只认**成功条目**，失败条目（无音轨）不进 staging，所以编号是连续的。
4. **序号位宽必须写宽**：批次条目超过 999 条时编号是 4 位（`0931_标题`、`1472_标题`）。
   正则若只写 `\\d{1,3}`，这些文件夹会被 `re.match` **静默跳过**——不报错、不提示，
   结果是「合并成功但条目少了一大截」。已统一用 `\d{1,4}`，批次键按 `f"{n:04d}"` 生成。
5. **统一编号固定 4 位补零**（`0001`…`1350`）。以前按 `f"{i:03d}"` 生成，条目过千后
   会混出 3 位与 4 位（`099` / `1000`），而 `sorted()` 是字典序 —— `1000` 会排到 `101`
   前面，类别目录里的顺序当场乱掉。补零到 4 位后字典序 = 数字序。
"""
import argparse
import json
import os
import re
import shutil
import sys


def log(*a):
    print(*a, flush=True)


def read_json(path, default=None):
    if not path or not os.path.exists(path):
        return default
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def num_of(name):
    m = re.match(r"^(\d{1,4})_", name)
    return int(m.group(1)) if m else None


def title_of(name):
    m = re.match(r"^\d{1,4}_(.+)$", name)
    return m.group(1) if m else name


def collect_from_lib(lib):
    """已有分类库 → [(旧序号, 分类, 原文件夹路径, 扁平txt路径, 标题)]"""
    raw_root = os.path.join(lib, "_原始数据（隐藏）")
    if not os.path.isdir(raw_root):
        sys.exit(f"❌ {lib} 里没有 _原始数据（隐藏）/，无法作为 lib 来源合并。\n"
                 "   （若旧库已被 --raw delete 过，请改用 batch 来源。）")
    items = []
    for cat_dir in sorted(os.listdir(raw_root)):
        cdir = os.path.join(raw_root, cat_dir)
        if not os.path.isdir(cdir):
            continue
        cat = re.sub(r"^\d+_", "", cat_dir)      # 坑 1：剥掉序号前缀
        for fn in sorted(os.listdir(cdir)):
            fp = os.path.join(cdir, fn)
            if not os.path.isdir(fp):
                continue
            n = num_of(fn)
            flat = os.path.join(lib, cat_dir, fn + ".txt")
            if n is None or not os.path.exists(flat):
                log(f"  ⚠️ 跳过（找不到扁平 txt）：{cat_dir}/{fn}")
                continue
            items.append({"n": n, "cat": cat, "raw": fp, "flat": flat,
                          "title": title_of(fn)})
    items.sort(key=lambda x: x["n"])
    return items


def collect_from_batch(batch):
    """batch 输出目录 → {原序号: 文件夹路径}（只收有纯文本稿的）"""
    out = {}
    for fn in sorted(os.listdir(batch)):
        fp = os.path.join(batch, fn)
        if not os.path.isdir(fp) or fn.startswith("_") or fn == "logs":
            continue
        n = num_of(fn)
        if n is None:
            continue
        if not os.path.exists(os.path.join(fp, "文案_纯文本.txt")):
            log(f"  ⚠️ 跳过（无纯文本稿）：{fn}")
            continue
        out[f"{n:04d}"] = {"path": fp, "title": title_of(fn)}
    return out


def main():
    ap = argparse.ArgumentParser(
        description="把已有分类库与新批次合并成统一编号的上游目录")
    ap.add_argument("--plan", required=True, help="合并计划 JSON")
    ap.add_argument("--stage", required=True, help="输出的 staging 目录（需为空/不存在）")
    ap.add_argument("--arrange-plan", required=True,
                    help="输出的 arrange_by_topic.py 分类计划 JSON")
    ap.add_argument("--base", default=".",
                    help="相对路径的基准目录（默认当前目录）")
    args = ap.parse_args()

    base = os.path.abspath(args.base)
    # ⚠️ 相对路径一律按 --base 解析，否则 --base 指向别处时会找不到计划文件
    plan_path = (args.plan if os.path.isabs(args.plan)
                 else os.path.join(base, args.plan))
    plan = read_json(plan_path)
    if not plan:
        sys.exit(f"❌ 读不到合并计划：{plan_path}")
    cats = [str(c).strip() for c in (plan.get("categories") or []) if str(c).strip()]
    notes = plan.get("category_notes") or {}
    sources = plan.get("sources") or []
    if not cats or not sources:
        sys.exit("❌ 计划里 categories / sources 不能为空。")

    stage = os.path.abspath(os.path.join(base, args.stage))
    if os.path.exists(stage) and os.listdir(stage):
        sys.exit(f"❌ staging 目录非空：{stage}")

    # ---- 收集所有条目，按 sources 顺序 + 各自内部顺序排列
    rows = []          # (来源名, 原序号, 分类, 理由, 移动用的数据)
    for s in sources:
        if "lib" in s:
            lib = os.path.abspath(os.path.join(base, s["lib"]))
            if not os.path.isdir(lib):
                sys.exit(f"❌ lib 来源不存在：{lib}")
            got = collect_from_lib(lib)
            log(f"[lib] {s['lib']}：{len(got)} 条")
            for it in got:
                rows.append({"src": s["lib"], "tag": f"{it['n']:02d}",
                             "cat": it["cat"], "why": "(沿用旧库)",
                             "kind": "lib", "data": it})
        elif "batch" in s:
            batch = os.path.abspath(os.path.join(base, s["batch"]))
            if not os.path.isdir(batch):
                sys.exit(f"❌ batch 来源不存在：{batch}")
            got = collect_from_batch(batch)
            items = s.get("items") or {}
            log(f"[batch] {s['batch']}：可合并 {len(got)} 条，计划给了 {len(items)} 条的归类")
            missing = [k for k in got if k not in items]
            if missing:
                log(f"  ⚠️ 有 {len(missing)} 条没写归类，将跳过：{', '.join(missing[:10])}"
                    f"{' …' if len(missing) > 10 else ''}")
            for tag in sorted(got):
                if tag not in items:
                    continue
                cat = str(items[tag].get("cat", "")).strip()
                why = str(items[tag].get("why", "")).strip()
                if cat not in cats:
                    sys.exit(f"❌ {s['batch']} 的 {tag} 归到未声明类别「{cat}」")
                rows.append({"src": s["batch"], "tag": tag, "cat": cat, "why": why,
                             "kind": "batch", "data": got[tag]})
        else:
            sys.exit("❌ sources 里每项要么是 {\"lib\": ...} 要么是 {\"batch\": ...}")

    if not rows:
        sys.exit("❌ 一条可合并的条目都没有。")

    # ---- 统一编号 + 写计划（坑 5：固定 4 位，字典序才等于数字序）
    assignments, reasons = {}, {}
    for i, r in enumerate(rows, 1):
        u = f"{i:04d}"
        r["unified"] = u
        r["folder"] = f"{u}_{r['data']['title']}"
        assignments[u] = r["cat"]
        reasons[u] = r["why"]

    log("")
    log(f"统一编号完成：{len(rows)} 条")
    for c in cats:
        k = sum(1 for v in assignments.values() if v == c)
        log(f"  {c}: {k}")

    ap_path = os.path.abspath(os.path.join(base, args.arrange_plan))
    with open(ap_path, "w", encoding="utf-8") as f:
        json.dump({"categories": cats, "category_notes": notes,
                   "assignments": dict(sorted(assignments.items())),
                   "reasons": dict(sorted(reasons.items()))},
                  f, ensure_ascii=False, indent=2)
    log(f"归档计划已写入：{ap_path}")

    # ---- 落盘
    os.makedirs(stage, exist_ok=True)
    moved = 0
    for r in rows:
        dst = os.path.join(stage, r["folder"])
        d = r["data"]
        if r["kind"] == "lib":
            # 坑 2：先把原文件夹挪过来，再把扁平 txt 塞回去改名（顺序不能反）
            shutil.move(d["raw"], dst)
            shutil.move(d["flat"], os.path.join(dst, "文案_纯文本.txt"))
        else:
            shutil.move(d["path"], dst)
        moved += 1
    log(f"staging 完成：{moved} 个文件夹 → {stage}")
    log("")
    log("下一步：")
    log(f"  python arrange_by_topic.py --src {args.stage} \\")
    log(f"      --out <分类库目录> --plan {args.arrange_plan}")


if __name__ == "__main__":
    main()
