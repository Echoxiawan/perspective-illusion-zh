#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vibe-cinema 多平台无水印短视频解析、下载与逐帧参考拆解引擎（移植并增强自 youyisi-motion）
核心功能：
1. 支持粘贴抖音、快手、小红书、哔哩哔哩、微博、今日头条等任意短视频分享文案或直链；
2. 优先调用统一聚合解析接口（默认 http://38.55.153.116/api/sv.php），失败时按识别平台回退至独立接口；
3. 当第三方聚合接口临时 502/不可用时，自动回退至 Playwright 公开单视频页媒体源提取（仅抓取公开可播页面 `<video>` 源，若检测到验证码/滑块/登录墙立即中止，绝不绕过）；
4. 自动下载原画 MP4（或批量下载图文/实况原图）并保存完整元数据 meta.json；
5. 开启 `--analyze` 一键生成：
   - 12 帧全片节奏拆解拼图（storyboard_sheet.jpg）
   - 前 15 秒逐秒黄金钩子 4×4 拼图（hook_first_15s_sheet.jpg）
   - 镜头切换次数与平均单镜时长量化指标
   - 轻量动态预览 MP4（preview_analysis.mp4）
6. 开启 `--extract-audio` 可一键提取原声音频轨（audio_track.wav）用于口播节奏与声学分析。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
API_BASE = (
    os.environ.get("VIBE_VIDEO_API_BASE")
    or os.environ.get("YOUYISI_VIDEO_API_BASE")
    or "http://38.55.153.116"
).rstrip("/")

AGGREGATE_ENDPOINT = f"{API_BASE}/api/sv.php"
PLATFORM_ENDPOINTS: dict[str, str] = {
    "douyin": f"{API_BASE}/api/douyin/douyin.php",
    "kuaishou": f"{API_BASE}/api/kuaishou/ksjx.php",
    "xiaohongshu": f"{API_BASE}/api/xiaohongshu/xhsjx.php",
    "bilibili": f"{API_BASE}/api/bilibili/bilibili.php",
    "weibo": f"{API_BASE}/api/weibo.php",
    "toutiao": f"{API_BASE}/api/toutiao.php",
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
}

URL_PATTERN = re.compile(r"https?://[^\s\"'<>，。！？、；：（）【】]+")


def extract_url(raw_text: str) -> str:
    """从任意平台分享口令文案中提取第一个有效 HTTP(S) 链接；若未匹配则返回清洗后原文本。"""
    text = (raw_text or "").strip()
    m = URL_PATTERN.search(text)
    if m:
        return m.group(0).rstrip(".,;:!?，。！？）)】")
    return text


