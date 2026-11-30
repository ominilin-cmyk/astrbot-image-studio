"""海报「图文分离」高质感排版合成器。

优先调用本机已安装的 Edge / Chrome / Chromium（--headless=new）配合系统中文字体
渲染现代 HTML5/CSS3 海报排版（支持毛玻璃、渐变遮罩、精准字距、层级留白与零错字渲染）；
若当前系统未安装浏览器，则自动降级为 Pillow 排版兜底。
"""

from __future__ import annotations

import asyncio
import base64
import html
import io
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ASPECT_PIXEL_SIZES: dict[str, tuple[int, int]] = {
    "3:4": (1200, 1600),
    "4:3": (1600, 1200),
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1280, 1280),
}

BROWSER_CANDIDATES = (
    # Windows
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    # macOS
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    # Linux
    Path("/usr/bin/google-chrome"),
    Path("/usr/bin/chromium"),
    Path("/usr/bin/chromium-browser"),
    Path("/usr/bin/microsoft-edge"),
)

FONT_CANDIDATES = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\NotoSansSC-VF.ttf"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path("/System/Library/Fonts/PingFang.ttc"),
)


@dataclass(slots=True)
class PosterLayoutFields:
    brand_kicker: str = ""
    title: str = ""
    subtitle: str = ""
    badges: list[str] = field(default_factory=list)
    footer_left: str = ""
    footer_right: str = ""
    accent_color: str = "#D97757"
    theme: str = "light"  # "light" | "dark"


def find_headless_browser() -> Path | None:
    for path in BROWSER_CANDIDATES:
        if path.is_file():
            return path
    for name in ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _find_fallback_font() -> Path | None:
    for p in FONT_CANDIDATES:
        if p.is_file():
            return p
    return None


