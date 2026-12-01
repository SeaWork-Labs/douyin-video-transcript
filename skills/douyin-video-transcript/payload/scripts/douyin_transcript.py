#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音视频文案提取 CLI

用法：
    python douyin_transcript.py all   <链接或视频ID> [-o 输出目录] [-m 模型]
    python douyin_transcript.py batch <链接清单.txt> [-o 输出根目录] [--limit N]
    python douyin_transcript.py parse <链接>
    python douyin_transcript.py grab  <链接> [-o 输出目录] [--headed]
    python douyin_transcript.py asr   <本地视频文件> [-o 输出目录] [-m small]
    python douyin_transcript.py frames <本地视频文件> [-o 输出目录]

批量模式（batch）：清单 txt 一行一个链接（支持整段分享口令，空行与 # 开头的行忽略），
自动去重 → 逐条隔离运行（单条失败不影响其余）→ 按标题分文件夹归档 →
生成 `00_总目录.md`（一览表含失败原因）与 `00_全部文案合集.md`。

设计要点（血泪经验）：
  * 抖音网页已是纯 JS 壳，SSR 里的 RENDER_DATA / _ROUTER_DATA 全部取不到。
  * 免签名 API（iesdouyin iteminfo / aweme detail）已失效，detail 直接返回
    403 "Blocked by ArgusSecurityPlugin Uifid Not Found"。
  * 唯一稳定路径：Playwright 驱动真实 Chrome 打开视频页，从 DOM/网络里拿 mp4 直链。
  * 下载必须带 Referer: https://www.douyin.com/，否则 CDN 拒绝。
  * 口播视频画面常有「部分」烧录字幕，抽帧核对可修正 ASR 的同音字与品牌名。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

# ---------------------------------------------------------------- 环境准备

# 国内网络走 HF 镜像，避免模型下载超时
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.douyin.com/"

# 抖音 PC 网页的静态占位视频，务必排除
PLACEHOLDER_HINTS = ("douyin-pc-web/uuu", "/obj/douyin-pc-web/")


def log(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 1):
    log("❌ " + msg)
    sys.exit(code)


def ffmpeg_exe() -> str:
    """优先用 imageio-ffmpeg 自带的 ffmpeg；没有则回退系统 PATH。"""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        import shutil

        exe = shutil.which("ffmpeg")
        if not exe:
            die("找不到 ffmpeg。请安装 imageio-ffmpeg（pip install imageio-ffmpeg）或系统 ffmpeg。")
        return exe


# ---------------------------------------------------------------- 1. 解析链接

VIDEO_ID_RE = re.compile(r"(?:/video/|/share/video/|modal_id=|video_id=|^)(\d{15,25})")


def resolve_video_id(raw: str) -> str:
    """把短链/各种形态的链接统一解析成纯数字 video_id。"""
    raw = raw.strip()
    if raw.isdigit():
        return raw

    # 从文本里抠 URL（抖音分享口令往往粘一大段文字）
    m = re.search(r"https?://[^\s，,、]+", raw)
    url = m.group(0) if m else raw

    # 先看 URL 里有没有现成的 ID
    hit = VIDEO_ID_RE.search(url)
    if hit:
        return hit.group(1)

    # 短链 → 跟随跳转
    try:
        import httpx

        with httpx.Client(
            follow_redirects=True, timeout=30, headers={"User-Agent": UA}
        ) as c:
            r = c.get(url)
            final = str(r.url)
            log(f"  短链跳转 → {final}")
            hit = VIDEO_ID_RE.search(final)
            if hit:
                return hit.group(1)
            # 兜底：从跳转历史里找
            for h in r.history:
                loc = h.headers.get("location", "")
                hit = VIDEO_ID_RE.search(loc)
                if hit:
                    return hit.group(1)
    except Exception as e:
        die(f"解析链接失败：{e!r}")

    die(f"无法从链接中解析出视频 ID：{raw}")


# ---------------------------------------------------------------- 2. 抓取视频

def _rank_urls(urls: list[str]) -> list[str]:
    """按可用性排序：真实播放地址优先，静态占位剔除。"""
    out = []
    for u in urls:
        if not u or any(h in u for h in PLACEHOLDER_HINTS):
            continue
        if u not in out:
            out.append(u)

    def score(u: str) -> int:
        if "douyinvod.com" in u:
            return 0
        if "/aweme/v1/play/" in u:
            return 1
        if "mime_type=video_mp4" in u:
            return 2
        return 3

    return sorted(out, key=score)


