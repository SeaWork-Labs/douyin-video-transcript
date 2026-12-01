#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定向回收空间：清理 Windows 回收站里属于指定项目目录的条目。

为什么需要它：本类宿主环境里 `os.remove()` / `shutil.rmtree()` 删除本地文件时，
数据往往只是被**移进回收站**（`C:\\$Recycle.Bin`），磁盘余量纹丝不动。
「删了文件但空间没涨」就是这个原因。本脚本负责第二步：把回收站里属于本项目的
条目真正删掉，让空间回到可用状态。

⚠️ 关键坑：删**文件夹**时，回收站里对应的 `$Rxxxxxx` 是**目录**而不是文件，
`os.remove()` 会抛 `WinError 5 拒绝访问`，必须用 `shutil.rmtree()`。
如果先删掉了 `$I` 元数据而 `$R` 删失败，那批 `$R` 会变成**孤儿**：
回收站界面里看不见，却照占空间。所以本脚本默认也会把「没有 `$I` 配对的 `$R`」
一起清掉（孤儿）。

用法：
    python reclaim_recycle_space.py --root "D:\\work\\myproj"              # 只统计
    python reclaim_recycle_space.py --root "D:\\work\\myproj" --purge      # 清理本项目条目
    python reclaim_recycle_space.py --root "D:\\work\\myproj" --purge --orphans
    python reclaim_recycle_space.py --root "D:\\work\\myproj" --purge --limit 500

`--limit N` 每进程最多处理 N 条，反复调用直到剩余为 0 —— 避免单次删太多被宿主拦杀。
`--orphans` 额外清理无 `$I` 配对的 `$R` 残留（仅当确认这些孤儿是你自己删出来的才加）。
"""
import argparse
import ctypes
import datetime
import os
import shutil
import struct

RECYCLE_BIN = "C:\\$Recycle.Bin"
_free = ctypes.c_ulonglong(0)


def free_bytes():
    """C 盘可用字节数。"""
    ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        ctypes.c_wchar_p("C:\\"), None, None, ctypes.pointer(_free))
    return _free.value


def parse_i(path):
    """解析 $I 元数据：返回原始路径 / 原始大小 / 删除时间。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if len(data) < 28:
        return None
    size = struct.unpack("<Q", data[8:16])[0]
    ft = struct.unpack("<Q", data[16:24])[0]
    nlen = struct.unpack("<I", data[24:28])[0]
    try:
        orig = data[28:28 + nlen * 2].decode("utf-16-le").rstrip("\x00")
    except Exception:
        return None
    when = None
    if ft:
        try:
            when = datetime.datetime(1601, 1, 1) + datetime.timedelta(microseconds=ft // 10)
        except Exception:
            pass
    return {"orig": orig, "size": size, "when": when}


def scan():
    """遍历回收站，返回 (项目条目列表含 $I 配对, 全部 $R 条目路径集, $I 后缀集)。"""
    paired = []
    r_paths = set()
    i_suffix = set()
    for sid in os.listdir(RECYCLE_BIN):
        d = os.path.join(RECYCLE_BIN, sid)
        if not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n.startswith("$I"):
                i_suffix.add(n[2:])
                info = parse_i(os.path.join(d, n))
                if info:
                    info["i"] = os.path.join(d, n)
                    info["r"] = os.path.join(d, "$R" + n[2:])
                    paired.append(info)
            elif n.startswith("$R"):
                r_paths.add(os.path.join(d, n))
    return paired, r_paths, i_suffix


def remove_entry(path):
    """文件用 os.remove，目录用 shutil.rmtree（否则 WinError 5）。"""
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.exists(path):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
            os.remove(path)
    except OSError:
        pass
    return not os.path.exists(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="项目根目录（原始路径以此为前缀的才算本项目）")
    ap.add_argument("--purge", action="store_true", help="执行删除（默认只统计）")
    ap.add_argument("--orphans", action="store_true",
                    help="额外清理无 $I 配对的 $R 孤儿残留")
    ap.add_argument("--limit", type=int, default=500, help="单次最多处理条数，默认 500")
    args = ap.parse_args()

    root = os.path.abspath(args.root).lower()
    paired, r_paths, i_suffix = scan()

    mine = [p for p in paired if p["orig"].lower().startswith(root)]
    orphans = sorted(p for p in r_paths if os.path.basename(p)[2:] not in i_suffix)

    total_rb = sum(p["size"] for p in paired)
    print(f"回收站共 {len(paired)} 条配对 / {total_rb/1024**3:.2f} GB")
    print(f"  本项目条目   {len(mine)} 个 / {sum(p['size'] for p in mine)/1024**3:.2f} GB")
    print(f"  孤儿残留     {len(orphans)} 个（$R 无 $I 配对）")

    if not args.purge:
        print("\n（只统计模式。加 --purge 才会删除。）")
        return 0

    before = free_bytes()
    targets = mine[:args.limit]
    done = 0
    for p in targets:
        ok = remove_entry(p["i"]) and remove_entry(p["r"])
        done += 1 if ok else 0
    print(f"清理本项目条目 {done}/{len(targets)} 条")

    if args.orphans:
        o_done = 0
        for p in orphans[:args.limit]:
            if remove_entry(p):
                o_done += 1
        print(f"清理孤儿残留 {o_done}/{min(len(orphans), args.limit)} 个")

    after = free_bytes()
    print(f"可用空间：{before/1024**3:.2f} GB -> {after/1024**3:.2f} GB "
          f"（释放 {(after-before)/1024**3:.2f} GB）")
    print("若仍有剩余，重复调用直到归零（宿主可能限制单次删除量）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