def _image_to_data_uri(image_path: Path) -> str:
    with Image.open(image_path) as img:
        buf = io.BytesIO()
        if img.mode == "RGBA":
            img.save(buf, format="PNG")
            mime = "image/png"
        else:
            img.convert("RGB").save(buf, format="JPEG", quality=95)
            mime = "image/jpeg"
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _build_poster_html(
    bg_data_uri: str,
    fields: PosterLayoutFields,
    width: int,
    height: int,
) -> str:
    esc = html.escape
    accent = fields.accent_color if fields.accent_color.startswith("#") else "#D97757"
    is_dark = fields.theme == "dark"

    if is_dark:
        top_grad = "linear-gradient(180deg, rgba(15,20,30,0.88) 0%, rgba(15,20,30,0.68) 28%, rgba(15,20,30,0.0) 56%)"
        bot_grad = "linear-gradient(0deg, rgba(15,20,30,0.86) 0%, rgba(15,20,30,0.35) 14%, rgba(15,20,30,0.0) 26%)"
        title_color = "#FAF8F4"
        sub_color = "rgba(245,243,238,0.88)"
        kicker_bg = "rgba(255,255,255,0.14)"
        kicker_color = "#FFFFFF"
        badge_bg = "rgba(255,255,255,0.14)"
        badge_border = "rgba(255,255,255,0.28)"
        badge_color = "#FFFFFF"
        footer_color = "rgba(245,243,238,0.86)"
    else:
        top_grad = "linear-gradient(180deg, rgba(251,249,244,0.96) 0%, rgba(251,249,244,0.84) 26%, rgba(251,249,244,0.0) 54%)"
        bot_grad = "linear-gradient(0deg, rgba(251,249,244,0.95) 0%, rgba(251,249,244,0.62) 13%, rgba(251,249,244,0.0) 24%)"
        title_color = "#1B2230"
        sub_color = "#3E4A5E"
        kicker_bg = f"{accent}1F"
        kicker_color = accent
        badge_bg = "rgba(255,255,255,0.82)"
        badge_border = "rgba(27,34,48,0.12)"
        badge_color = "#1F2937"
        footer_color = "#374151"

    kicker_html = (
        f'<div class="kicker"><span class="dot"></span>{esc(fields.brand_kicker)}</div>'
        if fields.brand_kicker.strip()
        else ""
    )
    subtitle_html = (
        f'<div class="subtitle">{esc(fields.subtitle)}</div>'
        if fields.subtitle.strip()
        else ""
    )
    badges_clean = [b.strip() for b in fields.badges if b and b.strip()][:4]
    badges_html = ""
    if badges_clean:
        items = "".join(f'<span class="badge">{esc(b)}</span>' for b in badges_clean)
        badges_html = f'<div class="badges">{items}</div>'

    footer_html = ""
    if fields.footer_left.strip() or fields.footer_right.strip():
        footer_html = f"""
        <div class="footer">
          <div class="footer-left">{esc(fields.footer_left)}</div>
          <div class="footer-right">{esc(fields.footer_right)}</div>
        </div>
        """

    title_len = len(fields.title.strip())
    title_px = 78 if title_len <= 8 else (64 if title_len <= 14 else 52)
    pad_x = int(width * 0.075)
    pad_top = int(height * 0.065)
    pad_bot = int(height * 0.048)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {width}px;
    height: {height}px;
    overflow: hidden;
    font-family: "Noto Sans SC", "Noto Sans CJK SC", "Microsoft YaHei", "PingFang SC", sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .canvas {{
    position: relative;
    width: {width}px;
    height: {height}px;
    background-image: url("{bg_data_uri}");
    background-size: cover;
    background-position: center center;
  }}
  .top-veil {{
    position: absolute;
    inset: 0;
    background: {top_grad};
    pointer-events: none;
  }}
  .bot-veil {{
    position: absolute;
    inset: 0;
    background: {bot_grad};
    pointer-events: none;
  }}
  .header {{
    position: absolute;
    top: {pad_top}px;
    left: {pad_x}px;
    right: {pad_x}px;
    display: flex;
    flex-direction: column;
    gap: 20px;
  }}
  .kicker {{
    display: inline-flex;
    align-items: center;
    gap: 10px;
    align-self: flex-start;
    padding: 9px 20px;
    border-radius: 999px;
    background: {kicker_bg};
    color: {kicker_color};
    font-size: 24px;
    font-weight: 700;
    letter-spacing: 0.08em;
    backdrop-filter: blur(10px);
  }}
  .dot {{
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: {accent};
  }}
  .title {{
    font-family: "Noto Serif SC", "Noto Serif CJK SC", "Noto Sans SC", "Microsoft YaHei", serif;
    font-size: {title_px}px;
    font-weight: 800;
    line-height: 1.18;
    letter-spacing: 0.02em;
    color: {title_color};
    max-width: 96%;
    word-break: keep-all;
  }}
  .subtitle {{
    font-size: 30px;
    font-weight: 500;
    line-height: 1.5;
    color: {sub_color};
    max-width: 90%;
  }}
  .badges {{
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 6px;
  }}
  .badge {{
    padding: 10px 22px;
    border-radius: 14px;
    background: {badge_bg};
    border: 1.5px solid {badge_border};
    color: {badge_color};
    font-size: 24px;
    font-weight: 600;
    backdrop-filter: blur(12px);
    box-shadow: 0 6px 20px rgba(0,0,0,0.06);
  }}
  .footer {{
    position: absolute;
    left: {pad_x}px;
    right: {pad_x}px;
    bottom: {pad_bot}px;
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    gap: 24px;
    padding-top: 18px;
    border-top: 1.5px solid rgba(128,128,128,0.28);
    color: {footer_color};
    font-size: 24px;
    font-weight: 500;
    letter-spacing: 0.03em;
  }}
  .footer-right {{
    text-align: right;
    font-weight: 700;
    color: {accent};
  }}
</style>
</head>
<body>
  <div class="canvas">
    <div class="top-veil"></div>
    <div class="bot-veil"></div>
    <div class="header">
      {kicker_html}
      <div class="title">{esc(fields.title)}</div>
      {subtitle_html}
      {badges_html}
    </div>
    {footer_html}
  </div>
