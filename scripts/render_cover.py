#!/usr/bin/env python3
"""
perspective-illusion 专属多平台电影海报封面渲染器
（移植自 vibe-cinema 的 Playwright 无头 HTML 截图创建方法，封面视觉与分屏对比逻辑专为 3D 城市视错觉大片定制）

支持主题（--theme）：
  - city_cinema     ：全出血雨夜城市电影海报（主力默认，最大程度保留春笋/建筑天际线与湿滑倒影）
  - illusion_split  ：2D 扁平立面 vs 3D 纵深炸开 视错觉双帧对比封面（需传 --compare-image）
  - night_minimal   ：极简衬线影展海报风

支持画幅（--aspects）：
  - 3x4  (1080x1440 小红书 / 抖音竖版)
  - 4x3  (1440x1080 微信视频号横版)
  - 16x9 (1920x1080 B站 / YouTube 宽银幕)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright

SKILL_ROOT = Path(__file__).resolve().parent.parent
COVER_HTML = SKILL_ROOT / "templates" / "cover.html"

ASPECT_MAP: dict[str, tuple[int, int]] = {
    "9x16": (1080, 1920),  # 抖音 / 快手 / 视频号全屏竖版
    "3x4": (1080, 1440),   # 小红书双列 / 抖音主页黄金竖版
    "16x9": (1920, 1080),  # B站 / YouTube / 横屏宽银幕
    "4x3": (1440, 1080),   # 微信视频号横版 / 公众号视频封面
    "1x1": (1080, 1080),   # 朋友圈 / 方形卡片缩略图
}

CACHED_CHROME_CANDIDATES = [
    "/Users/echorich/Library/Caches/ms-playwright/chromium_headless_shell-1243/chrome-headless-shell-mac-arm64/chrome-headless-shell",
    "/Users/echorich/Library/Caches/ms-playwright/chromium_headless_shell-1223/chrome-headless-shell-mac-arm64/chrome-headless-shell",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_chrome() -> str | None:
    """自动探测本地已缓存的 Playwright Chromium 或系统 Chrome"""
    env_exe = os.environ.get("CHROME_EXE", "").strip()
    if env_exe and Path(env_exe).exists():
        return env_exe
    for cand in CACHED_CHROME_CANDIDATES:
        if Path(cand).exists():
            return cand
    return None


def extract_frame_from_video(video_path: Path, ts: float, out_jpg: Path) -> Path:
    """用 ffmpeg 从视频精准抽取高光帧"""
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    subprocess.run([
        ffmpeg, "-y", "-loglevel", "error",
        "-ss", f"{ts:.3f}", "-i", str(video_path),
        "-frames:v", "1", "-q:v", "2", str(out_jpg),
    ], check=True)
    if not out_jpg.exists():
        raise RuntimeError(f"视频抽帧失败：{video_path} @ {ts}s")
    return out_jpg


def image_to_data_uri(img_path: Path) -> str:
    """将本地图片编码为 Data URI，确保无头浏览器稳定零跨域加载"""
    ext = img_path.suffix.lower().lstrip(".")
    mime = "image/png" if ext == "png" else "image/webp" if ext == "webp" else "image/jpeg"
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def render_covers(
    src_image: Path,
    out_dir: Path,
    aspects: list[str],
    opts: dict,
    compare_image: Path | None = None,
    prefix: str = "cover",
) -> list[Path]:
    """基于 templates/cover.html 渲染多平台高清电影海报封面"""
    if not COVER_HTML.exists():
        raise FileNotFoundError(f"未找到封面模板：{COVER_HTML}")

    out_dir.mkdir(parents=True, exist_ok=True)
    frame_uri = image_to_data_uri(src_image)
    compare_uri = image_to_data_uri(compare_image) if compare_image else ""

    chrome_exe = find_chrome()
    launch_kwargs: dict = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
    }
    if chrome_exe:
        launch_kwargs["executable_path"] = chrome_exe

    outputs: list[Path] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        try:
            for asp in aspects:
                asp = asp.strip()
                if asp not in ASPECT_MAP:
                    raise ValueError(f"不支持的画幅：{asp}（可选：{', '.join(ASPECT_MAP.keys())}）")
                cw, ch = ASPECT_MAP[asp]
                page = browser.new_page(viewport={"width": cw, "height": ch}, device_scale_factor=1)
                page.goto(COVER_HTML.resolve().as_uri(), wait_until="load")
                call_opts = dict(opts, frameUri=frame_uri, compareUri=compare_uri, aspect=asp)
                page.evaluate("(o) => window.RENDER_COVER(o)", call_opts)
                page.wait_for_timeout(180)
                out_path = out_dir / f"{prefix}_{asp}.jpg"
                page.screenshot(path=str(out_path), type="jpeg", quality=95)
                outputs.append(out_path)
                page.close()
                print(f"[封面已生成] {out_path} ({cw}x{ch})")
        finally:
            browser.close()
    return outputs


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="perspective-illusion 多平台电影海报封面渲染工具")
    ap.add_argument("--config", help="可选 JSON 配置文件路径")
    ap.add_argument("--image", help="主视觉高清底图路径（3D 炸开高光帧）")
    ap.add_argument("--compare-image", default="", help="可选对照底图路径（2D 超长焦扁平帧，用于 illusion_split 对比封面）")
    ap.add_argument("--video", help="若未提供 --image，可指定 MP4 视频路径自动抽帧")
    ap.add_argument("--time", type=float, default=4.4, help="从视频抽帧的时间点（秒），默认 4.4")
    ap.add_argument("--compare-time", type=float, default=2.2, help="从视频抽对照帧的时间点（秒），默认 2.2")
    ap.add_argument("--out-dir", default=".", help="封面输出目录")
    ap.add_argument("--prefix", default="cover", help="输出文件名前缀，默认 cover")
    ap.add_argument("--aspects", default="9x16,3x4,16x9,4x3,1x1", help="输出画幅列表，逗号分隔：9x16,3x4,16x9,4x3,1x1")
    ap.add_argument("--theme", default="city_cinema", help="封面主题：city_cinema / illusion_split / night_minimal")
    ap.add_argument("--accent", default="#FBBF24", help="高亮强调色（十六进制）")
    ap.add_argument("--series", default="", help="左上角系列微胶囊")
    ap.add_argument("--issue", default="", help="右上角城市坐标/地标标签")
    ap.add_argument("--stat", default="", help="标题上方极简工艺微胶囊")
    ap.add_argument("--kicker", default="", help="主标题上方眉标")
    ap.add_argument("--headline", default="", help="主标题（支持 \\n 换行与 {高亮词} 着色）")
    ap.add_argument("--subline", default="", help="底部副题")
    ap.add_argument("--before-label", default="01 · 超长焦 2D 扁平立面", help="分屏对比模式图 1 角标")
    ap.add_argument("--after-label", default="02 · 滑动变焦 3D 纵深炸开", help="分屏对比模式图 2 角标")
    ap.add_argument("--object-position", default="center 42%", help="主图裁切锚点，默认 center 42%%")
    ap.add_argument("--compare-position", default="center 52%", help="对照图裁切锚点，默认 center 52%%")
    ap.add_argument("--bg-scale", type=float, default=1.0, help="主图缩放，默认 1.0")
    ap.add_argument("--bg-offset-y", type=float, default=0.0, help="主图垂直位移像素，默认 0")
    ap.add_argument("--title-size", type=int, default=0, help="可选自定义主标题字号（px）")
    return ap.parse_args()


def main() -> None:
    args = parse_args()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else {}

    def val(key: str, default):
        v = getattr(args, key, None)
        if v is not None and v != "" and v != 0:
            return v
        return cfg.get(key, default)

    image_arg = val("image", "")
    compare_arg = val("compare_image", "")
    video_arg = val("video", "")
    out_dir = Path(val("out_dir", ".")).resolve()
    aspects_raw = val("aspects", "9x16,3x4,16x9,4x3,1x1")
    aspects = aspects_raw if isinstance(aspects_raw, list) else [x.strip() for x in str(aspects_raw).split(",") if x.strip()]

    opts = {
        "theme": val("theme", "city_cinema"),
        "accent": val("accent", "#FBBF24"),
        "seriesBadge": val("series", ""),
        "issueTag": val("issue", ""),
        "statPill": val("stat", ""),
        "kicker": val("kicker", ""),
        "headline": str(val("headline", "")).replace("\\n", "\n"),
        "subline": val("subline", ""),
        "beforeLabel": val("before_label", "01 · 超长焦 2D 扁平立面"),
        "afterLabel": val("after_label", "02 · 滑动变焦 3D 纵深炸开"),
        "objectPosition": val("object_position", "center 42%"),
        "comparePosition": val("compare_position", "center 52%"),
        "bgScale": float(val("bg_scale", 1.0)),
        "bgOffsetY": float(val("bg_offset_y", 0.0)),
    }
    tsize = int(val("title_size", 0) or 0)
    if tsize > 0:
        opts["titleSize"] = tsize

    tmp_dir_obj = None
    try:
        if image_arg:
            src_img = Path(image_arg).resolve()
            if not src_img.exists():
                raise FileNotFoundError(f"未找到主底图文件：{src_img}")
            cmp_img = Path(compare_arg).resolve() if compare_arg else None
        elif video_arg:
            tmp_dir_obj = tempfile.TemporaryDirectory()
            td = Path(tmp_dir_obj.name)
            src_img = extract_frame_from_video(Path(video_arg).resolve(), float(val("time", 4.4)), td / "main.jpg")
            cmp_img = extract_frame_from_video(Path(video_arg).resolve(), float(val("compare_time", 2.2)), td / "cmp.jpg") if opts["theme"] == "illusion_split" else None
        else:
            raise ValueError("必须提供 --image 或 --video 参数")

        render_covers(src_img, out_dir, aspects, opts, compare_image=cmp_img, prefix=val("prefix", "cover"))
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()


if __name__ == "__main__":
    main()