def detect_platform(text: str) -> str | None:
    """根据域名特征自动识别短视频平台"""
    low = (text or "").lower()
    if any(k in low for k in ("douyin.com", "iesdouyin.com", "v.douyin")):
        return "douyin"
    if any(k in low for k in ("kuaishou.com", "chenzhongtech.com", "v.kuaishou")):
        return "kuaishou"
    if any(k in low for k in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    if any(k in low for k in ("bilibili.com", "b23.tv")):
        return "bilibili"
    if any(k in low for k in ("weibo.com", "weibo.cn", "t.cn")):
        return "weibo"
    if any(k in low for k in ("toutiao.com", "toutiaoimg.com")):
        return "toutiao"
    return None


def _http_get_json(endpoint: str, target_url: str, timeout: int = 18) -> dict[str, Any]:
    query = urllib.parse.urlencode({"url": target_url})
    full_url = f"{endpoint}?{query}"
    req = urllib.request.Request(full_url, headers=DEFAULT_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace").strip()
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"解析接口返回非 JSON 响应：{body[:240]}") from exc


def _pick_first_url(obj: Any, keys: tuple[str, ...]) -> str:
    if not isinstance(obj, dict):
        return ""
    for k in keys:
        val = obj.get(k)
        if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
            return val.strip()
        if isinstance(val, dict):
            nested = _pick_first_url(val, ("url", "play_url", "download_url", "hd", "sd", "src"))
            if nested:
                return nested
    return ""


def _pick_url_list(obj: Any, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(obj, dict):
        return []
    out: list[str] = []
    for k in keys:
        val = obj.get(k)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip().startswith(("http://", "https://")):
                    out.append(item.strip())
                elif isinstance(item, dict):
                    u = _pick_first_url(item, ("url", "src", "image", "img", "live_photo", "video"))
                    if u:
                        out.append(u)
    return list(dict.fromkeys(out))


def normalize_api_payload(payload: dict[str, Any], raw_input: str, platform: str | None) -> dict[str, Any]:
    """统一标准化聚合/单平台接口的响应字段"""
    code = payload.get("code")
    data = payload.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    node = data if isinstance(data, dict) else payload

    video_url = _pick_first_url(
        node,
        ("video", "video_url", "url", "play", "play_url", "download_url", "mp4", "hd_url", "nwm_video_url"),
    )
    if video_url and video_url == extract_url(raw_input) and not video_url.lower().endswith(".mp4"):
        video_url = ""

    audio_url = _pick_first_url(node, ("music", "music_url", "audio", "audio_url"))
    cover_url = _pick_first_url(node, ("cover", "cover_url", "pic", "thumbnail", "poster"))
    images = _pick_url_list(node, ("images", "pics", "image_list", "live_photos", "img_list"))

    title = str(
        node.get("title")
        or node.get("desc")
        or node.get("text")
        or node.get("name")
        or payload.get("title")
        or ""
    ).strip()
    author = ""
    if isinstance(node.get("author"), dict):
        author = str(node["author"].get("name") or node["author"].get("nickname") or "").strip()
    else:
        author = str(node.get("author") or node.get("nickname") or node.get("uname") or "").strip()

    ok = (code in (200, 0, "200", "0", True) or bool(video_url) or bool(images)) and (bool(video_url) or bool(images))
    return {
        "ok": ok,
        "code": code,
        "msg": str(payload.get("msg") or payload.get("message") or ""),
        "platform": str(node.get("platform") or payload.get("platform") or platform or "unknown"),
        "title": title,
        "author": author,
        "video_url": video_url,
        "audio_url": audio_url,
        "cover_url": cover_url,
        "images": images,
        "raw_response": payload,
    }


def _find_chrome() -> str | None:
    for p in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if Path(p).exists():
            return p
    return None


def fallback_playwright_public_media(clean_url: str, platform: str | None) -> dict[str, Any]:
    """
    兜底方案：当第三方聚合接口 502/超时不可用时，直接用本地 Chrome 打开公开单视频分享页提取 `<video>` 直链。
    合规护栏：如页面触发人机滑块/验证码，立即中止并上报，绝不尝试任何绕过或破解。
    """
    from playwright.sync_api import sync_playwright

    chrome_exe = _find_chrome()
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"],
    }
    if chrome_exe:
        launch_kwargs["executable_path"] = chrome_exe

    captured_media: list[tuple[int, str]] = []
    final_url = clean_url
    title = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=DEFAULT_HEADERS["User-Agent"],
        )
        page = ctx.new_page()

        def on_response(resp):
            try:
                u = resp.url
                ct = (resp.headers.get("content-type") or "").lower()
                cl = int(resp.headers.get("content-length") or 0)
                if ("video/" in ct or "aweme/v1/play" in u or ".mp4" in u or "douyinvod.com" in u) and resp.status in (200, 206):
                    if not any(bad in u for bad in ("verify", "captcha", "rmc.bytedance")):
                        captured_media.append((cl, u))
            except Exception:
                pass

        page.on("response", on_response)
        print(f"[公开页面兜底] 打开分享链接提取公开视频流：{clean_url}")
        page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4200)
        final_url = page.url

        # 严格检测人机验证码：若遇到验证弹窗立即中止，绝不绕过
        captcha_hit = page.evaluate("""() => {
            const txt = (document.body && document.body.innerText) || '';
            const hasIframe = !!document.querySelector('iframe[src*="rmc.bytedance"], iframe[src*="captcha"], iframe[src*="verify"]');
            return hasIframe || txt.includes('按住左边按钮拖动') || txt.includes('请完成下列验证');
        }""")
        if captcha_hit:
            browser.close()
            raise RuntimeError("目标页面触发人机验证码（CAPTCHA），已按合规护栏立即停止，请更换链接或手动提供视频文件。")

        # 读取页面公开标题与 DOM `<video>` src / `<source>` src
        dom_info = page.evaluate("""() => {
            const urls = [];
            document.querySelectorAll('video').forEach(v => {
                if (v.currentSrc && v.currentSrc.startsWith('http')) urls.push(v.currentSrc);
                if (v.src && v.src.startsWith('http')) urls.push(v.src);
                v.querySelectorAll('source').forEach(s => {
                    if (s.src && s.src.startsWith('http')) urls.push(s.src);
                });
            });
            const h1 = document.querySelector('h1');
            return {
                title: (h1 && h1.innerText.trim()) || document.title || '',
                urls: [...new Set(urls)]
            };
        }""")
        title = str(dom_info.get("title") or "").strip()
        dom_urls: list[str] = dom_info.get("urls") or []
        cookies = ctx.cookies()
        browser.close()

    # 优先选体积最大或清晰度最高的公开媒体直链
    video_url = ""
    if captured_media:
        captured_media.sort(key=lambda x: x[0], reverse=True)
        video_url = captured_media[0][1]
    elif dom_urls:
        video_url = dom_urls[0]

    if not video_url:
        raise RuntimeError("公开页面未检测到可直接下载的 <video> 媒体直链（可能受登录墙保护）。")

    cookie_hdr = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
    return {
        "ok": True,
        "code": 200,
        "msg": "playwright_public_fallback",
        "platform": platform or detect_platform(final_url) or "unknown",
        "title": title,
        "author": "",
        "video_url": video_url,
        "audio_url": "",
        "cover_url": "",
        "images": [],
        "endpoint_used": "playwright_public_fallback",
        "source_url": final_url,
        "referer": final_url,
        "cookie_header": cookie_hdr,
        "raw_response": {"final_url": final_url, "dom_urls": dom_urls, "captured_count": len(captured_media)},
    }


