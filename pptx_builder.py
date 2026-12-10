"""原生可编辑 PPTX 组装引擎（基于 python-pptx，v2.2.0 路线 A 视觉重构）。

支持：
1. build_editable_poster_pptx: 单页可编辑海报 .pptx（AI 无字主视觉底图 + 原生可编辑标题/案名/落款文本框）
2. build_editable_deck_pptx: 多页原生可编辑演示文稿 .pptx（7 种杂志级差异化版式 + 内页真实配图 + 演讲者备注）
3. build_visual_fullbleed_deck_pptx: 整页视觉成图封装 .pptx（显式要求「整图版」时使用）

v2.2.0 视觉升级（零外部依赖，100% 原生可编辑）：
- 封面：非对称全幅高清大片 + 左侧深色主色面板 + 双色竖向细饰线（右侧 55% 完整露图，废除居中大白盒）；
- 内页：废除全屏 88% 白罩，改用柔和主题实体浅底 + 顶部双色饰条 + 超大淡色章节水印 + 精致分割线；
- 新增 `split_image_text`（左图右文 / 右图左文奇偶交替）嵌入真实高清无字内容配图与图注条；
- 深浅反差主次卡（如首张核心指标卡深色底 + 亮色大数字 + 原生迷你占比条；双栏彩色顶栏对比）；
- 统一支持结构化 `bullets`、`tag` 徽章与全内页 `footer` 结论条，自动剥离 `左栏｜/右栏｜` 布局前缀；
- 克制微圆角（`adjustments[0]=0.04`）+ 跨端字符宽度估算缩档（主/副标题绝不截断，超长要点截断进备注）。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from PIL import Image
from pptx import Presentation

Image.MAX_IMAGE_PIXELS = 40_000_000
PPTX_TARGET_MAX_BYTES = int(19.5 * 1024 * 1024)
_PPTX_IMAGE_TIERS: tuple[tuple[int, int], ...] = ((1920, 88), (1440, 80), (1200, 72))
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls
from pptx.util import Inches, Pt

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - 仅脱离 AstrBot 独立离线调用时兜底
    class _NullLogger:
        def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
            pass

    logger = _NullLogger()  # type: ignore[assignment]

FONT_NAME = "Microsoft YaHei"

POSTER_INCHES: dict[str, tuple[float, float]] = {
    "3:4": (9.0, 12.0),
    "9:16": (7.5, 13.333),
    "1:1": (10.0, 10.0),
    "4:3": (12.0, 9.0),
    "16:9": (13.333, 7.5),
}

_LAYOUT_PREFIX_RE = re.compile(
    r"^(?:左栏|右栏|左侧|右侧|第[一二三四1234][栏列块]|left\s*col(?:umn)?|right\s*col(?:umn)?)\s*[｜|丨:：\-—·/]\s*",
    re.IGNORECASE,
)


def _clean_heading_text(raw: str) -> str:
    s = (raw or "").strip()
    return _LAYOUT_PREFIX_RE.sub("", s).strip() or s


def _hex_to_rgb(hex_str: str, fallback: tuple[int, int, int] = (30, 41, 59)) -> RGBColor:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return RGBColor(int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return RGBColor(*fallback)


def _luminance(hex_str: str) -> float:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) != 6:
        return 0.5
    try:
        r, g, b = int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    except ValueError:
        return 0.5


def resolve_palette_roles(
    selected_palettes: list[dict[str, Any]] | None,
    *,
    style_profile_roles: dict[str, str] | None = None,
    prefer_dark: bool = False,
) -> dict[str, str]:
    """按优先级推导高对比色彩角色：Tier 2 点名色板 > Tier 3 风格档案色板 > 默认兜底。"""
    bg = "#111827" if prefer_dark else "#F3F5F8"
    card = "#1F2937" if prefer_dark else "#FFFFFF"
    cover_panel = "#0F172A" if prefer_dark else "#162C46"
    title = "#F8FAFC" if prefer_dark else "#162C46"
    body = "#CBD5E1" if prefer_dark else "#3E4C5E"
    accent = "#38BDF8" if prefer_dark else "#D49B27"
    secondary_accent = "#34D399" if prefer_dark else "#0D9488"
    accent_soft = "#1E293B" if prefer_dark else "#E7F4F2"
    watermark = "#1E293B" if prefer_dark else "#E1E6EE"
    border = "#334155" if prefer_dark else "#DCE3EC"

    if selected_palettes:
        first = selected_palettes[0]
        roles = first.get("roles")
        if isinstance(roles, dict) and roles.get("background") and roles.get("foreground"):
            cand_bg = roles["background"]
            cand_fg = roles["foreground"]
            if abs(_luminance(cand_bg) - _luminance(cand_fg)) >= 0.35:
                bg = cand_bg
                title = cand_fg
                card = roles.get("card") or card
                body = roles.get("muted_foreground") or cand_fg
                accent = roles.get("accent") or roles.get("primary") or accent
                secondary_accent = roles.get("secondary") or accent
                border = roles.get("border") or border
                cover_panel = cand_fg if _luminance(cand_fg) < 0.30 else cover_panel
        else:
            hexes = list(first.get("preview_hexes") or [])
            if hexes:
                sorted_by_lum = sorted(hexes, key=_luminance)
                if not prefer_dark:
                    if _luminance(sorted_by_lum[0]) < 0.35:
                        title = sorted_by_lum[0]
                        cover_panel = sorted_by_lum[0]
                    accent = sorted_by_lum[len(sorted_by_lum) // 2]
                    secondary_accent = (
                        sorted_by_lum[max(1, len(sorted_by_lum) // 2 - 1)]
                        if len(sorted_by_lum) >= 3
                        else accent
                    )
                else:
                    accent = sorted_by_lum[-1]
                    secondary_accent = sorted_by_lum[-2] if len(sorted_by_lum) >= 2 else accent
    elif isinstance(style_profile_roles, dict) and style_profile_roles:
        bg = style_profile_roles.get("bg_hex") or bg
        card = style_profile_roles.get("card_hex") or card
        cover_panel = style_profile_roles.get("cover_panel_hex") or (
            style_profile_roles.get("title_hex")
            if _luminance(style_profile_roles.get("title_hex", "#FFFFFF")) < 0.25
            else cover_panel
        )
        title = style_profile_roles.get("title_hex") or title
        body = style_profile_roles.get("body_hex") or body
        accent = style_profile_roles.get("accent_hex") or accent
        secondary_accent = style_profile_roles.get("secondary_accent_hex") or accent
        accent_soft = style_profile_roles.get("accent_soft_hex") or accent_soft
        watermark = style_profile_roles.get("watermark_hex") or watermark
        border = style_profile_roles.get("border_hex") or border

    # 最终对比度兜底校验
    if _luminance(card) > 0.5 and _luminance(title) > 0.45:
        title = "#162C46"
        body = "#3E4C5E"
    elif _luminance(card) <= 0.5 and _luminance(title) < 0.55:
        title = "#F8FAFC"
        body = "#CBD5E1"
    if _luminance(cover_panel) > 0.35:
        cover_panel = "#162C46"

    return {
        "bg_hex": bg,
        "card_hex": card,
        "cover_panel_hex": cover_panel,
        "title_hex": title,
        "body_hex": body,
        "accent_hex": accent,
        "secondary_accent_hex": secondary_accent,
        "accent_soft_hex": accent_soft,
        "watermark_hex": watermark,
        "border_hex": border,
    }


def _char_width_em(ch: str) -> float:
    if ch.isspace():
        return 0.30
    o = ord(ch)
    if 0x20 <= o <= 0x7E:
        if ch in "ilI1.,:;|!'`":
            return 0.34
        if ch in "mwMW@#%&":
            return 0.72
        return 0.55
    return 1.0


def _line_width_em(line: str) -> float:
    return sum(_char_width_em(c) for c in line)


def estimate_wrapped_lines(
    text: str,
    box_w_in: float,
    font_size_pt: int,
    *,
    margin_lr_in: float = 0.14,
    safety_factor: float = 1.05,
) -> tuple[int, int]:
    """估算文本在指定宽度与字号下折行后的总行数与段落数（跨 PowerPoint/WPS 通用）。"""
    usable_pt = max(box_w_in - margin_lr_in, 0.35) * 72.0
    cap_em = max(usable_pt / max(font_size_pt * safety_factor, 1.0), 1.0)
    paras = [ln.strip() for ln in (text or "").splitlines() if ln.strip()] or [""]
    total_lines = 0
    for p in paras:
        if not p:
            total_lines += 1
            continue
        w_em = _line_width_em(p)
        total_lines += max(1, int(math.ceil(w_em / cap_em)))
    return total_lines, len(paras)


def _estimated_height_pt(
    text: str,
    box_w_in: float,
    font_size_pt: int,
    *,
    line_spacing: float = 1.28,
    space_after_pt: float = 4.0,
    margin_lr_in: float = 0.14,
) -> float:
    lines, paras = estimate_wrapped_lines(text, box_w_in, font_size_pt, margin_lr_in=margin_lr_in)
    return lines * font_size_pt * line_spacing + max(paras - 1, 0) * space_after_pt


def fit_font_size(
    text: str,
    box_w_in: float,
    box_h_in: float,
    *,
    base_pt: int,
    min_pt: int,
    line_spacing: float = 1.28,
    space_after_pt: float = 4.0,
    margin_lr_in: float = 0.14,
    margin_tb_in: float = 0.10,
) -> tuple[int, bool]:
    """温和缩档估算合适字号，返回 `(chosen_pt, still_overflows)`。"""
    usable_h_pt = max(box_h_in - margin_tb_in, 0.20) * 72.0
    lo = max(8, min(min_pt, base_pt))
    for pt in range(base_pt, lo - 1, -1):
        need_pt = _estimated_height_pt(
            text,
            box_w_in,
            pt,
            line_spacing=line_spacing,
            space_after_pt=space_after_pt,
            margin_lr_in=margin_lr_in,
        )
        if need_pt <= usable_h_pt:
            return pt, False
    return lo, True


def _truncate_text_to_fit(
    text: str,
    box_w_in: float,
    box_h_in: float,
    font_size_pt: int,
    *,
    line_spacing: float = 1.28,
    space_after_pt: float = 4.0,
    margin_lr_in: float = 0.14,
    margin_tb_in: float = 0.10,
) -> tuple[str, bool]:
    """仅用于模型生成的超长要点正文：缩至下限仍溢出时安全截断并加省略号。"""
    clean = (text or "").strip()
    if not clean:
        return "", False
    usable_h_pt = max(box_h_in - margin_tb_in, 0.20) * 72.0
    if _estimated_height_pt(
        clean, box_w_in, font_size_pt, line_spacing=line_spacing, space_after_pt=space_after_pt, margin_lr_in=margin_lr_in
    ) <= usable_h_pt:
        return clean, False

    lo, hi = 1, len(clean)
    best = clean[:1]
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = clean[:mid].rstrip("，。、；：,. ;:-") + "…"
        h = _estimated_height_pt(
            cand, box_w_in, font_size_pt, line_spacing=line_spacing, space_after_pt=space_after_pt, margin_lr_in=margin_lr_in
        )
        if h <= usable_h_pt:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best, True


def _set_shape_fill(shape: Any, hex_color: str, alpha_pct: int = 100) -> None:
    shape.fill.solid()
    shape.fill.fore_color.rgb = _hex_to_rgb(hex_color)
    if alpha_pct < 100:
        sp_pr = shape._element.spPr
        solid_fill = sp_pr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}solidFill")
        if solid_fill is not None:
            srgb = solid_fill[0]
            alpha_val = max(0, min(100000, int(alpha_pct * 1000)))
            srgb.append(parse_xml(f'<a:alpha {nsdecls("a")} val="{alpha_val}"/>'))


def _set_shape_line(shape: Any, hex_color: str | None, width_pt: float = 1.0) -> None:
    if not hex_color:
        shape.line.fill.background()
        return
    shape.line.color.rgb = _hex_to_rgb(hex_color)
    shape.line.width = Pt(width_pt)


def _add_round_rect(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    *,
    fill_hex: str,
    alpha_pct: int = 100,
    border_hex: str | None = None,
    border_pt: float = 0.75,
    radius: float = 0.04,
) -> Any:
    """绘制克制微圆角矩形（替代 PowerPoint 默认笨重的大圆角）。"""
    shp = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(left), Inches(top), Inches(width), Inches(height))
    try:
        shp.adjustments[0] = radius
    except Exception:
        pass
    _set_shape_fill(shp, fill_hex, alpha_pct=alpha_pct)
    _set_shape_line(shp, border_hex, border_pt)
    return shp


def _add_rect(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    *,
    fill_hex: str,
    alpha_pct: int = 100,
    border_hex: str | None = None,
    border_pt: float = 0.0,
) -> Any:
    shp = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(left), Inches(top), Inches(width), Inches(height))
    _set_shape_fill(shp, fill_hex, alpha_pct=alpha_pct)
    _set_shape_line(shp, border_hex if border_pt > 0 else None, border_pt)
    return shp


def _add_card_with_soft_shadow(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    *,
    fill_hex: str,
    border_hex: str | None,
    border_pt: float = 0.65,
    shadow_hex: str = "#D5DCE6",
    radius: float = 0.035,
    alpha_pct: int = 100,
) -> Any:
    """纯原生轻阴影微圆角卡片（WPS / PowerPoint 一致呈现层次感）。"""
    _add_round_rect(
        slide, left + 0.03, top + 0.04, width, height,
        fill_hex=shadow_hex, alpha_pct=42, border_hex=None, radius=radius,
    )
    return _add_round_rect(
        slide, left, top, width, height,
        fill_hex=fill_hex, alpha_pct=alpha_pct, border_hex=border_hex, border_pt=border_pt, radius=radius,
    )


def _add_textbox(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str,
    *,
    font_size: int = 16,
    min_font_size: int | None = None,
    allow_truncate: bool = False,
    bold: bool = False,
    color_hex: str = "#0F172A",
    align: PP_ALIGN = PP_ALIGN.LEFT,
    valign: MSO_ANCHOR = MSO_ANCHOR.TOP,
    space_after_pt: float = 4.0,
    line_spacing: float = 1.25,
    field_label: str = "",
    overflow_warnings: list[str] | None = None,
    overflow_notes: list[str] | None = None,
) -> Any:
    raw_text = (text or "").strip()
    chosen_pt = font_size
    still_over = False
    if min_font_size is not None and raw_text:
        chosen_pt, still_over = fit_font_size(
            raw_text,
            width,
            height,
            base_pt=font_size,
            min_pt=min_font_size,
            line_spacing=line_spacing,
            space_after_pt=space_after_pt,
        )

    render_text = raw_text
    if still_over and raw_text:
        if allow_truncate:
            render_text, truncated = _truncate_text_to_fit(
                raw_text, width, height, chosen_pt, line_spacing=line_spacing, space_after_pt=space_after_pt
            )
            if truncated and overflow_notes is not None:
                prefix = f"【完整内容 - {field_label}】" if field_label else "【完整内容】"
                overflow_notes.append(f"{prefix}{raw_text}")
        else:
            msg = f"PPTX 文本框可能溢出（未截断保留原文）: {field_label or 'textbox'} pt={chosen_pt} len={len(raw_text)}"
            logger.warning(msg)
            if overflow_warnings is not None:
                overflow_warnings.append(msg)

    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = valign
    tf.margin_left = Inches(0.05)
    tf.margin_right = Inches(0.05)
    tf.margin_top = Inches(0.03)
    tf.margin_bottom = Inches(0.03)
    lines = [ln.strip() for ln in render_text.splitlines() if ln.strip()] or [""]
    for idx, ln in enumerate(lines):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.alignment = align
        p.space_after = Pt(space_after_pt)
        try:
            p.line_spacing = line_spacing
        except Exception:
            pass
        run = p.add_run()
        run.text = ln
        run.font.name = FONT_NAME
        run.font.size = Pt(chosen_pt)
        run.font.bold = bold
        run.font.color.rgb = _hex_to_rgb(color_hex)
    return tb


def _format_item_body(it: Any, *, bullet_prefix: str = "▪ ") -> tuple[str, str]:
    """提取 item 的 `(tag, body_text)`；优先使用结构化 `bullets`，兼容旧版 `desc`。"""
    if not isinstance(it, dict):
        return "", str(it or "").strip()
    tag = str(it.get("tag") or "").strip()
    raw_bullets = it.get("bullets")
    bullets = [str(b).strip().lstrip("•▪-—· ") for b in raw_bullets if str(b).strip()] if isinstance(raw_bullets, list) else []
    desc = str(it.get("desc") or "").strip()
    if bullets:
        lines = [f"{bullet_prefix}{b}" for b in bullets[:4]]
        if desc and len(bullets) < 2:
            lines.insert(0, desc)
        return tag, "\n".join(lines)
    return tag, desc


def _fit_image_to_aspect(
    src_path: Path,
    target_w: float,
    target_h: float,
    *,
    max_side: int = 1920,
    jpeg_quality: int = 88,
) -> Path:
    """将底图/配图按目标画幅居中 Cover 等比裁切并转存为高清 JPEG，防拉伸且控制 PPTX 体积。"""
    dst_ratio = max(target_w, 0.01) / max(target_h, 0.01)
    out_path = src_path.with_name(f"{src_path.stem}_fit_{int(round(dst_ratio * 100))}_{max_side}_q{jpeg_quality}.jpg")
    if out_path.is_file():
        return out_path
    with Image.open(src_path) as img:
        iw, ih = img.size
        src_ratio = iw / max(ih, 1)
        if abs(src_ratio - dst_ratio) / dst_ratio <= 0.02:
            cropped = img.copy()
        elif src_ratio > dst_ratio:
            new_w = max(1, int(round(ih * dst_ratio)))
            left = max(0, (iw - new_w) // 2)
            cropped = img.crop((left, 0, left + new_w, ih))
        else:
            new_h = max(1, int(round(iw / dst_ratio)))
            top = max(0, (ih - new_h) // 2)
            cropped = img.crop((0, top, iw, top + new_h))
        if max(cropped.size) > max_side:
            cropped.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if cropped.mode in ("RGBA", "LA") or (cropped.mode == "P" and "transparency" in cropped.info):
            rgba = cropped.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            out_img = bg
        elif cropped.mode != "RGB":
            out_img = cropped.convert("RGB")
        else:
            out_img = cropped
        out_img.save(out_path, format="JPEG", quality=jpeg_quality, optimize=True)
    return out_path


def _pick_item_accent(roles: dict[str, str], idx: int, use_secondary: bool) -> str:
    if use_secondary and idx % 2 == 1 and roles.get("secondary_accent_hex"):
        return roles["secondary_accent_hex"]
    return roles["accent_hex"]


def _extract_chapter_num(section_tag: str, slide_idx: int) -> str:
    m = re.search(r"(\d{1,2})", section_tag or "")
    if m:
        return f"{int(m.group(1)):02d}"
    return f"{slide_idx:02d}"


def _build_editable_poster_pptx_once(
    out_path: Path,
    *,
    bg_image_path: Path,
    spec: dict[str, Any],
    aspect_ratio: str = "3:4",
    palette_roles: dict[str, str] | None = None,
    layout_params: dict[str, Any] | None = None,
    image_max_side: int = 1920,
    image_jpeg_quality: int = 88,
    color_policy: str = "",
    enable_layout_probe: bool = True,
) -> Path:
    """生成单页原生可编辑海报 .pptx（支持 S3 裁切后版面感知探测 + 三档跨端兼容罩层，异常自动回退原固定版式）。"""
    roles = dict(palette_roles or resolve_palette_roles(None))
    lp = layout_params or {}
    w_in, h_in = POSTER_INCHES.get(aspect_ratio or "3:4", (9.0, 12.0))

    prs = Presentation()
    prs.slide_width = Inches(w_in)
    prs.slide_height = Inches(h_in)
    slide = prs.slides.add_slide(prs.slide_layouts[6])

    fit_bg = _fit_image_to_aspect(bg_image_path, w_in, h_in, max_side=image_max_side, jpeg_quality=image_jpeg_quality)
    slide.shapes.add_picture(str(fit_bg), Inches(0), Inches(0), width=Inches(w_in), height=Inches(h_in))

    # S3：在裁切后的最终底图 fit_bg 上执行 512px 版面感知探测（异常全量回退 v2.4.1 固定顶部卡片）
    overlay_tier = "card"
    chosen_preset = "top_header_bottom_footer"
    probe_title_hex = ""
    probe_body_hex = ""
    scrim_rgb = (15, 23, 42)
    dom_rgb = (128, 128, 128)
    zone_luma_mean = 128.0
    if enable_layout_probe:
        try:
            from .layout_probe import pick_adaptive_accent, select_poster_preset

            probe_res = select_poster_preset(fit_bg, aspect_ratio or "3:4")
            chosen_preset = str(probe_res.get("preset") or "top_header_bottom_footer")
            ov = probe_res.get("overlay") or {}
            overlay_tier = str(ov.get("tier") or "card")
            probe_title_hex = str(ov.get("title_hex") or "")
            probe_body_hex = str(ov.get("body_hex") or "")
            scrim_rgb = tuple(ov.get("scrim_rgb") or (15, 23, 42))
            p_zone = str(probe_res.get("primary_zone") or "top")
            zm = (probe_res.get("metrics") or {}).get(p_zone) or {}
            dom_rgb = tuple(zm.get("dominant_rgb") or (128, 128, 128))
            zone_luma_mean = float(zm.get("luma_mean", 128.0))
        except Exception:
            overlay_tier = "card"
            chosen_preset = "top_header_bottom_footer"

    margin = float(lp.get("margin_in", 0.65))
    card_alpha = int(lp.get("card_alpha_pct", 89))
    border_w = float(lp.get("border_width_pt", 0.75))
    card_bg = str(lp.get("card_bg_hex") or roles.get("card_hex") or "#FFFFFF")
    inner_w = w_in - margin * 2
    txt_w = inner_w - 0.50

    # P1-5：严格隔离实体卡片强调色与底图自适应强调色，防止暗底图把浅色写到白卡上导致对比度退化
    card_accent_hex = roles["accent_hex"]
    try:
        from .layout_probe import hex_to_rgb, wcag_contrast_ratio

        c_bg_rgb = hex_to_rgb(card_bg)
        c_ac_rgb = hex_to_rgb(card_accent_hex)
        if c_bg_rgb and c_ac_rgb and wcag_contrast_ratio(c_ac_rgb, c_bg_rgb) < 3.0:
            card_accent_hex = roles["title_hex"]
    except Exception:
        pass

    header_accent_hex = card_accent_hex
    if enable_layout_probe and overlay_tier in ("direct", "gradient"):
        try:
            from .layout_probe import pick_adaptive_accent

            header_accent_hex = pick_adaptive_accent(
                dom_rgb,
                zone_luma_mean,
                roles["accent_hex"],
                color_policy,
                bg_rgb_override=scrim_rgb if overlay_tier == "gradient" else None,
            )
        except Exception:
            header_accent_hex = card_accent_hex

    # P2-8：先确定版式盒宽 box_w，再按实际有效文本宽度 eff_txt_w 计算标题/副标题高度，防左/右栏长标题溢出
    box_x = margin
    box_w = inner_w
    box_y = margin
    scrim_dir = "top"
    if chosen_preset == "left_panel":
        box_w = max(4.0, w_in * 0.44 - margin)
        scrim_dir = "left"
    elif chosen_preset == "right_panel":
        box_w = max(4.0, w_in * 0.44 - margin)
        box_x = w_in - margin - box_w
        scrim_dir = "right"
    eff_txt_w = max(2.5, box_w - 0.50)

    eyebrow = str(spec.get("eyebrow") or "").strip()
    title = str(spec.get("title") or "海报主标题").strip()
    subtitle = str(spec.get("subtitle") or "").strip()

    is_side_panel = chosen_preset in ("left_panel", "right_panel")
    title_base_pt = 36 if len(title) <= 12 else (30 if len(title) <= 20 else 26)
    title_h = 1.25
    t_pt, t_over = fit_font_size(title, eff_txt_w, title_h, base_pt=title_base_pt, min_pt=22)
    if t_over:
        need_title_h = _estimated_height_pt(title, eff_txt_w, t_pt) / 72.0 + 0.22
        title_h = min(max(title_h, need_title_h), h_in * (0.30 if is_side_panel else 0.22))

    sub_h = 0.72 if subtitle else 0.0
    if subtitle:
        s_pt, s_over = fit_font_size(subtitle, eff_txt_w, sub_h, base_pt=16, min_pt=12)
        if s_over:
            need_sub_h = _estimated_height_pt(subtitle, eff_txt_w, s_pt) / 72.0 + 0.16
            sub_h = min(max(sub_h, need_sub_h), h_in * (0.16 if is_side_panel else 0.12))

    eyebrow_h = 0.44 if eyebrow else 0.0
    top_box_h = min(max(2.3, 0.42 + eyebrow_h + title_h + sub_h + 0.20), h_in * (0.52 if is_side_panel else 0.40))

    if chosen_preset == "bottom_hero_header":
        cand_y = h_in - margin - 1.95 - top_box_h - 0.20
        if cand_y > margin:
            box_y = cand_y
            scrim_dir = "bottom"

    if overlay_tier == "gradient":
        try:
            from .layout_probe import bake_gradient_scrim_png

            scrim_path = out_path.parent / f".scrim_{out_path.stem}_{scrim_dir}.png"
            bake_gradient_scrim_png(scrim_path, size=(900, 360), base_rgb=scrim_rgb, direction=scrim_dir, max_alpha=195)
            slide.shapes.add_picture(str(scrim_path), Inches(box_x), Inches(box_y), width=Inches(box_w), height=Inches(top_box_h))
        except Exception:
            _add_round_rect(
                slide, box_x, box_y, box_w, top_box_h,
                fill_hex=card_bg, alpha_pct=card_alpha, border_hex=roles["border_hex"], border_pt=border_w, radius=0.04,
            )
    elif overlay_tier == "card":
        _add_round_rect(
            slide, box_x, box_y, box_w, top_box_h,
            fill_hex=card_bg, alpha_pct=card_alpha, border_hex=roles["border_hex"], border_pt=border_w, radius=0.04,
        )
    eff_title_hex = probe_title_hex if (overlay_tier in ("direct", "gradient") and probe_title_hex) else roles["title_hex"]
    eff_body_hex = probe_body_hex if (overlay_tier in ("direct", "gradient") and probe_body_hex) else roles["body_hex"]
    accent_bar_w = min(1.8, box_w * 0.24)
    _add_rect(
        slide, box_x + (box_w - accent_bar_w) / 2, box_y + 0.12, accent_bar_w, 0.06,
        fill_hex=header_accent_hex,
    )

    warnings: list[str] = []
    notes_overflow: list[str] = []
    y_cur = box_y + 0.24
    if eyebrow:
        _add_textbox(
            slide, box_x + 0.25, y_cur, eff_txt_w, 0.40, eyebrow,
            font_size=14, min_font_size=11, bold=True, color_hex=header_accent_hex,
            align=PP_ALIGN.CENTER, field_label="poster_eyebrow", overflow_warnings=warnings,
        )
        y_cur += eyebrow_h

    _add_textbox(
        slide, box_x + 0.25, y_cur, eff_txt_w, title_h, title,
        font_size=title_base_pt, min_font_size=22, allow_truncate=False, bold=True,
        color_hex=eff_title_hex, align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE,
        field_label="poster_title", overflow_warnings=warnings,
    )
    if subtitle:
        _add_textbox(
            slide, box_x + 0.25, y_cur + title_h + 0.04, eff_txt_w, sub_h, subtitle,
            font_size=16, min_font_size=12, allow_truncate=False, bold=False,
            color_hex=eff_body_hex, align=PP_ALIGN.CENTER,
            field_label="poster_subtitle", overflow_warnings=warnings,
        )

    highlights = [str(x).strip() for x in (spec.get("highlights") or []) if str(x).strip()][:4]
    footer_lines = [str(x).strip() for x in (spec.get("footer_lines") or []) if str(x).strip()][:3]
    bot_h = 1.95 if (highlights or footer_lines) else 1.2
    bot_y = h_in - margin - bot_h

    _add_round_rect(
        slide, margin, bot_y, inner_w, bot_h,
        fill_hex=card_bg, alpha_pct=min(96, card_alpha + 2), border_hex=roles["border_hex"], border_pt=border_w, radius=0.04,
    )

    cur_y = bot_y + 0.18
    if highlights:
        _add_textbox(
            slide, margin + 0.25, cur_y, txt_w, 0.52, " · ".join(highlights),
            font_size=14, min_font_size=11, allow_truncate=True, bold=True,
            color_hex=card_accent_hex, align=PP_ALIGN.CENTER,
            field_label="poster_highlights", overflow_notes=notes_overflow,
        )
        cur_y += 0.54

    footer_text = "\n".join(footer_lines) if footer_lines else "诚邀莅临 · 敬请期待"
    _add_textbox(
        slide, margin + 0.25, cur_y, txt_w, max(0.55, bot_h - (cur_y - bot_y) - 0.14), footer_text,
        font_size=14, min_font_size=11, allow_truncate=False, bold=False,
        color_hex=roles["title_hex"], align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE,
        field_label="poster_footer", overflow_warnings=warnings,
    )

    if notes_overflow:
        slide.notes_slide.notes_text_frame.text = "\n".join(notes_overflow)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    _verify_pptx_readable(out_path, expected_slides=1)
    return out_path


def build_editable_poster_pptx(
    out_path: Path,
    *,
    bg_image_path: Path,
    spec: dict[str, Any],
    aspect_ratio: str = "3:4",
    palette_roles: dict[str, str] | None = None,
    layout_params: dict[str, Any] | None = None,
    color_policy: str = "",
    enable_layout_probe: bool = True,
) -> Path:
    """生成单页原生可编辑海报 .pptx（超 19.5MB 时自动降档重打包）。"""
    for max_side, quality in _PPTX_IMAGE_TIERS:
        _build_editable_poster_pptx_once(
            out_path,
            bg_image_path=bg_image_path,
            spec=spec,
            aspect_ratio=aspect_ratio,
            palette_roles=palette_roles,
            layout_params=layout_params,
            image_max_side=max_side,
            image_jpeg_quality=quality,
            color_policy=color_policy,
            enable_layout_probe=enable_layout_probe,
        )
        if out_path.stat().st_size <= PPTX_TARGET_MAX_BYTES:
            return out_path
    return out_path


def _paint_editorial_canvas(slide: Any, roles: dict[str, str], *, slide_idx: int) -> None:
    """绘制现代杂志感内页实体浅底与极克制原生几何氛围装饰（彻底废除白罩遮挡）。"""
    _add_rect(slide, 0, 0, 13.333, 7.5, fill_hex=roles["bg_hex"])
    # 极克制的角落柔色几何氛围块（不抢正文视线，打破单调白纸感）
    orb = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(10.65), Inches(-1.35), Inches(4.1), Inches(4.1))
    _set_shape_fill(orb, roles["accent_soft_hex"], alpha_pct=65)
    _set_shape_line(orb, None)
    if slide_idx % 2 == 0:
        orb2 = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(-1.2), Inches(5.35), Inches(3.2), Inches(3.2))
        _set_shape_fill(orb2, roles["watermark_hex"], alpha_pct=40)
        _set_shape_line(orb2, None)
    # 顶部贯穿双色细彩条
    _add_rect(slide, 0, 0, 9.60, 0.08, fill_hex=roles["cover_panel_hex"])
    _add_rect(slide, 9.60, 0, 2.35, 0.08, fill_hex=roles["accent_hex"])
    _add_rect(slide, 11.95, 0, 1.383, 0.08, fill_hex=roles["secondary_accent_hex"])


def _add_slide_header(
    slide: Any,
    *,
    section_tag: str,
    title: str,
    subtitle: str,
    roles: dict[str, str],
    slide_idx: int,
    margin_x: float = 0.68,
    overflow_warnings: list[str] | None = None,
) -> None:
    content_w = 13.333 - margin_x * 2
    # 右上角超大极淡章节水印数字
    chap = _extract_chapter_num(section_tag, slide_idx)
    _add_textbox(
        slide, 13.333 - margin_x - 1.85, 0.16, 1.85, 1.28, chap,
        font_size=60, bold=True, color_hex=roles["watermark_hex"],
        align=PP_ALIGN.RIGHT, valign=MSO_ANCHOR.TOP, space_after_pt=0.0, line_spacing=1.0,
    )

    if section_tag:
        tag_w = min(4.2, max(1.45, _line_width_em(section_tag) * 0.17 + 0.42))
        _add_round_rect(
            slide, margin_x, 0.36, tag_w, 0.30,
            fill_hex=roles["accent_soft_hex"], border_hex=None, radius=0.35,
        )
        _add_rect(slide, margin_x + 0.10, 0.44, 0.07, 0.14, fill_hex=roles["secondary_accent_hex"])
        _add_textbox(
            slide, margin_x + 0.21, 0.36, tag_w - 0.26, 0.30, section_tag,
            font_size=11, min_font_size=9, bold=True, color_hex=roles["title_hex"],
            valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0, field_label="section_tag",
        )

    title_w = content_w - 1.75
    _add_textbox(
        slide, margin_x, 0.72, title_w, 0.60, title,
        font_size=26, min_font_size=18, allow_truncate=False, bold=True,
        color_hex=roles["title_hex"], valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
        field_label="slide_title", overflow_warnings=overflow_warnings,
    )
    if subtitle:
        _add_textbox(
            slide, margin_x, 1.31, title_w, 0.40, subtitle,
            font_size=13, min_font_size=11, allow_truncate=False, bold=False,
            color_hex=roles["body_hex"], space_after_pt=0.0,
            field_label="slide_subtitle", overflow_warnings=overflow_warnings,
        )
    # 利落贯穿水平分割线（左端双色强调）
    line_y = 1.78
    _add_rect(slide, margin_x, line_y, content_w, 0.018, fill_hex=roles["border_hex"])
    _add_rect(slide, margin_x, line_y - 0.006, 1.05, 0.032, fill_hex=roles["accent_hex"])
    _add_rect(slide, margin_x + 1.12, line_y - 0.006, 0.42, 0.032, fill_hex=roles["secondary_accent_hex"])


def _add_slide_footer_bar(
    slide: Any,
    *,
    footer_text: str,
    slide_idx: int,
    total_slides: int,
    roles: dict[str, str],
    margin_x: float = 0.68,
    overflow_warnings: list[str] | None = None,
) -> None:
    ft = (footer_text or "").strip()
    bar_y = 6.62
    bar_h = 0.46
    if ft:
        bar_w = 13.333 - margin_x * 2 - 1.25
        _add_round_rect(
            slide, margin_x, bar_y, bar_w, bar_h,
            fill_hex=roles["card_hex"], border_hex=roles["border_hex"], border_pt=0.5, radius=0.08,
        )
        _add_rect(slide, margin_x, bar_y, 0.08, bar_h, fill_hex=roles["accent_hex"])
        _add_textbox(
            slide, margin_x + 0.18, bar_y + 0.04, bar_w - 0.28, bar_h - 0.08, ft,
            font_size=12, min_font_size=10, allow_truncate=False, bold=True,
            color_hex=roles["title_hex"], valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            field_label=f"slide{slide_idx+1}_footer", overflow_warnings=overflow_warnings,
        )
    # 精致页码角标
    _add_round_rect(
        slide, 13.333 - margin_x - 0.96, bar_y + 0.07, 0.96, 0.32,
        fill_hex=roles["cover_panel_hex"], border_hex=None, radius=0.35,
    )
    _add_textbox(
        slide, 13.333 - margin_x - 0.96, bar_y + 0.07, 0.96, 0.32,
        f"{slide_idx + 1:02d} / {total_slides:02d}",
        font_size=10, bold=True, color_hex="#FFFFFF",
        align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
    )


def _render_cover_slide(
    slide: Any,
    sdata: dict[str, Any],
    *,
    cover_bg_path: Path,
    roles: dict[str, str],
    use_sec: bool,
    warnings: list[str],
) -> None:
    """杂志级非对称封面：右侧 55% 完整露出高清大片，左侧深色主色面板承载大标题。"""
    slide.shapes.add_picture(str(cover_bg_path), Inches(0), Inches(0), width=Inches(13.333), height=Inches(7.5))

    panel_w = 5.95
    # 左侧深色主色面板（与右侧大片用双色细饰线利落切分，无硬边灰带）
    _add_rect(slide, 0, 0, panel_w, 7.5, fill_hex=roles["cover_panel_hex"], alpha_pct=94)
    # 面板右缘双色竖向细饰线
    _add_rect(slide, panel_w - 0.08, 0, 0.08, 4.95, fill_hex=roles["accent_hex"])
    _add_rect(
        slide, panel_w - 0.08, 4.95, 0.08, 2.55,
        fill_hex=roles["secondary_accent_hex"] if use_sec else roles["accent_hex"],
    )
    # 面板内极淡装饰角框
    _add_rect(slide, 0.68, 0.62, 0.50, 0.05, fill_hex=roles["accent_hex"])

    section_tag = str(sdata.get("section_tag") or "PRESENTATION").strip()
    title = str(sdata.get("title") or "商业演示文稿").strip()
    subtitle = str(sdata.get("subtitle") or "").strip()
    footer = str(sdata.get("footer") or "").strip()

    # 顶部胶囊标签
    tag_w = min(4.3, max(1.65, _line_width_em(section_tag) * 0.19 + 0.45))
    _add_round_rect(slide, 0.68, 1.25, tag_w, 0.38, fill_hex=roles["accent_hex"], border_hex=None, radius=0.35)
    tag_txt_color = "#111827" if _luminance(roles["accent_hex"]) > 0.42 else "#FFFFFF"
    _add_textbox(
        slide, 0.68, 1.25, tag_w, 0.38, section_tag,
        font_size=12, min_font_size=10, bold=True, color_hex=tag_txt_color,
        align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0, field_label="cover_tag",
    )

    # 主标题（左对齐大字，绝不截断）
    _add_textbox(
        slide, 0.68, 1.92, 4.78, 2.25, title,
        font_size=36, min_font_size=22, allow_truncate=False, bold=True,
        color_hex="#FFFFFF", align=PP_ALIGN.LEFT, valign=MSO_ANCHOR.MIDDLE,
        line_spacing=1.22, space_after_pt=6.0, field_label="cover_title", overflow_warnings=warnings,
    )

    # 双色短横线
    _add_rect(slide, 0.68, 4.30, 1.10, 0.065, fill_hex=roles["accent_hex"])
    if use_sec:
        _add_rect(slide, 1.88, 4.30, 0.52, 0.065, fill_hex=roles["secondary_accent_hex"])

    if subtitle:
        _add_textbox(
            slide, 0.68, 4.58, 4.78, 1.10, subtitle,
            font_size=16, min_font_size=12, allow_truncate=False, bold=False,
            color_hex="#DCE5F0", align=PP_ALIGN.LEFT, line_spacing=1.35,
            field_label="cover_subtitle", overflow_warnings=warnings,
        )

    # 底部细线与元信息（仅当 footer 非空时绘制分割线，避免空线）
    if footer:
        _add_rect(slide, 0.68, 6.26, 4.65, 0.016, fill_hex="#FFFFFF", alpha_pct=28)
        _add_textbox(
            slide, 0.68, 6.40, 4.78, 0.52, footer,
            font_size=12, min_font_size=10, allow_truncate=False, bold=False,
            color_hex="#B8C7D9", align=PP_ALIGN.LEFT, valign=MSO_ANCHOR.MIDDLE,
            field_label="cover_footer", overflow_warnings=warnings,
        )


def _render_closing_slide(
    slide: Any,
    sdata: dict[str, Any],
    *,
    cover_bg_path: Path,
    roles: dict[str, str],
    use_sec: bool,
    warnings: list[str],
    overflow_notes: list[str],
    slide_idx: int,
) -> None:
    """首尾呼应的封底致谢/行动召唤页。"""
    slide.shapes.add_picture(str(cover_bg_path), Inches(0), Inches(0), width=Inches(13.333), height=Inches(7.5))
    _add_rect(slide, 0, 0, 13.333, 7.5, fill_hex=roles["cover_panel_hex"], alpha_pct=78)
    _add_rect(slide, 0, 0, 13.333, 0.09, fill_hex=roles["accent_hex"])
    if use_sec:
        _add_rect(slide, 9.2, 0, 4.133, 0.09, fill_hex=roles["secondary_accent_hex"])

    title = str(sdata.get("title") or "感谢聆听 · 诚邀合作").strip()
    subtitle = str(sdata.get("subtitle") or "").strip()
    section_tag = str(sdata.get("section_tag") or "THANK YOU").strip()
    items = list(sdata.get("items") or [])

    _add_textbox(
        slide, 1.2, 1.55, 10.93, 0.42, section_tag,
        font_size=13, bold=True, color_hex=roles["accent_hex"], align=PP_ALIGN.CENTER,
    )
    _add_textbox(
        slide, 1.2, 2.02, 10.93, 1.25, title,
        font_size=38, min_font_size=24, allow_truncate=False, bold=True,
        color_hex="#FFFFFF", align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE,
        field_label="closing_title", overflow_warnings=warnings,
    )
    _add_rect(slide, 5.86, 3.40, 1.60, 0.06, fill_hex=roles["accent_hex"])
    if subtitle:
        _add_textbox(
            slide, 1.8, 3.62, 9.73, 0.65, subtitle,
            font_size=16, min_font_size=12, allow_truncate=False, color_hex="#DCE5F0", align=PP_ALIGN.CENTER,
            field_label="closing_subtitle", overflow_warnings=warnings,
        )

    body_lines: list[str] = []
    for it in items:
        if isinstance(it, dict):
            h = _clean_heading_text(str(it.get("heading") or ""))
            _, b = _format_item_body(it, bullet_prefix="")
            body_lines.append(f"{h}：{b}".strip("："))
        else:
            body_lines.append(str(it))
    if sdata.get("footer"):
        body_lines.append(str(sdata["footer"]))
    if body_lines:
        _add_round_rect(
            slide, 2.2, 4.50, 8.93, 1.55,
            fill_hex="#FFFFFF", alpha_pct=14, border_hex=roles["accent_hex"], border_pt=0.9, radius=0.06,
        )
        _add_textbox(
            slide, 2.55, 4.65, 8.23, 1.25, "\n".join(body_lines),
            font_size=15, min_font_size=11, allow_truncate=True, color_hex="#FFFFFF",
            align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE,
            field_label=f"P{slide_idx+1} 封底", overflow_notes=overflow_notes,
        )


def generate_gradient_fallback_cover(
    out_path: Path,
    palette_roles: dict[str, str] | None = None,
    *,
    size: tuple[int, int] = (1600, 900),
) -> Path:
    """纯 Pillow 生成与配色角色协调的线性渐变 + 极简几何饰线兜底封面（仅用于非安全/非配置类异常）。"""
    roles = palette_roles or resolve_palette_roles(None)
    w, h = size
    c_start = _hex_to_rgb(roles.get("cover_panel_hex") or "#1E293B")
    c_end = _hex_to_rgb(roles.get("accent_hex") or "#C9A227")
    # 混入深色调压稳渐变终点，避免过亮刺眼
    c_mid = (
        int(c_start[0] * 0.72 + c_end[0] * 0.28),
        int(c_start[1] * 0.72 + c_end[1] * 0.28),
        int(c_start[2] * 0.72 + c_end[2] * 0.28),
    )
    img = Image.new("RGB", (w, h), c_start)
    # 构造 1D 水平渐变条再 resize，耗时 < 2ms
    strip = Image.new("RGB", (w, 1))
    strip_px = [
        (
            int(c_start[0] + (c_mid[0] - c_start[0]) * (x / max(w - 1, 1))),
            int(c_start[1] + (c_mid[1] - c_start[1]) * (x / max(w - 1, 1))),
            int(c_start[2] + (c_mid[2] - c_start[2]) * (x / max(w - 1, 1))),
        )
        for x in range(w)
    ]
    strip.putdata(strip_px)
    img = strip.resize((w, h), Image.Resampling.BILINEAR)

    from PIL import ImageDraw

    draw = ImageDraw.Draw(img, "RGBA")
    acc_rgb = _hex_to_rgb(roles.get("accent_hex") or "#C9A227")
    sec_rgb = _hex_to_rgb(roles.get("secondary_accent_hex") or "#2D5A3D")
    draw.ellipse((int(w * 0.58), int(-h * 0.18), int(w * 1.08), int(h * 0.78)), fill=(*acc_rgb, 42))
    draw.ellipse((int(w * 0.68), int(h * 0.42), int(w * 1.12), int(h * 1.18)), fill=(*sec_rgb, 36))
    draw.rectangle((int(w * 0.56), int(h * 0.16), int(w * 0.92), int(h * 0.165)), fill=(*acc_rgb, 110))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def _render_slide_by_layout(
    slide: Any,
    sdata: dict[str, Any],
    *,
    bg_path: Path,
    feature_image_path: Path | None = None,
    roles: dict[str, str],
    slide_idx: int,
    total_slides: int,
    layout_params: dict[str, Any] | None = None,
    image_max_side: int = 1920,
    image_jpeg_quality: int = 88,
    cover_is_fallback: bool = False,
) -> tuple[list[str], list[str]]:
    lp = layout_params or {}
    margin_x = float(lp.get("margin_in", 0.68))
    content_w = 13.333 - margin_x * 2
    border_w = float(lp.get("border_width_pt", 0.70))
    use_sec = bool(lp.get("use_secondary_accent", True))
    use_dark_hero = bool(lp.get("use_dark_hero_card", True))

    layout = str(sdata.get("layout") or "bento_grid").strip()
    if layout == "split_image_text" and cover_is_fallback and not (feature_image_path and feature_image_path.is_file()):
        layout = "two_column_split" if len(list(sdata.get("items") or [])) <= 2 else "bento_grid"
    title = str(sdata.get("title") or f"第 {slide_idx + 1} 页").strip()
    subtitle = str(sdata.get("subtitle") or "").strip()
    section_tag = str(sdata.get("section_tag") or "").strip()
    footer = str(sdata.get("footer") or "").strip()
    items = list(sdata.get("items") or [])

    warnings: list[str] = []
    overflow_notes: list[str] = []

    if layout == "title_cover":
        _render_cover_slide(slide, sdata, cover_bg_path=bg_path, roles=roles, use_sec=use_sec, warnings=warnings)
        return warnings, overflow_notes

    if layout == "timeline_or_closing" and slide_idx == total_slides - 1 and len(items) <= 2:
        _render_closing_slide(
            slide, sdata, cover_bg_path=bg_path, roles=roles, use_sec=use_sec,
            warnings=warnings, overflow_notes=overflow_notes, slide_idx=slide_idx,
        )
        return warnings, overflow_notes

    # 现代杂志感实体浅底（彻底移除全屏白罩）
    _paint_editorial_canvas(slide, roles, slide_idx=slide_idx)
    _add_slide_header(
        slide, section_tag=section_tag, title=title, subtitle=subtitle, roles=roles,
        slide_idx=slide_idx, margin_x=margin_x, overflow_warnings=warnings,
    )

    body_top = 2.02
    body_h = 4.38  # 底部 6.40~7.50 留给精致页脚结论条与页码

    if layout == "split_image_text":
        # 若该页未分配独立配图，自动降级用封面大片裁切（保证永不空图）
        img_src = feature_image_path if (feature_image_path and feature_image_path.is_file()) else bg_path
        img_side = str(sdata.get("image_side") or "").strip().lower()
        img_on_left = (img_side == "left") if img_side in ("left", "right") else (slide_idx % 2 == 1)
        img_w = 5.38
        gap = 0.46
        txt_w = content_w - img_w - gap
        img_x = margin_x if img_on_left else (margin_x + txt_w + gap)
        txt_x = (margin_x + img_w + gap) if img_on_left else margin_x

        # 画册装帧式衬底与高清裁切配图
        _add_rect(slide, img_x + 0.10, body_top + 0.10, img_w, body_h - 0.10, fill_hex=roles["watermark_hex"], alpha_pct=85)
        fit_vis = _fit_image_to_aspect(
            img_src, img_w, body_h - 0.10, max_side=image_max_side, jpeg_quality=image_jpeg_quality
        )
        slide.shapes.add_picture(str(fit_vis), Inches(img_x), Inches(body_top), width=Inches(img_w), height=Inches(body_h - 0.10))
        _add_rect(slide, img_x, body_top, img_w, 0.065, fill_hex=roles["accent_hex"])
        caption = str(sdata.get("image_caption") or "").strip()
        if caption:
            cap_h = 0.42
            cap_y = body_top + body_h - 0.10 - cap_h
            _add_rect(slide, img_x, cap_y, img_w, cap_h, fill_hex=roles["cover_panel_hex"], alpha_pct=76)
            _add_rect(slide, img_x, cap_y, 0.07, cap_h, fill_hex=roles["secondary_accent_hex"])
            _add_textbox(
                slide, img_x + 0.16, cap_y + 0.04, img_w - 0.28, cap_h - 0.08, caption,
                font_size=11, min_font_size=9, bold=False, color_hex="#FFFFFF",
                valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )

        # 右侧/左侧：开放式杂志条目列表（数字徽章 + 业务标题 + 结构化 bullets + 细分割线，不套笨重白盒）
        shown = items[:3] if items else [{"heading": title, "desc": subtitle}]
        n_rows = len(shown)
        row_gap = 0.14 if n_rows >= 3 else 0.24
        row_h = (body_h - row_gap * max(n_rows - 1, 0)) / max(n_rows, 1)
        for i, it in enumerate(shown):
            ry = body_top + i * (row_h + row_gap)
            item_acc = _pick_item_accent(roles, i, use_sec)
            _add_round_rect(slide, txt_x, ry + 0.02, 0.44, 0.44, fill_hex=item_acc, border_hex=None, radius=0.18)
            _add_textbox(
                slide, txt_x, ry + 0.02, 0.44, 0.44, f"0{i + 1}",
                font_size=13, bold=True, color_hex="#FFFFFF",
                align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )
            heading = _clean_heading_text(str(it.get("heading", "") if isinstance(it, dict) else it))
            tag, body_txt = _format_item_body(it)
            h_w = txt_w - 0.62 - (1.28 if tag else 0.0)
            _add_textbox(
                slide, txt_x + 0.60, ry + 0.01, h_w, 0.42, heading,
                font_size=16, min_font_size=13, allow_truncate=False, bold=True,
                color_hex=roles["title_hex"], valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                field_label=f"slide{slide_idx+1}_split_h{i+1}", overflow_warnings=warnings,
            )
            if tag:
                _add_round_rect(
                    slide, txt_x + txt_w - 1.22, ry + 0.08, 1.22, 0.27,
                    fill_hex=roles["accent_soft_hex"], border_hex=item_acc, border_pt=0.5, radius=0.35,
                )
                _add_textbox(
                    slide, txt_x + txt_w - 1.22, ry + 0.08, 1.22, 0.27, tag[:7],
                    font_size=10, min_font_size=8, bold=True, color_hex=roles["title_hex"],
                    align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                )
            if body_txt:
                _add_textbox(
                    slide, txt_x + 0.60, ry + 0.44, txt_w - 0.60, max(0.60, row_h - 0.44), body_txt,
                    font_size=12, min_font_size=10, allow_truncate=True, color_hex=roles["body_hex"],
                    space_after_pt=2.5, line_spacing=1.20,
                    field_label=f"P{slide_idx+1} {heading}", overflow_notes=overflow_notes,
                )
            if i < n_rows - 1:
                _add_rect(slide, txt_x, ry + row_h + row_gap / 2, txt_w, 0.015, fill_hex=roles["border_hex"])

    elif layout == "metrics_big_numbers":
        n = max(1, min(len(items), 4))
        gap = 0.28
        card_w = (content_w - gap * (n - 1)) / n
        card_h = 4.18
        cy = body_top + 0.08
        for i, it in enumerate(items[:4]):
            x = margin_x + i * (card_w + gap)
            is_hero = use_dark_hero and i == 0 and n >= 2
            item_acc = _pick_item_accent(roles, i, use_sec)
            _add_card_with_soft_shadow(
                slide, x, cy, card_w, card_h,
                fill_hex=roles["cover_panel_hex"] if is_hero else roles["card_hex"],
                border_hex=None if is_hero else roles["border_hex"],
                border_pt=border_w,
                shadow_hex=roles["watermark_hex"],
            )
            _add_rect(slide, x, cy, card_w, 0.09, fill_hex=roles["accent_hex"] if is_hero else item_acc)

            num_val = str(it.get("metric") or it.get("heading") or "—") if isinstance(it, dict) else str(it)
            label = _clean_heading_text(str(it.get("label") or it.get("heading") or "") if isinstance(it, dict) else "")
            tag, body_txt = _format_item_body(it)
            if tag:
                _add_round_rect(
                    slide, x + 0.24, cy + 0.26, min(1.55, card_w - 0.48), 0.28,
                    fill_hex="#FFFFFF" if is_hero else roles["accent_soft_hex"],
                    alpha_pct=16 if is_hero else 100, border_hex=None, radius=0.35,
                )
                _add_textbox(
                    slide, x + 0.24, cy + 0.26, min(1.55, card_w - 0.48), 0.28, tag[:8],
                    font_size=10, bold=True,
                    color_hex=roles["accent_hex"] if is_hero else roles["title_hex"],
                    align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                )
            else:
                _add_textbox(
                    slide, x + 0.24, cy + 0.26, 0.7, 0.28, f"0{i + 1}",
                    font_size=11, bold=True, color_hex="#9FB3C8" if is_hero else roles["watermark_hex"],
                    space_after_pt=0.0,
                )

            _add_textbox(
                slide, x + 0.22, cy + 0.70, card_w - 0.44, 1.12, num_val,
                font_size=38, min_font_size=19, allow_truncate=False, bold=True,
                color_hex=roles["accent_hex"] if is_hero else item_acc,
                align=PP_ALIGN.LEFT, valign=MSO_ANCHOR.MIDDLE,
                field_label=f"slide{slide_idx+1}_metric{i+1}", overflow_warnings=warnings,
            )
            _add_textbox(
                slide, x + 0.24, cy + 1.84, card_w - 0.44, 0.46, label,
                font_size=16, min_font_size=12, allow_truncate=False, bold=True,
                color_hex="#FFFFFF" if is_hero else roles["title_hex"],
                align=PP_ALIGN.LEFT, field_label=f"slide{slide_idx+1}_label{i+1}", overflow_warnings=warnings,
            )

            # 原生迷你占比条（仅当模型给了真实数值 bar_pct 时按比例画，否则画精致短双色饰线）
            bar_x = x + 0.24
            bar_w = card_w - 0.48
            bar_y = cy + 2.38
            raw_pct = it.get("bar_pct") if isinstance(it, dict) else None
            pct_val: float | None = None
            if isinstance(raw_pct, (int, float)) and 0 < raw_pct <= 100:
                pct_val = float(raw_pct) / 100.0
            if pct_val is not None:
                _add_round_rect(
                    slide, bar_x, bar_y, bar_w, 0.09,
                    fill_hex="#FFFFFF" if is_hero else roles["bg_hex"],
                    alpha_pct=20 if is_hero else 100, border_hex=None, radius=0.4,
                )
                _add_round_rect(
                    slide, bar_x, bar_y, max(0.18, bar_w * pct_val), 0.09,
                    fill_hex=roles["accent_hex"] if is_hero else item_acc,
                    border_hex=None, radius=0.4,
                )
            else:
                _add_rect(
                    slide, bar_x, bar_y + 0.03, bar_w, 0.018,
                    fill_hex="#FFFFFF" if is_hero else roles["border_hex"],
                    alpha_pct=22 if is_hero else 100,
                )
                _add_rect(slide, bar_x, bar_y + 0.02, 0.72, 0.038, fill_hex=roles["accent_hex"] if is_hero else item_acc)

            if body_txt:
                _add_textbox(
                    slide, x + 0.24, cy + 2.60, card_w - 0.48, 1.38, body_txt,
                    font_size=12, min_font_size=11, allow_truncate=True,
                    color_hex="#D5E0EC" if is_hero else roles["body_hex"],
                    align=PP_ALIGN.LEFT, line_spacing=1.30,
                    field_label=f"P{slide_idx+1} {label or num_val}", overflow_notes=overflow_notes,
                )

    elif layout == "two_column_split":
        gap = 0.36
        col_w = (content_w - gap) / 2
        card_h = 4.24
        for i in range(2):
            it = items[i] if i < len(items) else {"heading": f"核心板块 {i + 1}", "desc": ""}
            x = margin_x + i * (col_w + gap)
            hdr_color = roles["cover_panel_hex"] if i == 0 else (
                roles["secondary_accent_hex"] if use_sec else roles["accent_hex"]
            )
            _add_card_with_soft_shadow(
                slide, x, body_top, col_w, card_h,
                fill_hex=roles["card_hex"], border_hex=roles["border_hex"], border_pt=border_w,
                shadow_hex=roles["watermark_hex"],
            )
            # 彩色实体顶栏标头（立刻拉开左右视觉对比）
            hdr_h = 0.84
            _add_rect(slide, x, body_top, col_w, hdr_h, fill_hex=hdr_color)
            _add_rect(slide, x, body_top + hdr_h, col_w, 0.055, fill_hex=roles["accent_hex"] if i == 0 else roles["cover_panel_hex"])

            heading = _clean_heading_text(str(it.get("heading", "") if isinstance(it, dict) else it))
            tag, body_txt = _format_item_body(it, bullet_prefix="▪ ")

            _add_textbox(
                slide, x + 0.28, body_top + 0.14, 0.65, 0.56, f"0{i + 1}",
                font_size=24, bold=True, color_hex="#FFFFFF", valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )
            _add_rect(slide, x + 0.92, body_top + 0.22, 0.02, 0.40, fill_hex="#FFFFFF", alpha_pct=45)
            h_w = col_w - 1.18 - (1.30 if tag else 0.0)
            _add_textbox(
                slide, x + 1.08, body_top + 0.14, h_w, 0.56, heading,
                font_size=18, min_font_size=13, allow_truncate=False, bold=True,
                color_hex="#FFFFFF", valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                field_label=f"slide{slide_idx+1}_col_h{i+1}", overflow_warnings=warnings,
            )
            if tag:
                _add_round_rect(
                    slide, x + col_w - 1.44, body_top + 0.27, 1.20, 0.30,
                    fill_hex="#FFFFFF", alpha_pct=22, border_hex=None, radius=0.35,
                )
                _add_textbox(
                    slide, x + col_w - 1.44, body_top + 0.27, 1.20, 0.30, tag[:7],
                    font_size=10, bold=True, color_hex="#FFFFFF",
                    align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                )

            _add_textbox(
                slide, x + 0.30, body_top + hdr_h + 0.26, col_w - 0.60, card_h - hdr_h - 0.44, body_txt,
                font_size=14, min_font_size=11, allow_truncate=True, color_hex=roles["body_hex"],
                space_after_pt=10.0, line_spacing=1.38,
                field_label=f"P{slide_idx+1} {heading}", overflow_notes=overflow_notes,
            )

    elif layout == "agenda_overview":
        n_items = max(1, min(len(items), 6))
        cols = 2 if n_items <= 4 else 3
        rows = (n_items + cols - 1) // max(cols, 1)
        gap = 0.26
        card_w = (content_w - gap * (cols - 1)) / max(cols, 1)
        card_h = min(2.04, (body_h - gap * max(rows - 1, 0)) / max(rows, 1))
        for i, it in enumerate(items[:6]):
            r, c = divmod(i, cols)
            x = margin_x + c * (card_w + gap)
            y = body_top + r * (card_h + gap)
            item_acc = _pick_item_accent(roles, i, use_sec)
            _add_card_with_soft_shadow(
                slide, x, y, card_w, card_h,
                fill_hex=roles["card_hex"], border_hex=roles["border_hex"], border_pt=border_w,
                shadow_hex=roles["watermark_hex"],
            )
            # 左侧彩色竖条 + 右上超大极淡序号水印
            _add_rect(slide, x, y, 0.10, card_h, fill_hex=item_acc)
            _add_textbox(
                slide, x + card_w - 0.98, y + 0.04, 0.84, 0.64, f"0{i + 1}",
                font_size=30, bold=True, color_hex=roles["watermark_hex"],
                align=PP_ALIGN.RIGHT, space_after_pt=0.0, line_spacing=1.0,
            )
            heading = _clean_heading_text(str(it.get("heading", "") if isinstance(it, dict) else it))
            tag, body_txt = _format_item_body(it)
            badge_txt = tag[:6] if tag else f"0{i + 1}"
            bw = min(1.05, max(0.56, _line_width_em(badge_txt) * 0.14 + 0.24))
            _add_round_rect(slide, x + 0.24, y + 0.18, bw, 0.28, fill_hex=item_acc, border_hex=None, radius=0.30)
            _add_textbox(
                slide, x + 0.24, y + 0.18, bw, 0.28, badge_txt,
                font_size=10, bold=True, color_hex="#FFFFFF",
                align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )
            _add_textbox(
                slide, x + 0.24 + bw + 0.12, y + 0.14, card_w - 0.24 - bw - 0.90, 0.38, heading,
                font_size=16, min_font_size=12, allow_truncate=False, bold=True, color_hex=roles["title_hex"],
                valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                field_label=f"slide{slide_idx+1}_agenda_h{i+1}", overflow_warnings=warnings,
            )
            if body_txt:
                _add_textbox(
                    slide, x + 0.24, y + 0.60, card_w - 0.42, max(0.52, card_h - 0.72), body_txt,
                    font_size=12, min_font_size=11, allow_truncate=True, color_hex=roles["body_hex"],
                    space_after_pt=3.5, line_spacing=1.28,
                    field_label=f"P{slide_idx+1} {heading}", overflow_notes=overflow_notes,
                )

    elif layout == "timeline_or_closing":
        n = max(1, min(len(items), 5))
        gap = 0.26
        card_w = (content_w - gap * (n - 1)) / n
        track_y = body_top + 0.44
        _add_rect(slide, margin_x + card_w * 0.25, track_y, content_w - card_w * 0.50, 0.055, fill_hex=roles["border_hex"])
        _add_rect(slide, margin_x + card_w * 0.25, track_y, (content_w - card_w * 0.50) * 0.65, 0.055, fill_hex=roles["accent_hex"])

        for i, it in enumerate(items[:5]):
            x = margin_x + i * (card_w + gap)
            is_last = (i == n - 1 and n >= 3)
            item_acc = roles["cover_panel_hex"] if is_last else _pick_item_accent(roles, i, use_sec)
            # 节点大圆标
            cx = x + card_w / 2 - 0.27
            badge = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(cx), Inches(track_y - 0.24), Inches(0.54), Inches(0.54))
            _set_shape_fill(badge, item_acc)
            _set_shape_line(badge, "#FFFFFF", 2.0)
            _add_textbox(
                slide, cx, track_y - 0.24, 0.54, 0.54, f"0{i + 1}",
                font_size=12, bold=True, color_hex="#FFFFFF",
                align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )
            # 节点间方向箭头（与轨道线中心像素对齐）
            if i < n - 1:
                arr = slide.shapes.add_shape(
                    MSO_SHAPE.RIGHT_ARROW, Inches(x + card_w + 0.04), Inches(track_y + 0.0275 - 0.09), Inches(gap - 0.08), Inches(0.18)
                )
                _set_shape_fill(arr, roles["accent_hex"], alpha_pct=92)
                _set_shape_line(arr, None)

            cy = body_top + 0.96
            ch = 3.32
            _add_card_with_soft_shadow(
                slide, x, cy, card_w, ch,
                fill_hex=roles["accent_soft_hex"] if is_last else roles["card_hex"],
                border_hex=item_acc if is_last else roles["border_hex"],
                border_pt=1.2 if is_last else border_w,
                shadow_hex=roles["watermark_hex"],
            )
            _add_rect(slide, x, cy, card_w, 0.08, fill_hex=item_acc)
            heading = _clean_heading_text(str(it.get("heading", "") if isinstance(it, dict) else it))
            tag, body_txt = _format_item_body(it)
            ty = cy + 0.20
            if tag:
                tw = min(card_w - 0.40, 1.35)
                _add_round_rect(slide, x + (card_w - tw) / 2, ty, tw, 0.26, fill_hex=item_acc, border_hex=None, radius=0.35)
                _add_textbox(
                    slide, x + (card_w - tw) / 2, ty, tw, 0.26, tag[:8],
                    font_size=9, bold=True, color_hex="#FFFFFF",
                    align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                )
                ty += 0.34
            _add_textbox(
                slide, x + 0.16, ty, card_w - 0.32, 0.54, heading,
                font_size=15, min_font_size=11, allow_truncate=False, bold=True,
                color_hex=roles["title_hex"], align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE,
                field_label=f"slide{slide_idx+1}_tl_h{i+1}", overflow_warnings=warnings,
            )
            _add_rect(slide, x + 0.28, ty + 0.56, card_w - 0.56, 0.016, fill_hex=roles["border_hex"])
            _add_textbox(
                slide, x + 0.18, ty + 0.68, card_w - 0.36, max(0.8, ch - (ty - cy) - 0.80), body_txt,
                font_size=12, min_font_size=11, allow_truncate=True, color_hex=roles["body_hex"],
                space_after_pt=5.0, line_spacing=1.30,
                field_label=f"P{slide_idx+1} {heading}", overflow_notes=overflow_notes,
            )

    else:
        # 现代非对称/双色 Bento 网格（如该页有配图且 items <= 3，左侧嵌入竖图 + 右侧要点卡）
        n = max(1, min(len(items), 4))
        cols = 2 if n in (2, 4) else n
        rows = (n + cols - 1) // cols
        gap = 0.26
        card_w = (content_w - gap * (cols - 1)) / cols
        card_h = (body_h - gap * max(rows - 1, 0)) / rows
        for i, it in enumerate(items[:4]):
            r, c = divmod(i, cols)
            x = margin_x + c * (card_w + gap)
            y = body_top + r * (card_h + gap)
            is_accent_card = (i == 0 and n >= 3 and use_dark_hero)
            item_acc = _pick_item_accent(roles, i, use_sec)
            _add_card_with_soft_shadow(
                slide, x, y, card_w, card_h,
                fill_hex=roles["cover_panel_hex"] if is_accent_card else roles["card_hex"],
                border_hex=None if is_accent_card else roles["border_hex"],
                border_pt=border_w, shadow_hex=roles["watermark_hex"],
            )
            _add_rect(slide, x, y, card_w, 0.08, fill_hex=roles["accent_hex"] if is_accent_card else item_acc)
            heading = _clean_heading_text(str(it.get("heading", "") if isinstance(it, dict) else it))
            tag, body_txt = _format_item_body(it)
            badge_txt = tag[:7] if tag else f"0{i + 1}"
            bw = min(1.25, max(0.56, _line_width_em(badge_txt) * 0.14 + 0.24))
            _add_round_rect(
                slide, x + 0.24, y + 0.20, bw, 0.28,
                fill_hex=roles["accent_hex"] if is_accent_card else roles["accent_soft_hex"],
                border_hex=None, radius=0.30,
            )
            _add_textbox(
                slide, x + 0.24, y + 0.20, bw, 0.28, badge_txt,
                font_size=10, bold=True,
                color_hex="#111827" if (is_accent_card and _luminance(roles["accent_hex"]) > 0.42) else ("#FFFFFF" if is_accent_card else roles["title_hex"]),
                align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
            )
            _add_textbox(
                slide, x + 0.24 + bw + 0.12, y + 0.15, card_w - bw - 0.56, 0.42, heading,
                font_size=16, min_font_size=12, allow_truncate=False, bold=True,
                color_hex="#FFFFFF" if is_accent_card else roles["title_hex"],
                valign=MSO_ANCHOR.MIDDLE, space_after_pt=0.0,
                field_label=f"slide{slide_idx+1}_bento_h{i+1}", overflow_warnings=warnings,
            )
            _add_textbox(
                slide, x + 0.24, y + 0.64, card_w - 0.48, max(0.55, card_h - 0.78), body_txt,
                font_size=12, min_font_size=11, allow_truncate=True,
                color_hex="#D5E0EC" if is_accent_card else roles["body_hex"],
                space_after_pt=4.0, line_spacing=1.30,
                field_label=f"P{slide_idx+1} {heading}", overflow_notes=overflow_notes,
            )

    _add_slide_footer_bar(
        slide, footer_text=footer, slide_idx=slide_idx, total_slides=total_slides,
        roles=roles, margin_x=margin_x, overflow_warnings=warnings,
    )
    return warnings, overflow_notes


def _build_editable_deck_pptx_once(
    out_path: Path,
    *,
    cover_bg_path: Path,
    content_bg_path: Path | None = None,
    deck_spec: dict[str, Any],
    palette_roles: dict[str, str] | None = None,
    layout_params: dict[str, Any] | None = None,
    slide_visuals: dict[str, Path] | None = None,
    image_max_side: int = 1920,
    image_jpeg_quality: int = 88,
    cover_is_fallback: bool = False,
) -> Path:
    """生成多页原生可编辑 PPTX（支持封面大片 + 内页真实配图 + 全内页 footer + 溢出原文进备注）。"""
    _ = content_bg_path  # 保留参数签名向后兼容；v2.2.0 内页改用实体杂志浅底避免白罩糊图
    roles = palette_roles or resolve_palette_roles(None)
    slides_data = list(deck_spec.get("slides") or [])
    if not slides_data:
        raise ValueError("deck_spec 缺少 slides 大纲数据")

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    total = len(slides_data)
    visuals_map = slide_visuals or {}

    fit_cover_bg = _fit_image_to_aspect(
        cover_bg_path, 13.333, 7.5, max_side=image_max_side, jpeg_quality=image_jpeg_quality
    )

    for idx, sdata in enumerate(slides_data):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        img_id = str(sdata.get("image_id") or "").strip()
        feat_path = visuals_map.get(img_id) if img_id else visuals_map.get(f"slide_{idx + 1}")
        _, overflow_notes = _render_slide_by_layout(
            slide,
            sdata,
            bg_path=fit_cover_bg,
            feature_image_path=feat_path,
            roles=roles,
            slide_idx=idx,
            total_slides=total,
            layout_params=layout_params,
            image_max_side=image_max_side,
            image_jpeg_quality=image_jpeg_quality,
            cover_is_fallback=cover_is_fallback,
        )
        notes_parts: list[str] = []
        raw_notes = str(sdata.get("speaker_notes") or "").strip()
        if raw_notes:
            notes_parts.append(raw_notes)
        if overflow_notes:
            notes_parts.extend(overflow_notes)
        if notes_parts:
            slide.notes_slide.notes_text_frame.text = "\n\n".join(notes_parts)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    _verify_pptx_readable(out_path, expected_slides=total)
    return out_path


def build_editable_deck_pptx(
    out_path: Path,
    *,
    cover_bg_path: Path,
    content_bg_path: Path | None = None,
    deck_spec: dict[str, Any],
    palette_roles: dict[str, str] | None = None,
    layout_params: dict[str, Any] | None = None,
    slide_visuals: dict[str, Path] | None = None,
    cover_is_fallback: bool = False,
) -> Path:
    """生成多页原生可编辑 PPTX（超 19.5MB 时自动降档重打包）。"""
    for max_side, quality in _PPTX_IMAGE_TIERS:
        _build_editable_deck_pptx_once(
            out_path,
            cover_bg_path=cover_bg_path,
            content_bg_path=content_bg_path,
            deck_spec=deck_spec,
            palette_roles=palette_roles,
            layout_params=layout_params,
            slide_visuals=slide_visuals,
            image_max_side=max_side,
            image_jpeg_quality=quality,
            cover_is_fallback=cover_is_fallback,
        )
        if out_path.stat().st_size <= PPTX_TARGET_MAX_BYTES:
            return out_path
    return out_path


def build_visual_fullbleed_deck_pptx(
    out_path: Path,
    *,
    slide_images: list[Path],
    speaker_notes: list[str] | None = None,
) -> Path:
    """整页视觉大片模式：将每张 16:9 高清图铺满一页打包为 .pptx（超 19.5MB 时自动降档重打包）。"""
    if not slide_images:
        raise ValueError("slide_images 不能为空")
    for max_side, quality in _PPTX_IMAGE_TIERS:
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)
        for idx, img_path in enumerate(slide_images):
            slide = prs.slides.add_slide(prs.slide_layouts[6])
            fit_slide = _fit_image_to_aspect(img_path, 13.333, 7.5, max_side=max_side, jpeg_quality=quality)
            slide.shapes.add_picture(str(fit_slide), Inches(0), Inches(0), width=Inches(13.333), height=Inches(7.5))
            if speaker_notes and idx < len(speaker_notes) and speaker_notes[idx]:
                slide.notes_slide.notes_text_frame.text = speaker_notes[idx]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prs.save(str(out_path))
        _verify_pptx_readable(out_path, expected_slides=len(slide_images), require_text=False)
        if out_path.stat().st_size <= PPTX_TARGET_MAX_BYTES:
            return out_path
    return out_path


def _verify_pptx_readable(path: Path, *, expected_slides: int, require_text: bool = True) -> None:
    prs = Presentation(str(path))
    if len(prs.slides) != expected_slides:
        raise RuntimeError(f"PPTX 页数校验失败：预期 {expected_slides} 页，实际 {len(prs.slides)} 页")
    if require_text:
        has_text = any(
            shape.has_text_frame and shape.text_frame.text.strip()
            for slide in prs.slides
            for shape in slide.shapes
        )
        if not has_text:
            raise RuntimeError("PPTX 校验失败：未检测到可编辑文本框内容")