def grab(video_id: str, out_dir: str, headed: bool = False) -> dict:
    """用真实 Chrome 打开视频页，拿到 mp4 直链与元数据。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        die("缺少 playwright。请运行：pip install playwright")

    os.makedirs(out_dir, exist_ok=True)
    url = f"https://www.douyin.com/video/{video_id}"
    log(f"[抓取] {url}")

    net_urls: list[str] = []

    launch_kwargs = dict(
        headless=not headed,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--mute-audio",
        ],
    )

    with sync_playwright() as p:
        browser = None
        # 优先复用本机 Chrome（不用额外下 500MB 的 Chromium）
        for kw in ({"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(**kw, **launch_kwargs)
                break
            except Exception as e:
                log(f"  ⚠️ 启动浏览器方式 {kw or 'bundled'} 失败：{str(e)[:120]}")
        if browser is None:
            die("无法启动 Chrome。请确认已安装 Chrome，或运行 agent-browser install 安装内置浏览器。")

        ctx = browser.new_context(
            viewport={"width": 1440, "height": 900}, locale="zh-CN", user_agent=UA
        )
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
        )
        page = ctx.new_page()

        def on_response(resp):
            u = resp.url
            if re.search(r"\.mp4|douyinvod|/video/tos/|play_addr|mime_type=video_mp4", u):
                net_urls.append(u)

        page.on("response", on_response)

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"  ⚠️ 页面加载异常（继续尝试）：{str(e)[:150]}")

        # video 元素与元数据都由 JS 异步渲染，两者都出现才算页面真正就绪。
        # 单轮轮询同时收这两样，避免"拿到地址但元数据还没渲染"的时序问题。
        dom_js = """() => {
            const out = [];
            document.querySelectorAll('video, source').forEach(e => {
                if (e.src) out.push(e.src);
                if (e.currentSrc) out.push(e.currentSrc);
            });
            return out;
        }"""
        meta_js = """() => {
            const pick = (sels) => {
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.textContent.trim()) return el.textContent.trim();
                }
                return '';
            };
            const og = document.querySelector('meta[property="og:description"]')
                    || document.querySelector('meta[name="description"]');
            return {
                title: document.title || '',
                // 只在专门的数据属性里取，h1/.video-title 往往混着作者名，会污染字段
                desc: pick(['[data-e2e="video-desc"]']),
                author: pick(['[data-e2e="video-author-name"]']),
                ogdesc: og ? og.content : '',
            };
        }"""

        dom_urls: list[str] = []
        meta: dict = {}

        def ready() -> bool:
            """地址到手 且 元数据到手。元数据缺失不阻断流程，只在超时后放行。"""
            title_ok = bool(meta.get("title") or meta.get("ogdesc") or meta.get("desc"))
            return bool(dom_urls) and title_ok

        def poll(seconds: int) -> None:
            nonlocal dom_urls, meta
            for _ in range(seconds):
                try:
                    if not dom_urls:
                        dom_urls = page.evaluate(dom_js) or []
                except Exception:
                    pass
                try:
                    meta = page.evaluate(meta_js) or {}
                except Exception as e:
                    meta = {"error": repr(e)[:200]}
                if ready():
                    return
                time.sleep(1)

        poll(40)

        # 兜底：页面没渲染出来时重载一次（实测偶发只出地址不出元数据）
        if not ready():
            log("  ⚠️ 页面未完全就绪，重载重试 ...")
            try:
                page.reload(wait_until="domcontentloaded", timeout=60000)
                time.sleep(3)
                poll(30)
            except Exception as e:
                log(f"  ⚠️ 重载失败：{str(e)[:120]}")

        if not dom_urls:
            log("  ⚠️ DOM 里没有 video 元素，仅靠网络响应里的地址兜底")
        if not (meta.get("title") or meta.get("ogdesc") or meta.get("desc")):
            log("  ⚠️ 未拿到元数据，继续执行（不影响文案提取）")

        try:
            page.screenshot(path=os.path.join(out_dir, "page.png"))
        except Exception:
            pass

        # 先断开页面上的媒体加载，能降低关闭上下文时卡死的概率
        # （页面还在缓冲 mp4 时 close 会一直等，实测可挂住几十分钟）；
        # batch 的 --item-timeout 是最终兜底，这里只是尽量让它别发生。
        try:
            page.goto("about:blank", wait_until="commit", timeout=8000)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
        try:
            browser.close()
        except Exception:
            pass

    candidates = _rank_urls(dom_urls + net_urls)
    if not candidates:
        die(
            "没能拿到视频地址。可能原因：视频需登录 / 已删除 / 反爬拦截。\n"
            "   建议加 --headed 参数，在弹出的 Chrome 里手动登录抖音后重试。"
        )

    # ---- 字段清洗 ----
    # og:description 形态："{标题} - {作者}于{YYYYMMDD}发布在抖音，已经收获了…"
    # 它比 DOM 选择器可靠得多，作者与发布日期以它为准。
    ogdesc = meta.get("ogdesc", "") or ""
    m = re.search(r"-\s*(.+?)于(\d{8})发布在抖音", ogdesc)
    if m:
        meta["author"] = m.group(1).strip()
        d = m.group(2)
        meta["publish_date"] = f"{d[:4]}-{d[4:6]}-{d[6:]}"
    elif not meta.get("author"):
        meta["author"] = ""

    # 标题去掉抖音追加的 " - 抖音"
    meta["title"] = re.sub(r"\s*-\s*抖音\s*$", "", (meta.get("title") or "").strip())

    # 正文兜底：DOM 没给就用标题
    if not meta.get("desc"):
        meta["desc"] = meta.get("title", "")

    # 作者字段做一次长度保护，避免混进整条标题
    if len(meta.get("author", "")) > 40:
        meta["author"] = ""
    # 标题里抖音会追加 " - 抖音"，去掉更干净
    title = meta.get("title", "") or ""
    meta["title"] = re.sub(r"\s*-\s*抖音\s*$", "", title)

    desc = meta.get("desc") or meta.get("title") or ""
    meta["hashtags"] = re.findall(r"#([^\s#]+)", desc)

    info = {"video_id": video_id, "page_url": url, "urls": candidates, "meta": meta}
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)

    log(f"  标题：{meta.get('title', '')[:60]}")
    log(f"  作者：{meta.get('author', '')}   发布：{meta.get('publish_date', '?')}")
    log(f"  候选地址 {len(candidates)} 条")
    return info


# ---------------------------------------------------------------- 3. 下载

def download(info: dict, out_dir: str) -> str:
    import httpx

    video_id = info["video_id"]
    dest = os.path.join(out_dir, f"{video_id}.mp4")
    if os.path.exists(dest) and os.path.getsize(dest) > 100_000:
        log(f"[下载] 已存在，跳过：{dest}")
        return dest

    headers = {
        "User-Agent": UA,
        "Referer": REFERER,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }

    last_err = ""
    for i, u in enumerate(info["urls"], 1):
        try:
            log(f"[下载] 尝试第 {i} 条地址 ...")
            with httpx.Client(
                follow_redirects=True, timeout=120, headers=headers
            ) as c:
                with c.stream("GET", u) as r:
                    if r.status_code not in (200, 206):
                        last_err = f"HTTP {r.status_code}"
                        log(f"  ⚠️ {last_err}，换下一条")
                        continue
                    ctype = r.headers.get("content-type", "")
                    tmp = dest + ".part"
                    got = 0
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_bytes(256 * 1024):
                            f.write(chunk)
                            got += len(chunk)
                    if got < 100_000:
                        last_err = f"文件过小({got}B)"
                        log(f"  ⚠️ {last_err}，换下一条")
                        os.remove(tmp)
                        continue
                    os.replace(tmp, dest)
                    log(f"  ✅ {dest}  {got/1048576:.2f} MB  ({ctype})")
                    return dest
        except Exception as e:
            last_err = repr(e)[:150]
            log(f"  ⚠️ 失败：{last_err}")

    die(f"所有地址下载失败，最后错误：{last_err}")


# ---------------------------------------------------------------- 4. 语音识别

DEFAULT_PROMPT = (
    "这是一段中文口播视频的语音，可能涉及直播带货、短视频运营、电商、投流等话题。"
    "请准确转写，注意专有名词与品牌名。"
)


def extract_audio(video: str, out_dir: str) -> str:
    wav = os.path.join(out_dir, "audio16k.wav")
    p = subprocess.run(
        [ffmpeg_exe(), "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
         "-acodec", "pcm_s16le", wav],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if p.returncode != 0:
        die("提取音频失败：\n" + (p.stderr or "")[-1500:])
    return wav


def probe(video: str) -> dict:
    """用 ffmpeg -i 读时长与轨道信息（不依赖 ffprobe）。"""
    p = subprocess.run(
        [ffmpeg_exe(), "-i", video], capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    t = p.stderr or ""
    out = {"duration": None, "has_audio": "Audio:" in t, "has_video": "Video:" in t}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", t)
    if m:
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        out["duration"] = round(h * 3600 + mi * 60 + s, 2)
    return out


def transcribe(video: str, out_dir: str, model_size: str = "small",
               prompt: str = DEFAULT_PROMPT) -> dict:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        die("缺少 faster-whisper。请运行：pip install faster-whisper")

    info = probe(video)
    if not info["has_audio"]:
        die("这个视频没有音轨，无法做语音转文字（画面文字需要人工看截图）。")
    log(f"[识别] 时长 {info['duration']}s，加载模型 {model_size} ...")

    wav = extract_audio(video, out_dir)
    model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=4)
    segments, sinfo = model.transcribe(
        wav,
        language="zh",
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
        initial_prompt=prompt,
    )

    rows = []
    for s in segments:
        txt = s.text.strip()
        if not txt:
            continue
        rows.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": txt})
        log(f"  [{s.start:6.2f}-{s.end:6.2f}] {txt}")

    data = {
        "model": model_size,
        "duration": info["duration"],
        "language": sinfo.language,
        "segments": rows,
    }
    with open(os.path.join(out_dir, "segments.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    with open(os.path.join(out_dir, "transcript_timestamped.txt"), "w",
              encoding="utf-8") as f:
        for r in rows:
            f.write(f"[{r['start']:6.2f} - {r['end']:6.2f}]  {r['text']}\n")

    # 纯文本：一行一段。不要拼成一整段——ASR 输出没有标点，连成一片根本没法读。
    with open(os.path.join(out_dir, "transcript_plain.txt"), "w",
              encoding="utf-8") as f:
        f.write("\n".join(r["text"] for r in rows) + "\n")
    log(f"[识别] 完成，{len(rows)} 段")
    return data


# ---------------------------------------------------------------- 5. 抽帧核对

def extract_frames(video: str, out_dir: str, interval: float = 2.5) -> list[str]:
    """按间隔抽帧，并额外导出一份放大后的字幕带，方便核对烧录字幕。"""
    fdir = os.path.join(out_dir, "frames")
    sdir = os.path.join(out_dir, "frames_subtitle")
    os.makedirs(fdir, exist_ok=True)
    os.makedirs(sdir, exist_ok=True)
    ff = ffmpeg_exe()

    subprocess.run(
        [ff, "-y", "-i", video, "-vf", f"fps=1/{interval}",
         os.path.join(fdir, "f_%03d.png")],
        capture_output=True,
    )
    frames = sorted(os.listdir(fdir))

    # 字幕带位置因视频而异：默认取画面中下部，放大 3 倍
    for name in frames:
        src = os.path.join(fdir, name)
        dst = os.path.join(sdir, "sub_" + name)
        subprocess.run(
            [ff, "-y", "-i", src,
             "-vf", "crop=iw:ih*0.12:0:ih*0.42,scale=iw*3:ih*3:flags=lanczos", dst],
            capture_output=True,
        )
    log(f"[抽帧] {len(frames)} 帧 → {fdir}（放大字幕带在 {sdir}）")
    return frames


# ---------------------------------------------------------------- 6. 汇总报告

def write_report(out_dir: str, info: dict, asr: dict | None) -> str:
    meta = info.get("meta", {})
    path = os.path.join(out_dir, "report.md")
    lines = [
        f"# 抖音视频文案提取｜{meta.get('title', info['video_id'])}",
        "",
        "## 视频信息",
        "",
        "| 项目 | 内容 |",
        "|---|---|",
        f"| 标题 | {meta.get('title', '')} |",
        f"| 作者 | {meta.get('author', '')} |",
        f"| 发布时间 | {meta.get('publish_date', '未知')} |",
        f"| 话题标签 | {' / '.join('#' + t for t in meta.get('hashtags', []))} |",
        f"| 视频 ID | {info['video_id']} |",
        f"| 页面 | {info['page_url']} |",
        f"| 时长 | {asr.get('duration') if asr else '未知'} 秒 |",
        "",
    ]
    if asr:
        lines += ["## 口播文案（带时间戳）", "", "```"]
        for r in asr["segments"]:
            lines.append(f"[{r['start']:6.2f} - {r['end']:6.2f}]  {r['text']}")
        lines += ["```", "", "## 纯文本（一行一段）", "",
                  "\n".join(r["text"] for r in asr["segments"]), ""]
    lines += [
        "---",
        f"*识别模型：faster-whisper {asr.get('model') if asr else '-'}｜"
        "以上为机器识别初稿，交付前请对照 frames_subtitle/ 逐帧核对品牌名、"
        "行业术语与数字，并在最终文稿中附上「识别修正记录」。*",
    ]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


# ---------------------------------------------------------------- 7. 批量处理

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s: str, limit: int = 40) -> str:
    """标题 → 合法文件夹名，并限制长度（防 Windows 路径过长）。"""
    s = _BAD_CHARS.sub(" ", s or "")
    s = re.sub(r"\s+", " ", s).strip(" .")
    return (s[:limit].strip() or "未命名")


def _cell(s: str) -> str:
    """表格单元格转义：竖线会破坏 Markdown 表格。"""
    return (s or "").replace("|", "｜").replace("\n", " ").strip()


def _enc(name: str) -> str:
    """文件夹名放进 Markdown 链接前要转义空格，否则链接会断。"""
    return (name or "").strip().replace(" ", "%20")


def _folder_title(title: str, video_id: str) -> str:
    """文件夹名用「标题去掉话题标签」——标签会让名字又长又难认，
    但标题本身在报告里原样保留。"""
    stripped = re.sub(r"#[^\s#]+", " ", title or "")
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return safe_name(stripped or title or video_id)


def _try_resolve(raw: str) -> str | None:
    """安静地解析 video_id：失败返回 None，不打印、不退出（批量专用）。"""
    import contextlib
    import io

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            return resolve_video_id(raw)
    except (SystemExit, Exception):
        return None


def read_link_lines(txt_path: str) -> list:
    """读链接清单：忽略空行与 # 注释，保留原始行号。"""
    with open(txt_path, encoding="utf-8-sig", errors="replace") as f:
        raw = f.read()
    out = []
    for i, line in enumerate(raw.splitlines(), 1):
        s = line.strip().strip("\u3000")
        if not s or s.startswith("#"):
            continue
        out.append((i, s))
    return out