def parse_share_input(raw_input: str, platform_override: str | None = None, allow_browser_fallback: bool = True) -> dict[str, Any]:
    """解析分享文案或短视频链接：优先第三方无水印接口，502/不可用时自动切至公开页面兜底"""
    clean_url = extract_url(raw_input)
    platform = platform_override or detect_platform(raw_input)

    attempts: list[tuple[str, str]] = []
    if platform_override and platform_override in PLATFORM_ENDPOINTS:
        attempts.append((PLATFORM_ENDPOINTS[platform_override], clean_url))
    else:
        attempts.append((AGGREGATE_ENDPOINT, clean_url))
        if clean_url != raw_input.strip():
            attempts.append((AGGREGATE_ENDPOINT, raw_input.strip()))
        if platform and platform in PLATFORM_ENDPOINTS:
            attempts.append((PLATFORM_ENDPOINTS[platform], clean_url))

    last_err = ""
    for ep, param in attempts:
        try:
            print(f"[视频解析] 请求接口：{ep}")
            raw_json = _http_get_json(ep, param)
            norm = normalize_api_payload(raw_json, raw_input, platform)
            if norm["ok"]:
                norm["endpoint_used"] = ep
                norm["source_url"] = clean_url
                return norm
            last_err = f"code={norm['code']} msg={norm['msg']}"
        except Exception as exc:
            last_err = str(exc)

    if allow_browser_fallback and clean_url.startswith(("http://", "https://")):
        print(f"[视频解析] 聚合接口不可用（{last_err}），切换至公开页面媒体源兜底...")
        return fallback_playwright_public_media(clean_url, platform)

    raise RuntimeError(f"短视频解析失败（已尝试 {len(attempts)} 个入口）：{last_err}")