</body>
</html>"""


def _render_browser_sync(
    browser: Path,
    base_image: Path,
    output_path: Path,
    fields: PosterLayoutFields,
    aspect_ratio: str,
) -> Path:
    width, height = ASPECT_PIXEL_SIZES.get(aspect_ratio, (1200, 1600))
    bg_uri = _image_to_data_uri(base_image)
    html_text = _build_poster_html(bg_uri, fields, width, height)

    with tempfile.TemporaryDirectory(prefix="harness_layout_") as tmp:
        tmp_dir = Path(tmp)
        html_file = tmp_dir / "poster.html"
        profile_dir = tmp_dir / "profile"
        html_file.write_text(html_text, encoding="utf-8")

        cmd = [
            str(browser),
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--force-device-scale-factor=1",
            f"--user-data-dir={profile_dir}",
            f"--window-size={width},{height}",
            f"--screenshot={output_path}",
            html_file.as_uri(),
        ]
        if os.name != "nt" and getattr(os, "geteuid", lambda: 1)() == 0:
            cmd.insert(2, "--no-sandbox")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not output_path.is_file() or output_path.stat().st_size < 1024:
            raise RuntimeError(
                f"无头浏览器排版失败 rc={proc.returncode}: {(proc.stderr or '')[:240]}"
            )
    with Image.open(output_path) as rendered:
        if rendered.size != (width, height):
            cropped = rendered.crop((0, 0, min(width, rendered.width), min(height, rendered.height)))
            if cropped.size != (width, height):
                cropped = cropped.resize((width, height), Image.Resampling.LANCZOS)
            cropped.save(output_path, format="PNG")
    return output_path


def _render_pillow_fallback(
    base_image: Path,
    output_path: Path,
    fields: PosterLayoutFields,
    aspect_ratio: str,
) -> Path:
    width, height = ASPECT_PIXEL_SIZES.get(aspect_ratio, (1200, 1600))
    with Image.open(base_image) as img:
        canvas = img.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    band_h = int(height * 0.34)
    for y in range(band_h):
        alpha = int(235 * (1 - y / band_h))
        fill = (20, 25, 35, alpha) if fields.theme == "dark" else (250, 248, 243, alpha)
        draw.line([(0, y), (width, y)], fill=fill)

    font_path = _find_fallback_font()
    title_font = ImageFont.truetype(str(font_path), 68) if font_path else ImageFont.load_default()
    sub_font = ImageFont.truetype(str(font_path), 30) if font_path else ImageFont.load_default()
    text_color = (250, 248, 244, 255) if fields.theme == "dark" else (27, 34, 48, 255)

    x = int(width * 0.075)
    y = int(height * 0.07)
    if fields.title:
        draw.text((x, y), fields.title, fill=text_color, font=title_font)
        y += 96
    if fields.subtitle:
        draw.text((x, y), fields.subtitle, fill=text_color, font=sub_font)
    if fields.footer_left or fields.footer_right:
        foot = "  ·  ".join(p for p in (fields.footer_left, fields.footer_right) if p)
        draw.text((x, int(height * 0.92)), foot, fill=text_color, font=sub_font)

    final = Image.alpha_composite(canvas, overlay).convert("RGB")
    final.save(output_path, format="PNG")
    return output_path


async def render_poster_layout(
    base_image: Path,
    output_path: Path,
    fields: PosterLayoutFields,
    *,
    aspect_ratio: str = "3:4",
) -> tuple[Path, str]:
    """合成图文分离海报，返回 (输出路径, 渲染器标识)。"""
    browser = find_headless_browser()
    if browser is not None:
        try:
            await asyncio.to_thread(
                _render_browser_sync, browser, base_image, output_path, fields, aspect_ratio
            )
            return output_path, f"headless_html:{browser.name}"
        except Exception:
            pass
    await asyncio.to_thread(
        _render_pillow_fallback, base_image, output_path, fields, aspect_ratio
    )
    return output_path, "pillow_fallback"
