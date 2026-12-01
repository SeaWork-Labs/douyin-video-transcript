#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
环境自检 —— 换电脑 / 首次使用时先跑这个。

用法：
    python check_env.py            # 只检查
    python check_env.py --install  # 检查并自动补装缺失的依赖

退出码：0 = 全部就绪；1 = 有缺失项（详情见输出）
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import subprocess
import sys

REQUIRED = [
    ("httpx", "httpx>=0.27", "解析短链、下载视频"),
    ("playwright", "playwright>=1.40", "驱动真实 Chrome 抓播放直链"),
    ("faster_whisper", "faster-whisper>=1.0", "本地语音转文字"),
    ("imageio_ffmpeg", "imageio-ffmpeg>=0.4", "自带 ffmpeg，无需装系统 ffmpeg"),
]

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]


def line(ok: bool, label: str, detail: str = "") -> None:
    mark = "✅" if ok else "❌"
    print(f"  {mark} {label}" + (f"  —  {detail}" if detail else ""))


def main() -> int:
    do_install = "--install" in sys.argv

    print("=" * 62)
    print("抖音视频文案提取 —— 环境自检")
    print("=" * 62)
    print(f"解释器：{sys.executable}")
    print(f"Python：{sys.version.split()[0]}")
    print()

    problems: list[str] = []

    # ---- Python 版本 ----
    print("[1/4] Python 版本")
    if sys.version_info >= (3, 10):
        line(True, "Python >= 3.10")
    else:
        line(False, "Python >= 3.10", f"当前 {sys.version.split()[0]}，请升级")
        problems.append("Python 版本过低")
    print()

    # ---- 依赖包 ----
    print("[2/4] 依赖包")
    missing = []
    for mod, spec, why in REQUIRED:
        try:
            importlib.import_module(mod)
            line(True, mod, why)
        except ImportError:
            line(False, mod, f"{why} → 需要安装 {spec}")
            missing.append(spec)

    if missing:
        problems.append("缺少依赖：" + "、".join(m.split(">=")[0] for m in missing))
        if do_install:
            print()
            print(f"  → 正在安装：{' '.join(missing)}")
            rc = subprocess.call(
                [sys.executable, "-m", "pip", "install", "-q", *missing]
            )
            print("  → 安装" + ("完成，请重新运行本脚本确认" if rc == 0 else "失败"))
    print()

    # ---- ffmpeg ----
    print("[3/4] ffmpeg")
    if importlib.util.find_spec("imageio_ffmpeg"):
        try:
            import imageio_ffmpeg

            exe = imageio_ffmpeg.get_ffmpeg_exe()
            line(os.path.exists(exe), "内置 ffmpeg 可用", exe)
        except Exception as e:
            line(False, "内置 ffmpeg", str(e)[:80])
            problems.append("内置 ffmpeg 不可用")
    else:
        sysff = shutil.which("ffmpeg")
        line(bool(sysff), "系统 ffmpeg（回退方案）", sysff or "未找到，装 imageio-ffmpeg 即可")
    print()

    # ---- 浏览器 ----
    print("[4/4] 浏览器")
    found = next((p for p in CHROME_CANDIDATES if os.path.exists(p)), None)
    if found:
        line(True, "本机 Chrome 可用（脚本会直接复用）", found)
    else:
        line(False, "未找到 Chrome", "需执行：python -m playwright install chromium")
        problems.append("无可用浏览器")

    # 校验 playwright 内置浏览器是否已下载（有 Chrome 时它只是备用，不算问题）
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            bundled = p.chromium.executable_path
        exists = bool(bundled) and os.path.exists(bundled)
        if exists:
            line(True, "Playwright 内置 Chromium（备用）", "已就绪")
        elif found:
            print("  ℹ️  Playwright 内置 Chromium 未下载 —— 有 Chrome 时不影响使用")
        else:
            line(False, "Playwright 内置 Chromium（备用）", "未下载")
            problems.append("内置 Chromium 未下载")
    except Exception:
        pass
    print()

    # ---- 结论 ----
    print("=" * 62)
    if not problems:
        print("✅ 环境就绪，可以直接使用。")
        print()
        print("运行示例：")
        print(f'  "{sys.executable}" '
              f'"{os.path.join(os.path.dirname(os.path.abspath(__file__)), "douyin_transcript.py")}" '
              f'all "<抖音链接>"')
        print("=" * 62)
        return 0

    print("❌ 存在待处理项：")
    for p in problems:
        print("   - " + p)
    if not do_install:
        print()
        print("自动补装依赖：python check_env.py --install")
    print("=" * 62)
    return 1


if __name__ == "__main__":
    sys.exit(main())