def _kill_tree(pid: int) -> None:
    """强杀整棵进程树。

    单条处理时子进程会再拉起 Playwright 驱动与 Chrome，只杀父进程会留下孤儿
    Chrome 常驻吃内存/CPU，跑上百条会越积越多。
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True)
        else:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGKILL)
    except Exception:
        pass


def _run_logged(cmd: list, log_path: str, timeout: int = 900) -> tuple:
    """跑子进程：全量输出落盘，控制台只回显关键行，便于长批量盯进度。

    **必须带硬超时。** 实测教训：单条视频卡在 Playwright 抓取阶段 83 分钟无任何进展
    （`_work/NNN/` 只剩一张 page.png、日志不再增长），而旧实现用的 `subprocess.run`
    没有 timeout，父进程只能无限期干等，整批 100 条就此停摆。
    现在超时即杀掉整棵进程树、该条记为失败并继续下一条：单条卡死不能拖垮整批。
    """
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True,
                             encoding="utf-8", errors="replace")
    except Exception as e:
        return 1, f"❌ 无法启动子进程：{e}"

    timed_out = False
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(p.pid)
        try:
            out, _ = p.communicate(timeout=30)
        except Exception:
            out = ""
    out = out or ""

    note = f"\n❌ 单条处理超时（>{timeout}s），已强制终止（含浏览器进程）\n"
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("$ " + " ".join(cmd) + "\n\n" + out)
        if timed_out:
            f.write("\n" + note)

    keys = ("标题：", "作者：", "[下载] ", "[识别] 完成", "✅", "❌")
    for line in out.splitlines():
        if any(k in line for k in keys):
            log("   " + line.strip()[:160])

    if timed_out:
        out += note
        log(f"   ❌ 单条处理超时（>{timeout}s），已强制终止")
        return -9, out
    return p.returncode, out


def _last_error(out: str) -> str:
    for line in reversed(out.splitlines()):
        if "❌" in line:
            return line.replace("❌", "").strip()[:200]
    tail = [l for l in out.splitlines() if l.strip()][-1:]
    return tail[0].strip()[:200] if tail else "未知错误"


def _tidy_folder(d: str) -> None:
    """把英文产物名改成中文，便于直接翻文件夹阅读。"""
    ren = {
        "report.md": "文案.md",
        "transcript_plain.txt": "文案_纯文本.txt",
        "transcript_timestamped.txt": "文案_带时间戳.txt",
        "frames_subtitle": "字幕核对图",
        "frames": "抽帧",
    }
    for src, dst in ren.items():
        p = os.path.join(d, src)
        if os.path.exists(p):
            try:
                os.rename(p, os.path.join(d, dst))
            except OSError:
                pass


def _duration_of(d: str):
    try:
        with open(os.path.join(d, "segments.json"), encoding="utf-8") as f:
            return json.load(f).get("duration")
    except Exception:
        return None


def write_batch_index(out_root: str, txt_path: str, tasks: list,
                      model: str, elapsed: float) -> str:
    ok = [t for t in tasks if t["status"] == "ok"]
    bad = [t for t in tasks if t["status"] == "fail"]
    other = [t for t in tasks if t["status"] in ("dup", "skip")]
    path = os.path.join(out_root, "00_总目录.md")
    L = [
        "# 抖音文案批量提取 · 总目录",
        "",
        f"- 链接清单：`{os.path.basename(txt_path)}`（{len(tasks)} 行有效内容）",
        f"- 处理时间：{time.strftime('%Y-%m-%d %H:%M')}　"
        f"总用时 {elapsed / 60:.1f} 分钟",
        f"- 识别模型：faster-whisper `{model}`",
        f"- 结果：✅ 成功 {len(ok)} ｜ ❌ 失败 {len(bad)} ｜ ⤵️ 跳过 {len(other)}",
        "",
        "## 已提取（按标题分文件夹）",
        "",
        "| # | 标题 | 作者 | 时长 | 文案 |",
        "|---|---|---|---|---|",
    ]
    for t in ok:
        L.append(
            f"| {t['tag']} | {_cell(t.get('title', ''))} | "
            f"{_cell(t.get('author', ''))} | {t.get('duration') or '-'}s | "
            f"[{t['folder']}](./{_enc(t['folder'])}/文案.md) |"
        )
    if bad:
        L += ["", "## ❌ 失败的条目（原文已保留在 _失败/ 与 logs/）", "",
              "| # | 清单行 | 链接 | 失败原因 | 日志 |", "|---|---|---|---|---|"]
        for t in bad:
            L.append(f"| {t['tag']} | 第 {t['line']} 行 | "
                     f"{_cell(t['raw'])[:60]} | {_cell(t.get('reason', ''))} | "
                     f"[日志](./{t.get('log', '')}) |")
    if other:
        L += ["", "## ⤵️ 跳过 / 重复的条目", "", "| 清单行 | 内容 | 原因 |",
              "|---|---|---|"]
        for t in other:
            L.append(f"| 第 {t['line']} 行 | {_cell(t['raw'])[:60]} | "
                     f"{_cell(t.get('reason', ''))} |")
    L += ["", "---", "",
          "*文案为机器识别初稿。正式引用前请对照各文件夹内 `字幕核对图/` "
          "检查品牌名、行业术语与数字 —— 这是本流程比裸 ASR 更准的关键。*"]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    return path


def write_batch_digest(out_root: str, tasks: list) -> str:
    """把所有成功条目的纯文本拼成一份合集，方便一次通读。"""
    path = os.path.join(out_root, "00_全部文案合集.md")
    L = ["# 全部文案合集", ""]
    for t in [x for x in tasks if x["status"] == "ok"]:
        d = os.path.join(out_root, t["folder"])
        txt = ""
        for cand in ("文案_纯文本.txt", "transcript_plain.txt"):
            fp = os.path.join(d, cand)
            if os.path.exists(fp):
                txt = open(fp, encoding="utf-8").read().strip()
                break
        L += [f"## {t['tag']}　{t.get('title', '')}", "",
              f"*作者：{t.get('author') or '未知'}　时长 {t.get('duration') or '-'}s"
              f"　[{t['folder']}](./{_enc(t['folder'])}/)*", "",
              txt or "（无文案）", ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    return path


def batch(txt_path, out_root, model, prompt, interval, no_frames, keep_media,
          limit=None, headed=False, item_timeout=900, start_index=1) -> None:
    """读一份链接清单，逐条提取文案，按标题分文件夹归档。

    `start_index` 决定第一条的编号（默认 1）。**续跑时必用**：比如上一批跑到第 24 条
    因故中断，把剩下的条目做成新清单、配上 `--start-index 25`，编号就能接着往下排，
    既不会覆盖已有成果，也不会出现 `001_标题(2)` 这种重名后缀。
    """
    import shutil

    if not os.path.exists(txt_path):
        die(f"找不到链接清单文件：{txt_path}")
    items = read_link_lines(txt_path)
    if not items:
        die("清单里没有有效内容（空行和以 # 开头的行会被忽略）")
    log(f"[批量] 清单 {txt_path}：{len(items)} 行有效内容")

    # ---- 解析 + 去重（同一个视频被贴两次是常见情况）----
    log("[批量] 解析链接并去重 ...")
    seen, tasks = {}, []
    for line_no, raw in items:
        vid = _try_resolve(raw)
        rec = {"line": line_no, "raw": raw, "video_id": vid,
               "status": "pending", "reason": "", "seconds": None}
        if not vid:
            rec["status"], rec["reason"] = "skip", "这一行里没有可识别的抖音链接或视频 ID"
        elif vid in seen:
            rec["status"] = "dup"
            rec["reason"] = f"与第 {seen[vid]} 行指向同一个视频，已跳过"
        else:
            seen[vid] = line_no
        tasks.append(rec)

    todo = [t for t in tasks if t["status"] == "pending"]
    if limit:
        todo = todo[:limit]
    log(f"[批量] 待处理 {len(todo)} 条 ｜ 重复 {sum(1 for t in tasks if t['status'] == 'dup')}"
        f" ｜ 无法识别 {sum(1 for t in tasks if t['status'] == 'skip')}")
    if not todo:
        die("没有需要处理的条目")

    work = os.path.join(out_root, "_work")
    logs = os.path.join(out_root, "logs")
    os.makedirs(work, exist_ok=True)
    os.makedirs(logs, exist_ok=True)
    width = max(2, len(str(start_index + len(todo) - 1)))
    t_start = time.time()

    for idx, t in enumerate(todo, 1):
        tag = f"{start_index + idx - 1:0{width}d}"
        t["tag"] = tag
        tmp = os.path.join(work, tag)
        log("")
        log("-" * 64)
        log(f"[{idx}/{len(todo)}] id={t['video_id']}（清单第 {t['line']} 行）")
        cmd = [sys.executable, os.path.abspath(__file__), "all", t["video_id"],
               "-o", tmp, "-m", model, "--prompt", prompt,
               "--interval", str(interval)]
        if no_frames:
            cmd.append("--no-frames")
        if headed:
            cmd.append("--headed")

        log_path = os.path.join(logs, f"{tag}_{t['video_id']}.log")
        t0 = time.time()
        rc, out = _run_logged(cmd, log_path, timeout=item_timeout)
        t["seconds"] = round(time.time() - t0, 1)
        t["log"] = f"logs/{tag}_{t['video_id']}.log"

        meta = {}
        try:
            with open(os.path.join(tmp, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f).get("meta", {}) or {}
        except Exception:
            pass

        if rc == 0:
            if not keep_media:
                for name in os.listdir(tmp):
                    if name.endswith(".mp4") or name == "audio16k.wav":
                        try:
                            os.remove(os.path.join(tmp, name))
                        except BaseException:
                            # 删媒体文件只是省磁盘，不是关键路径。
                            #
                            # ⚠️ 这里必须捕获 BaseException，不能只写 Exception。
                            # 实测教训：宿主的「安全删除」机制在**同一轮内累计删除达 50 个
                            # 文件**时会拒绝删除，并且不是抛普通异常 —— 它直接终止解释器
                            # （SystemExit 一类，属 BaseException 而非 Exception）。
                            # 第一版只写了 except Exception，结果第 24 条跑到清理这一步时
                            # 整个进程静默退出：该条已算完成却没归档，索引也没写出，100 条
                            # 的批次停在 24 条。
                            # 清理动作绝不允许把整批任务带崩，因此一律吞掉。
                            pass
            t["duration"] = _duration_of(tmp)
            _tidy_folder(tmp)
            folder = f"{tag}_{_folder_title(meta.get('title'), t['video_id'])}"
            final, n = os.path.join(out_root, folder), 2
            while os.path.exists(final):
                final = os.path.join(out_root, f"{folder}({n})")
                n += 1
            shutil.move(tmp, final)
            t.update(status="ok", folder=os.path.basename(final),
                     title=meta.get("title", ""), author=meta.get("author", ""))
            log(f"   ✅ 完成（{t['seconds']}s）→ {t['folder']}")
        else:
            t.update(status="fail", reason=_last_error(out),
                     title=meta.get("title", ""), author=meta.get("author", ""))
            bad = os.path.join(out_root, "_失败")
            os.makedirs(bad, exist_ok=True)
            try:
                shutil.move(tmp, os.path.join(bad, f"{tag}_{t['video_id']}"))
            except BaseException:
                pass
            log(f"   ❌ 失败（{t['seconds']}s）：{t['reason']}")

        # 每条都刷新一次索引（两个小文件，成本可忽略）。
        # 这样即使后面某条把进程带崩，磁盘上也一定留着截止到当前的完整总目录 ——
        # 「跑完了但索引没写出」是踩过两次的坑，不能再靠收尾那一次。
        try:
            write_batch_index(out_root, txt_path, tasks, model, time.time() - t_start)
            write_batch_digest(out_root, tasks)
        except BaseException:
            pass

    # 收尾：_work 只是中转目录，空了就删掉，免得看着乱。
    # 注意：删不掉也不能影响后面的索引输出，所以同样吞掉所有异常
    # （含 BaseException —— 宿主的安全删除机制会直接终止解释器）。
    try:
        os.rmdir(work)
    except BaseException:
        pass

    # 汇总再无条件写一遍，作为最终版本。
    elapsed = time.time() - t_start
    try:
        index = write_batch_index(out_root, txt_path, tasks, model, elapsed)
        digest = write_batch_digest(out_root, tasks)
    except BaseException as e:
        index = f"（写出失败：{str(e)[:80]}）"
        digest = index

    ok = sum(1 for t in tasks if t["status"] == "ok")
    log("")
    log("=" * 64)
    log(f"✅ 批量完成：成功 {ok} ｜ 失败 "
        f"{sum(1 for t in tasks if t['status'] == 'fail')} ｜ 用时 {elapsed / 60:.1f} 分钟")
    log(f"   总目录：{index}")
    log(f"   合集：{digest}")
    log("=" * 64)


# ---------------------------------------------------------------- CLI

# ---------------------------------------------------------------- 5. 采集博主全部作品

# 登录态含 cookie，属于隐私数据，绝不能进技能包，所以放在缓存目录而不是技能目录
STATE_DIR = os.path.join(os.path.expanduser("~"), ".workbuddy", ".cache",
                         "douyin-video-transcript")
STATE_FILE = os.path.join(STATE_DIR, "login_state.json")

# 页面里这些 /user/ 路径不是真实博主
RESERVED_SEC = {"self", "login", "redirect", "profile", "undefined", "null"}


def _launch_args(headed: bool) -> dict:
    return dict(
        headless=not headed,
        args=["--disable-blink-features=AutomationControlled", "--no-sandbox",
              "--disable-dev-shm-usage", "--mute-audio"],
    )


def _start_browser(p, headed: bool):
    launch_kwargs = _launch_args(headed)
    for kw in ({"channel": "chrome"}, {}):
        try:
            return p.chromium.launch(**kw, **launch_kwargs)
        except Exception as e:
            log(f"  ⚠️ 浏览器启动方式 {kw or 'bundled'} 失败：{str(e)[:100]}")
    die("无法启动 Chrome。请确认已安装 Chrome。")


def _new_ctx(browser, storage: str | None = None):
    kw = dict(viewport={"width": 1440, "height": 900}, locale="zh-CN", user_agent=UA)
    if storage and os.path.exists(storage):
        kw["storage_state"] = storage
    ctx = browser.new_context(**kw)
    ctx.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
    return ctx


def is_logged_in(ctx) -> bool:
    """cookie 里出现 sessionid 即视为已登录。"""
    try:
        for c in ctx.cookies():
            if c.get("name") in ("sessionid", "sessionid_ss") and c.get("value"):
                return True
    except Exception:
        pass
    return False


def save_state(ctx) -> str:
    os.makedirs(STATE_DIR, exist_ok=True)
    ctx.storage_state(path=STATE_FILE)
    return STATE_FILE


def cmd_login() -> str:
    """打开浏览器让用户扫码登录，把登录态存下来供后续采集复用。"""
    from playwright.sync_api import sync_playwright

    log("=" * 60)
    log("抖音登录 —— 采集博主主页全部作品需要登录态")
    log("")
    log("即将打开 Chrome，请用抖音 App 扫码登录。")
    log("登录成功后会自动检测并保存，最多等待 5 分钟。")
    log(f"登录态保存于：{STATE_FILE}")
    log("（该文件含登录 cookie，仅存本机，请勿外发）")
    log("=" * 60)

    ok = False
    with sync_playwright() as p:
        browser = _start_browser(p, headed=True)
        ctx = _new_ctx(browser, None)
        page = ctx.new_page()
        try:
            page.goto("https://www.douyin.com/", wait_until="domcontentloaded",
                      timeout=60000)
        except Exception:
            pass
        try:
            # 抖音首页登录入口
            for sel in ['[data-e2e="login-button"]', 'button:has-text("登录")',
                        'text=登录']:
                try:
                    el = page.query_selector(sel)
                    if el:
                        el.click(timeout=2500)
                        log("  已点击登录按钮，请扫码 …")
                        break
                except Exception:
                    continue
        except Exception:
            pass

        for i in range(300):
            if is_logged_in(ctx):
                ok = True
                break
            if i % 20 == 19:
                log(f"  等待中 … 已等 {i+1} 秒（最长 5 分钟）")
            time.sleep(1)

        if ok:
            time.sleep(3)          # 等 cookie 写全
            path = save_state(ctx)
            log(f"✅ 登录成功，登录态已保存：{path}")
        else:
            log("⚠️ 5 分钟内未检测到登录成功，未保存登录态。")
        ctx.close()
        browser.close()
    return STATE_FILE if ok else ""


def _sec_uid_from_href(h: str) -> str | None:
    if not h:
        return None
    m = re.search(r"/user/([\w\-]+)", h)
    if not m:
        return None
    uid = m.group(1)
    if uid in RESERVED_SEC or len(uid) < 20:
        return None
    return uid


def resolve_sec_uid(page, raw: str, warmup: str | None = None) -> str:
    """把 主页链接 / sec_uid / 昵称 解析成 sec_uid。"""
    from urllib.parse import quote

    raw = (raw or "").strip()

    # 1) 主页链接
    m = re.search(r"/user/([\w\-]+)", raw)
    if m and m.group(1) not in RESERVED_SEC:
        return m.group(1)

    # 2) 裸 sec_uid
    if re.fullmatch(r"MS4w[\w\-]{20,}", raw):
        return raw

    # 3) 视频链接 / 视频 ID → 从视频页反查作者
    m = re.search(r"(?:/video/|^)(\d{15,25})$", raw)
    vid = m.group(1) if m else (warmup or None)
    if vid:
        log(f"  从视频页反查作者：{vid}")
        try:
            page.goto(f"https://www.douyin.com/video/{vid}",
                      wait_until="domcontentloaded", timeout=60000)
            time.sleep(5)
            for _ in range(15):
                hrefs = page.eval_on_selector_all(
                    "a[href*='/user/']",
                    "els => els.map(e => e.getAttribute('href'))") or []
                cands = [x for x in (_sec_uid_from_href(h) for h in hrefs) if x]
                if cands:
                    return cands[0]
                time.sleep(1)
        except Exception as e:
            log(f"  ⚠️ 反查失败：{str(e)[:100]}")

    # 4) 当昵称处理 → 搜索页
    #
    # ⚠️ 实测教训（2026-09-20 两次探测的结论，别再走回头路）：
    #   ① 抖音搜索页在自动化环境下 **不会把结果渲染进 DOM**：整页 body 只有 545 字的
    #      页头页脚，页面上剩下的 /user/ 链接全是「我的」(/user/self)。
    #      早先「取 DOM 里第一个 /user/ 链接」的写法，实际是从 HTML 源码正则捞到一个
    #      毫不相干的 sec_uid —— 实测搜「唐sir」被静默解析成陌生账号「用户 8742685239」
    #      （32 条作品），而真正的唐Sir 有 1472 条。抓错博主整批文案全废，且极难发现。
    #   ② 真正的数据在接口 `aweme/v1/web/discover/search/` 的 `user_list` 里，
    #      所以正确姿势是**拦截接口响应**，不是读 DOM。
    #   ③ 该接口可能被风控拦下，返回 `search_nil_info.search_nil_type == "verify_check"`
    #      （要求人机验证），此时 user_list 为空 —— 这属平台限制，本技能不绕过，
    #      要如实告诉用户并给出可行替代（主页链接 / sec_uid）。
    log(f"  按昵称搜索：{raw}")
    try:
        search_url = f"https://www.douyin.com/search/{quote(raw)}?type=user"
        payload = None
        try:
            with page.expect_response(
                    lambda r: "/web/discover/search/" in r.url,
                    timeout=45000) as ri:
                page.goto(search_url, wait_until="domcontentloaded", timeout=60000)
            payload = ri.value.json()
        except Exception as e:
            log(f"  ⚠️ 没取到搜索接口的返回：{type(e).__name__}")

        users = []
        if isinstance(payload, dict):
            for it in (payload.get("user_list") or []):
                uinfo = it.get("user_info") if isinstance(it, dict) else None
                if not isinstance(uinfo, dict):
                    uinfo = it if isinstance(it, dict) else {}
                uid = (uinfo.get("sec_uid") or "").strip()
                nick = (uinfo.get("nickname") or "").strip()
                if uid and uid not in [u for u, _ in users]:
                    users.append((uid, nick))

        if users:
            key = re.sub(r"\s+", "", raw).lower()
            best, best_score = None, -1
            for uid, nick in users:
                nk = re.sub(r"\s+", "", nick).lower()
                if not nk:
                    score = 0            # 取不到昵称，不能当作匹配
                elif nk == key:
                    score = 3            # 完全一致
                elif key and key in nk:
                    score = 2            # 关键词是昵称的一部分
                elif nk in key:
                    score = 1            # 昵称是关键词的一部分
                else:
                    score = 0            # 完全不沾边
                if score > best_score:
                    best, best_score = (uid, nick), score
            log(f"  搜索到 {len(users)} 个候选博主：")
            for uid, nick in users[:6]:
                mark = "   ← 选中" if best and uid == best[0] else ""
                log(f"    · {nick or '(无昵称)'}   {uid}{mark}")
            if best_score <= 0:
                die(f"搜索「{raw}」的候选里没有一个昵称能和关键词对上，"
                    "为避免抓错博主不做自动选择。\n"
                    "   请改用主页链接（含 /user/MS4w...）或直接提供 sec_uid。")
            if best_score < 3:
                log(f"  ⚠️ 昵称非精确匹配，已选最接近的「{best[1]}」。"
                    "若这不是你要找的人，请改用主页链接或 sec_uid。")
            return best[0]

        # 没有候选 —— 区分「被风控拦」与「确实搜不到」，给出能落地的提示
        nil = payload.get("search_nil_info") if isinstance(payload, dict) else None
        if isinstance(nil, dict) and nil.get("search_nil_type") == "verify_check":
            die(f"抖音对「{raw}」的搜索请求触发了人机验证（verify_check），"
                "接口返回空结果，因此拿不到候选博主。\n"
                "   这是平台风控，本技能不提供绕过手段。\n"
                "   请改用博主主页链接（含 /user/MS4w...）或 sec_uid —— 这两种方式稳定可用。")
        die(f"按昵称「{raw}」没有搜到候选博主。\n"
            "   请改用主页链接（含 /user/MS4w...）或直接提供 sec_uid。")
    except Exception as e:
        log(f"  ⚠️ 搜索失败：{str(e)[:100]}")

    die(f"没能从「{raw}」解析出博主。\n"
        "   可改用主页链接（含 /user/MS4w...）或直接提供 sec_uid。")


# 滚动：把所有可滚动容器都推到底部
SCROLL_JS = """() => {
    let moved = 0;
    document.querySelectorAll('*').forEach(el => {
        const s = getComputedStyle(el);
        if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
            && el.scrollHeight > el.clientHeight + 100) {
            const before = el.scrollTop;
            el.scrollTop = el.scrollHeight;
            if (el.scrollTop !== before) moved++;
        }
    });
    const b = window.scrollY;
    window.scrollTo(0, document.body.scrollHeight);
    if (window.scrollY !== b) moved++;
    return moved;
}"""


def user_videos(target: str, out_dir: str, limit: int | None = None,
                headed: bool = False, need_login: bool = False,
                rounds: int = 300, use_state: bool = True) -> dict:
    """采集博主主页的公开作品列表（链接 + 元数据）。

    注意：抖音对未登录访客硬性截断作品列表（页面会写「登录后查看更多作品」），
    因此要拿全量必须提供登录态。本函数在未登录时会明确报告实际拿到的条数。
    """
    from playwright.sync_api import sync_playwright

    os.makedirs(out_dir, exist_ok=True)

    api_pages: list = []       # 作品列表接口响应体
    post_urls: list = []

    with sync_playwright() as p:
        storage = STATE_FILE if (use_state and os.path.exists(STATE_FILE)) else None
        if storage:
            log(f"[登录态] 已加载 {storage}")
        else:
            log("[登录态] 无（未登录状态，作品列表会被截断）")

        browser = _start_browser(p, headed)
        ctx = _new_ctx(browser, storage)
        page = ctx.new_page()

        def on_response(resp):
            if "aweme/post" in resp.url:
                post_urls.append(resp.url)
                try:
                    api_pages.append(resp.text())
                except Exception:
                    api_pages.append("")

        page.on("response", on_response)

        # ---- 解析博主 ----
        log(f"[1/4] 解析目标：{target}")
        sec_uid = resolve_sec_uid(page, target)
        log(f"  ✅ sec_uid = {sec_uid}")

        # ---- 打开主页 ----
        user_url = f"https://www.douyin.com/user/{sec_uid}"
        log(f"[2/4] 打开主页 {user_url}")
        try:
            page.goto(user_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"  ⚠️ {str(e)[:110]}")
        time.sleep(8)

        # 关掉登录弹窗（否则遮挡且可能拦截滚动）
        for sel in ['[class*="login"] svg', '[class*="close"]']:
            try:
                el = page.query_selector(sel)
                if el:
                    el.click(timeout=2000)
                    time.sleep(1)
                    break
            except Exception:
                continue
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        time.sleep(2)

        logged = is_logged_in(ctx)
        log(f"  登录状态：{'已登录' if logged else '未登录'}")

        # ---- 采集 ----
        log(f"[3/4] 采集作品列表（滚动加载，最多 {rounds} 轮）")

        def dom_ids() -> list:
            try:
                # 必须排除隐藏元素：主页的「推荐」tab 内容也渲染在 DOM 里（display:none），
                # 直接抓 a[href*="/video/"] 会把别的博主的视频混进来（实测踩过）。
                hrefs = page.evaluate("""() => {
                    const out = [];
                    document.querySelectorAll('a[href*="/video/"]').forEach(a => {
                        if (a.offsetParent === null) return;
                        const r = a.getBoundingClientRect();
                        if (r.width < 60 || r.height < 60) return;
                        out.push(a.getAttribute('href'));
                    });
                    return out;
                }""") or []
            except Exception:
                return []
            out = []
            for h in hrefs:
                m = re.search(r"/video/(\d{15,25})", h or "")
                if m:
                    out.append(m.group(1))
            return list(dict.fromkeys(out))

        seen: dict = {}      # aweme_id -> 记录
        stall = 0
        blocked_note = ""
        for i in range(rounds):
            for x in dom_ids():
                seen.setdefault(x, {"video_id": x, "from": "dom"})
            # 页面上的限流提示
            if not blocked_note:
                try:
                    t = page.inner_text("body")
                    if "登录后查看更多作品" in t or "登录后查看更多" in t:
                        blocked_note = "登录后查看更多作品"
                except Exception:
                    pass
            if limit and len(seen) >= limit:
                break
            try:
                moved = page.evaluate(SCROLL_JS)
                page.keyboard.press("End")
            except Exception:
                moved = 0
            time.sleep(1.4)
            before = len(seen)
            for x in dom_ids():
                seen.setdefault(x, {"video_id": x, "from": "dom"})
            grew = len(seen) - before
            if grew == 0:
                stall += 1
                if stall >= 6:
                    log(f"  ⏹ 连续 6 轮无新增，停止（当前 {len(seen)} 条）")
                    break
            else:
                stall = 0
                if len(seen) % 20 < grew or i == 0:
                    log(f"  📈 第 {i+1} 轮：累计 {len(seen)} 条")
            if i % 10 == 9:
                log(f"     …已滚 {i+1} 轮，累计 {len(seen)} 条，"
                    f"接口分页 {len(post_urls)}")

        # ---- 用接口数据补元数据 ----
        api_ids: set = set()
        for body in api_pages:
            try:
                d = json.loads(body)
            except Exception:
                continue
            for it in (d.get("aweme_list") or []):
                aid = it.get("aweme_id")
                if not aid:
                    continue
                api_ids.add(aid)
                rec = seen.setdefault(aid, {"video_id": aid, "from": "api"})
                rec.update({
                    "desc": it.get("desc") or "",
                    "create_time": it.get("create_time"),
                    "digg_count": (it.get("statistics") or {}).get("digg_count"),
                    "comment_count": (it.get("statistics") or {}).get("comment_count"),
                    "share_count": (it.get("statistics") or {}).get("share_count"),
                    "duration": (it.get("video") or {}).get("duration"),
                    "is_top": it.get("is_top"),
                })

        # ---- 博主信息 ----
        prof = {}
        try:
            t = page.inner_text("body")
            mn = re.search(r"([^\n]{1,30})\n关注\s*([\d.万]+)\s*粉丝\s*([\d.万]+)\s*获赞\s*([\d.万]+)", t)
            if mn:
                prof = {"nickname": mn.group(1).strip(),
                        "following": mn.group(2), "fans": mn.group(3),
                        "likes": mn.group(4)}
            mm = re.search(r"作品\s*([\d,]+)", t)
            if mm:
                prof["works_total"] = mm.group(1).replace(",", "")
        except Exception:
            pass
        if not prof.get("nickname"):
            try:
                prof["nickname"] = page.title().replace("的抖音", "").strip(" -抖音")
            except Exception:
                pass

        try:
            page.screenshot(path=os.path.join(out_dir, "主页截图.png"))
        except Exception:
            pass

        ctx.close()
        browser.close()

    # ------------------------------------------------ 写出
    # 作品列表接口返回的才是「该博主的作品」，是权威数据。
    # DOM 抓到的链接会混入页面推荐位——实测抓到过别的博主的视频（作者完全无关），
    # 所以只要接口有数据，就以接口为准，DOM 结果仅用于触发滚动加载。
    all_records = list(seen.values())
    if api_ids:
        items = [r for r in all_records if r["video_id"] in api_ids]
        dropped = len(all_records) - len(items)
        if dropped:
            log(f"  ℹ️ 剔除 {dropped} 条非接口来源的链接"
                f"（页面推荐位等，非本博主作品）")
    else:
        items = all_records
        log("  ⚠️ 未捕获作品接口，改用页面链接结果（可能混入推荐内容）")

    items.sort(key=lambda r: (r.get("create_time") or 0), reverse=True)

    # 1) 纯链接
    links = [f"https://www.douyin.com/video/{r['video_id']}" for r in items]
    with open(os.path.join(out_dir, "作品链接.txt"), "w",
              encoding="utf-8") as f:
        f.write("\n".join(links) + "\n")

    # 2) CSV（Excel 友好）
    import csv
    with open(os.path.join(out_dir, "作品清单.csv"), "w", encoding="utf-8-sig",
              newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "作品ID", "标题", "发布时间", "时长(秒)",
                    "点赞", "评论", "分享", "是否置顶", "链接"])
        for i, r in enumerate(items, 1):
            ts = r.get("create_time")
            when = ""
            if ts:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
            dur = r.get("duration")
            w.writerow([
                i, r["video_id"],
                (r.get("desc") or "").replace("\n", " ")[:200],
                when, round(dur / 1000, 1) if dur else "",
                r.get("digg_count", ""), r.get("comment_count", ""),
                r.get("share_count", ""),
                "是" if r.get("is_top") else "",
                f"https://www.douyin.com/video/{r['video_id']}",
            ])

    # 3) Markdown 报告
    md = [f"# {prof.get('nickname') or '抖音博主'} 的作品列表", ""]
    md += [f"- 主页：{user_url}"]
    if prof.get("works_total"):
        md += [f"- 主页显示作品总数：**{prof['works_total']}**"]
    if prof.get("fans"):
        md += [f"- 粉丝：{prof['fans']}　获赞：{prof.get('likes', '-')}　"
               f"关注：{prof.get('following', '-')}"]
    md += [f"- 本次采集到：**{len(items)}** 条",
           f"- 数据来源：作品列表接口（{len(post_urls)} 次分页）"
           + ("，并经页面链接交叉校验" if api_ids
              else "（接口未捕获，改用页面链接，可能混入推荐内容）"),
           f"- 登录状态：{'已登录' if logged else '未登录'}",
           f"- 采集时间：{time.strftime('%Y-%m-%d %H:%M:%S')}", ""]

    if blocked_note and prof.get("works_total"):
        try:
            got, tot = len(items), int(prof["works_total"])
            if got < tot:
                md += [f"> ⚠️ **未拿全**：主页共 {tot} 条，本次仅 {got} 条。",
                       "> 抖音对未登录访客截断作品列表（页面提示「登录后查看更多作品」）。",
                       "> 解决办法：先运行 `login` 子命令扫码登录，再重跑本命令。", ""]
        except Exception:
            pass

    md += ["| # | 标题 | 发布 | 点赞 | 链接 |", "|---|---|---|---|---|"]
    for i, r in enumerate(items, 1):
        ts = r.get("create_time")
        when = time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "-"
        desc = (r.get("desc") or "").replace("|", "｜").replace("\n", " ")[:60]
        md += [f"| {i} | {desc} | {when} | {r.get('digg_count', '-')} | "
               f"[打开](https://www.douyin.com/video/{r['video_id']}) |"]
    md += ["", "---",
           "*链接可直接用于 batch 子命令批量提取文案：*",
           "`python douyin_transcript.py batch 作品链接.txt -o <输出目录>`"]
    with open(os.path.join(out_dir, "作品清单.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    # 4) 原始数据
    with open(os.path.join(out_dir, "作品数据.json"), "w", encoding="utf-8") as f:
        json.dump({"sec_uid": sec_uid, "profile": prof, "logged_in": logged,
                   "count": len(items), "items": items,
                   "api_pages": len(post_urls)}, f, ensure_ascii=False, indent=2)

    log("")
    log("=" * 60)
    log(f"✅ 采集完成 → {out_dir}")
    log(f"   共 {len(items)} 条作品")
    if prof.get("works_total"):
        log(f"   主页显示总数 {prof['works_total']}")
    log(f"   作品链接.txt / 作品清单.csv / 作品清单.md / 作品数据.json")
    if blocked_note:
        log(f"   ⚠️ 页面提示「{blocked_note}」—— 未登录会被截断，"
            f"跑 `login` 子命令登录后可拿全")
    log("=" * 60)

    return {"sec_uid": sec_uid, "count": len(items), "profile": prof,
            "logged_in": logged, "out_dir": out_dir, "blocked": blocked_note}


def main():
    ap = argparse.ArgumentParser(
        description="抖音视频文案提取：链接 → 视频 → 口播文字",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("command",
                    choices=["all", "parse", "grab", "download", "asr", "frames",
                             "batch", "user", "login"],
                    help="all=单条全流程；batch=按链接清单批量处理；"
                         "user=采集某博主的作品链接列表；login=扫码登录并保存登录态；"
                         "parse=只解析ID；grab=抓地址；download=下载；asr=转文字；frames=抽帧")
    ap.add_argument("input", nargs="?", default=None,
                    help="抖音链接 / 分享口令 / 纯视频ID / 本地视频文件（asr、frames）/ "
                         "链接清单 txt（batch）/ 博主主页链接、sec_uid 或昵称（user）")
    ap.add_argument("-o", "--out", default=None, help="输出目录")
    ap.add_argument("-m", "--model", default="small",
                    help="Whisper 模型：tiny/base/small/medium/large-v3（默认 small）")
    ap.add_argument("--prompt", default=DEFAULT_PROMPT, help="行业术语提示词，提升专有名词准确率")
    ap.add_argument("--interval", type=float, default=2.5, help="抽帧间隔秒数，默认 2.5")
    ap.add_argument("--headed", action="store_true", help="显示浏览器窗口（需登录时使用）")
    ap.add_argument("--no-frames", action="store_true", help="跳过抽帧")
    ap.add_argument("--limit", type=int, default=None,
                    help="batch 专用：只处理清单里前 N 条（先试跑几条时用）")
    ap.add_argument("--keep-media", action="store_true",
                    help="batch 专用：保留 mp4 与 wav（默认处理完即删，省磁盘）")
    ap.add_argument("--item-timeout", type=int, default=900,
                    help="batch 专用：单条最长处理秒数，超时强制终止并继续下一条（默认 900）")
    ap.add_argument("--start-index", type=int, default=1,
                    help="batch 专用：第一条的编号（续跑时用，如中断在 24 就填 25）")
    ap.add_argument("--rounds", type=int, default=300,
                    help="user 专用：滚动加载上限轮数（默认 300）")
    args = ap.parse_args()

    cmd = args.command

    if cmd == "login":
        p = cmd_login()
        if not p:
            sys.exit(2)
        return

    if cmd == "user":
        if not args.input:
            die("user 子命令需要博主标识：主页链接 / sec_uid / 昵称")
        out_dir = args.out or os.path.join(os.getcwd(), "douyin_user")
        user_videos(args.input, out_dir, limit=args.limit, headed=args.headed,
                    rounds=args.rounds)
        return

    if cmd == "batch":
        out_root = args.out or os.path.join(os.getcwd(), "douyin_batch")
        batch(args.input, out_root, args.model, args.prompt, args.interval,
              args.no_frames, args.keep_media, limit=args.limit,
              headed=args.headed, item_timeout=args.item_timeout,
              start_index=args.start_index)
        return

    if cmd == "parse":
        vid = resolve_video_id(args.input)
        log(vid)
        return

    if cmd in ("asr", "frames"):
        video = args.input
        if not os.path.exists(video):
            die(f"找不到本地视频文件：{video}")
        out_dir = args.out or os.path.join(os.getcwd(), "douyin_transcript_out")
        os.makedirs(out_dir, exist_ok=True)
        if cmd == "asr":
            transcribe(video, out_dir, args.model, args.prompt)
        else:
            extract_frames(video, out_dir, args.interval)
        return

    # grab / download / all —— 都需要先解析链接
    vid = resolve_video_id(args.input)
    log(f"[解析] video_id = {vid}")
    out_dir = args.out or os.path.join(os.getcwd(), "douyin_transcript", vid)

    info = grab(vid, out_dir, headed=args.headed)

    if cmd == "grab":
        log(f"✅ 信息已保存：{os.path.join(out_dir, 'meta.json')}")
        return

    video = download(info, out_dir)
    if cmd == "download":
        log(f"✅ 视频已保存：{video}")
        return

    # all
    asr = transcribe(video, out_dir, args.model, args.prompt)
    if not args.no_frames:
        extract_frames(video, out_dir, args.interval)
    report = write_report(out_dir, info, asr)

    log("")
    log("=" * 60)
    log(f"✅ 全部完成 → {out_dir}")
    log(f"   文案（纯文本）：{os.path.join(out_dir, 'transcript_plain.txt')}")
    log(f"   文案（带时间戳）：{os.path.join(out_dir, 'transcript_timestamped.txt')}")
    log(f"   汇总报告：{report}")
    if not args.no_frames:
        log(f"   字幕核对图：{os.path.join(out_dir, 'frames_subtitle')}")
    log("=" * 60)


if __name__ == "__main__":
    main()