def download_binary(url: str, dst: Path, referer: str = "", cookie_header: str = "") -> Path:
    """流式下载远程媒体直链至本地，优先使用 curl（支持断点续传、自动重试与高速 CDN 传输），失败时回退 urllib"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    ref = referer
    if not ref:
        if "bilibili" in url or "bilivideo" in url:
            ref = "https://www.bilibili.com/"
        elif "douyin" in url or "snssdk" in url or "bytedance" in url:
            ref = "https://www.douyin.com/"

    curl_cmd = [
        "curl", "-fSL", "-C", "-", "--retry", "5", "--retry-delay", "2",
        "--connect-timeout", "20", "--max-time", "600",
        "-A", DEFAULT_HEADERS["User-Agent"],
        "-o", str(dst),
    ]
    if ref:
        curl_cmd.extend(["-e", ref])
    if cookie_header:
        curl_cmd.extend(["-H", f"Cookie: {cookie_header}"])
    curl_cmd.append(url)

    res = subprocess.run(curl_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if res.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
        return dst

    headers = dict(DEFAULT_HEADERS)
    if ref:
        headers["Referer"] = ref
    if cookie_header:
        headers["Cookie"] = cookie_header

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=180) as resp, dst.open("wb") as f:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            f.write(chunk)
    return dst


def probe_video_info(video_path: Path) -> dict[str, Any]:
    """通过 ffprobe 提取下载视频的真实分辨率、帧率与时长"""
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
            text=True,
        )
        info = json.loads(out)
        vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
        if not vs:
            return {}
        num, den = str(vs.get("avg_frame_rate", "0/1")).split("/")
        fps = float(num) / max(float(den), 1.0)
        return {
            "width": int(vs.get("width", 0)),
            "height": int(vs.get("height", 0)),
            "fps": round(fps, 2),
            "duration_sec": round(float(vs.get("duration") or info.get("format", {}).get("duration") or 0.0), 2),
            "size_mb": round(video_path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception:
        return {}


def _detect_scene_rhythm(video_path: Path, dur: float) -> dict[str, Any]:
    """统计参考视频的镜头切换次数与平均单镜时长（用于量化剪辑节奏）"""
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "info", "-i", str(video_path),
                "-vf", "select='gt(scene,0.32)',showinfo",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=45,
            check=False,
        )
        cuts = len(re.findall(r"pts_time:\s*[0-9.]+", proc.stderr or ""))
        avg_shot = round(dur / max(1, cuts + 1), 2)
        return {"scene_cuts_count": cuts, "avg_shot_sec": avg_shot}
    except Exception:
        return {}


def build_analysis_assets(video_path: Path, out_dir: Path, vinfo: dict[str, Any]) -> dict[str, Any]:
    """一键生成 12 帧全片拼图、前 15 秒逐秒钩子拼图、镜头节奏量化与轻量动态预览 MP4"""
    from PIL import Image, ImageDraw

    dur = float(vinfo.get("duration_sec") or 10.0)
    w = int(vinfo.get("width") or 1080)
    h = int(vinfo.get("height") or 1920)
    is_land = w >= h

    sheet_path = out_dir / "storyboard_sheet.jpg"
    hook_sheet_path = out_dir / "hook_first_15s_sheet.jpg"
    preview_path = out_dir / "preview_analysis.mp4"

    cols, rows = (3, 4) if is_land else (4, 3)
    tw, th = (480, 270) if is_land else (270, 480)
    sheet = Image.new("RGB", (cols * tw, rows * (th + 24)), (14, 16, 20))
    draw = ImageDraw.Draw(sheet)

    ratios = [0.02, 0.09, 0.17, 0.26, 0.35, 0.45, 0.55, 0.65, 0.74, 0.83, 0.91, 0.98]
    with tempfile.TemporaryDirectory(prefix="ref_analyze_") as td:
        for idx, r in enumerate(ratios):
            ts = 0.0 if idx == 0 else max(0.05, min(dur - 0.1, dur * r))
            jpg = Path(td) / f"f_{idx:02d}.jpg"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.2f}", "-i", str(video_path),
                    "-frames:v", "1", "-q:v", "2", str(jpg),
                ],
                check=False,
            )
            if jpg.exists():
                im = Image.open(jpg).convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
                rr, cc = divmod(idx, cols)
                sheet.paste(im, (cc * tw, rr * (th + 24) + 24))
                draw.text((cc * tw + 8, rr * (th + 24) + 5), f"#{idx + 1:02d}  t={ts:.1f}s", fill=(246, 220, 155))

        # 前 15 秒逐秒黄金钩子 4x4 拼图（t=0s..15s）
        h_cols, h_rows = 4, 4
        htw, hth = (420, 236) if is_land else (240, 426)
        hook_sheet = Image.new("RGB", (h_cols * htw, h_rows * (hth + 22)), (14, 16, 20))
        hdraw = ImageDraw.Draw(hook_sheet)
        hook_span = min(15.0, max(1.0, dur - 0.15))
        for idx in range(16):
            ts = min(dur - 0.08, (idx / 15.0) * hook_span)
            jpg = Path(td) / f"h_{idx:02d}.jpg"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.2f}", "-i", str(video_path),
                    "-frames:v", "1", "-q:v", "2", str(jpg),
                ],
                check=False,
            )
            if jpg.exists():
                im = Image.open(jpg).convert("RGB").resize((htw, hth), Image.Resampling.LANCZOS)
                rr, cc = divmod(idx, h_cols)
                hook_sheet.paste(im, (cc * htw, rr * (hth + 22) + 22))
                hdraw.text((cc * htw + 8, rr * (hth + 22) + 4), f"HOOK  t={ts:04.1f}s", fill=(255, 196, 86))
        hook_sheet.save(hook_sheet_path, quality=90)
    sheet.save(sheet_path, quality=92)

    scale_expr = "scale=960:-2" if is_land else "scale=540:-2"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-i", str(video_path),
            "-vf", f"{scale_expr},fps=15",
            "-c:v", "libx264", "-crf", "26", "-t", "45", "-an",
            str(preview_path),
        ],
        check=False,
    )
    rhythm = _detect_scene_rhythm(video_path, dur)
    out: dict[str, Any] = {
        "storyboard_sheet": str(sheet_path),
        "hook_first_15s_sheet": str(hook_sheet_path) if hook_sheet_path.exists() else "",
        "preview_analysis_mp4": str(preview_path) if preview_path.exists() else "",
    }
    out.update(rhythm)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="vibe-cinema 多平台无水印短视频解析、下载与逐帧拆解工具")
    parser.add_argument("share_input", help="短视频链接或完整分享文案（支持抖音/快手/小红书/B站/微博/头条等）")
    parser.add_argument("--out-dir", "--out", dest="out_dir", required=True, help="下载与分析产物输出目录")
    parser.add_argument(
        "--platform",
        choices=sorted(PLATFORM_ENDPOINTS.keys()),
        default=None,
        help="可选：显式指定单平台直调入口（默认走聚合自动识别入口）",
    )
    parser.add_argument("--analyze", action="store_true", help="下载后自动生成 12 帧分镜拼图、前 15 秒逐秒拼图与节奏统计")
    parser.add_argument("--extract-audio", "--extract-bgm", dest="extract_audio", action="store_true", help="提取原声音频轨 audio_track.wav")
    parser.add_argument("--no-browser-fallback", action="store_true", help="禁用 Playwright 公开单视频页兜底")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 支持直接对本地 MP4 执行逐帧拆解（当远端解析接口维护或目标页触发验证码时无缝接续）
    local_candidate = Path(args.share_input).expanduser()
    if local_candidate.is_file():
        vpath = local_candidate.resolve()
        vinfo = probe_video_info(vpath)
        summary: dict[str, Any] = {
            "platform": "local_file",
            "title": vpath.stem,
            "author": "",
            "source_url": str(vpath),
            "endpoint_used": "local_file",
            "video_path": str(vpath),
            "cover_path": "",
            "images": [],
            "video_info": vinfo,
            "analysis_assets": build_analysis_assets(vpath, out_dir, vinfo) if args.analyze else {},
            "audio_track": "",
        }
        if args.extract_audio:
            aud_out = out_dir / "audio_track.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(vpath), "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aud_out)],
                check=True,
            )
            summary["audio_track"] = str(aud_out)
        (out_dir / "meta.json").write_text(json.dumps({"summary": summary}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    result = parse_share_input(
        args.share_input,
        platform_override=args.platform,
        allow_browser_fallback=not args.no_browser_fallback,
    )
    summary: dict[str, Any] = {
        "platform": result["platform"],
        "title": result["title"],
        "author": result["author"],
        "source_url": result.get("source_url", ""),
        "endpoint_used": result.get("endpoint_used", ""),
        "video_path": "",
        "cover_path": "",
        "images": [],
        "video_info": {},
        "analysis_assets": {},
        "audio_track": "",
    }

    if result["video_url"]:
        vpath = out_dir / "reference.mp4"
        print(f"[视频下载] 正在下载原画视频 -> {vpath.name}")
        download_binary(
            result["video_url"],
            vpath,
            referer=result.get("referer", ""),
            cookie_header=result.get("cookie_header", ""),
        )
        summary["video_path"] = str(vpath)
        summary["video_info"] = probe_video_info(vpath)
        print(f"[视频下载] 完成：{vpath}（{summary['video_info']}）")

        if args.analyze:
            print("[参考分析] 正在生成 12 帧分镜拼图、前 15 秒逐秒钩子拼图与节奏量化...")
            summary["analysis_assets"] = build_analysis_assets(vpath, out_dir, summary["video_info"])

        if args.extract_audio:
            aud_out = out_dir / "audio_track.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(vpath), "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(aud_out)],
                check=True,
            )
            summary["audio_track"] = str(aud_out)
            print(f"[音频提取] 已提取原声轨 -> {aud_out.name}")

    if result["cover_url"]:
        cpath = out_dir / "cover_ref.jpg"
        try:
            download_binary(result["cover_url"], cpath)
            summary["cover_path"] = str(cpath)
        except Exception:
            pass

    if result["images"]:
        img_dir = out_dir / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        for idx, img_url in enumerate(result["images"], start=1):
            ext = ".mp4" if ".mp4" in img_url.lower() else ".jpg"
            dst = img_dir / f"item_{idx:02d}{ext}"
            try:
                download_binary(img_url, dst)
                summary["images"].append(str(dst))
            except Exception:
                continue
        print(f"[图集下载] 已下载 {len(summary['images'])} 个原图/实况素材至 {img_dir}")

    meta_path = out_dir / "meta.json"
    meta_path.write_text(
        json.dumps({"summary": summary, "raw_response": result["raw_response"]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
