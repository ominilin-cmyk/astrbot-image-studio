"""原生可编辑 PPTX 组装引擎（基于 python-pptx）。

支持：
1. build_editable_poster_pptx: 单页可编辑海报 .pptx（AI 无字主视觉底图 + 原生可编辑标题/案名/落款文本框）
2. build_editable_deck_pptx: 多页母版共享可编辑演示文稿 .pptx（6 种差异化版式 + 演讲者备注）
3. build_visual_fullbleed_deck_pptx: 整页视觉成图封装 .pptx（显式要求「整图版」时使用）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls
from pptx.util import Inches, Pt

FONT_NAME = "Microsoft YaHei"

POSTER_INCHES: dict[str, tuple[float, float]] = {
    "3:4": (9.0, 12.0),
    "9:16": (7.5, 13.333),
    "1:1": (10.0, 10.0),
    "4:3": (12.0, 9.0),
    "16:9": (13.333, 7.5),
}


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
    prefer_dark: bool = False,
) -> dict[str, str]:
    """从激活的 visual_prompt_kb 色板推导高对比色彩角色。"""
    bg = "#111827" if prefer_dark else "#FAF8F5"
    card = "#1F2937" if prefer_dark else "#FFFFFF"
    title = "#F8FAFC" if prefer_dark else "#0F172A"
    body = "#CBD5E1" if prefer_dark else "#334155"
    accent = "#D97706" if not prefer_dark else "#38BDF8"
    border = "#334155" if prefer_dark else "#E2E8F0"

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
                border = roles.get("border") or border
        else:
            hexes = list(first.get("preview_hexes") or [])
            if hexes:
                # 挑选最深或最浅作主标题/点缀，确保可读性
                sorted_by_lum = sorted(hexes, key=_luminance)
                if not prefer_dark:
                    title = sorted_by_lum[0] if _luminance(sorted_by_lum[0]) < 0.35 else title
                    accent = sorted_by_lum[len(sorted_by_lum) // 2]
                else:
                    accent = sorted_by_lum[-1]

    # 最终对比度兜底校验
    if _luminance(card) > 0.5 and _luminance(title) > 0.45:
        title = "#0F172A"
        body = "#334155"
    elif _luminance(card) <= 0.5 and _luminance(title) < 0.55:
        title = "#F8FAFC"
        body = "#CBD5E1"

    return {
        "bg_hex": bg,
        "card_hex": card,
        "title_hex": title,
        "body_hex": body,
        "accent_hex": accent,
        "border_hex": border,
    }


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


def _add_textbox(
    slide: Any,
    left: float,
    top: float,
    width: float,
    height: float,
    text: str,
    *,
    font_size: int = 16,
    bold: bool = False,
    color_hex: str = "#0F172A",
    align: PP_ALIGN = PP_ALIGN.LEFT,
    valign: MSO_ANCHOR = MSO_ANCHOR.TOP,
) -> Any:
    tb = slide.shapes.add_textbox(Inches(left), Inches(top), Inches(width), Inches(height))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = valign
    tf.margin_left = Inches(0.06)
    tf.margin_right = Inches(0.06)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()] or [""]
    for idx, ln in enumerate(lines):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.alignment = align
        p.space_after = Pt(4)
        run = p.add_run()
        run.text = ln
        run.font.name = FONT_NAME
        run.font.size = Pt(font_size)
        run.font.bold = bold
        run.font.color.rgb = _hex_to_rgb(color_hex)
    return tb


def _fit_image_to_aspect(src_path: Path, target_w: float, target_h: float) -> Path:
    """将底图按目标画幅居中 Cover 等比裁切，防止在 PPTX 中直接拉伸变形。"""
    dst_ratio = max(target_w, 0.01) / max(target_h, 0.01)
    out_path = src_path.with_name(f"{src_path.stem}_fit_{int(round(dst_ratio * 100))}.png")
    if out_path.is_file():
        return out_path
    with Image.open(src_path) as img:
        iw, ih = img.size
        src_ratio = iw / max(ih, 1)
        if abs(src_ratio - dst_ratio) / dst_ratio <= 0.02:
            return src_path
        if src_ratio > dst_ratio:
            new_w = max(1, int(round(ih * dst_ratio)))
            left = max(0, (iw - new_w) // 2)
            box = (left, 0, left + new_w, ih)
        else:
            new_h = max(1, int(round(iw / dst_ratio)))
            top = max(0, (ih - new_h) // 2)
            box = (0, top, iw, top + new_h)
        cropped = img.crop(box)
        if cropped.mode not in ("RGB", "RGBA"):
            cropped = cropped.convert("RGB")
        cropped.save(out_path, format="PNG")
    return out_path


def build_editable_poster_pptx(
    out_path: Path,
    *,
    bg_image_path: Path,
    spec: dict[str, Any],
    aspect_ratio: str = "3:4",
    palette_roles: dict[str, str] | None = None,
) -> Path:
    """生成单页原生可编辑海报 .pptx。"""
    roles = palette_roles or resolve_palette_roles(None)
    w_in, h_in = POSTER_INCHES.get(aspect_ratio or "3:4", (9.0, 12.0))

    prs = Presentation()
    prs.slide_width = Inches(w_in)
    prs.slide_height = Inches(h_in)
    slide = prs.slides.add_slide(prs.slide_layouts[6])

    # 1. 全幅无字主视觉底图（等比居中裁切铺满，不拉伸变形）
    fit_bg = _fit_image_to_aspect(bg_image_path, w_in, h_in)
    slide.shapes.add_picture(str(fit_bg), Inches(0), Inches(0), width=Inches(w_in), height=Inches(h_in))

    margin = 0.65
    inner_w = w_in - margin * 2

    # 2. 顶部信息承载区（半透明浅底卡片，保证文字零遮挡且可直接双击改案名）
    top_box_h = min(3.3, h_in * 0.30)
    top_card = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(margin),
        Inches(margin),
        Inches(inner_w),
        Inches(top_box_h),
    )
    _set_shape_fill(top_card, "#FFFFFF", alpha_pct=88)
    _set_shape_line(top_card, roles["border_hex"], 0.75)

    eyebrow = str(spec.get("eyebrow") or "").strip()
    title = str(spec.get("title") or "海报主标题").strip()
    subtitle = str(spec.get("subtitle") or "").strip()

    y_cur = margin + 0.22
    if eyebrow:
        _add_textbox(
            slide,
            margin + 0.25,
            y_cur,
            inner_w - 0.5,
            0.42,
            eyebrow,
            font_size=14,
            bold=True,
            color_hex=roles["accent_hex"],
            align=PP_ALIGN.CENTER,
        )
        y_cur += 0.45

    _add_textbox(
        slide,
        margin + 0.25,
        y_cur,
        inner_w - 0.5,
        1.25,
        title,
        font_size=36 if len(title) <= 12 else 28,
        bold=True,
        color_hex="#0F172A",
        align=PP_ALIGN.CENTER,
        valign=MSO_ANCHOR.MIDDLE,
    )
    if subtitle:
        _add_textbox(
            slide,
            margin + 0.25,
            y_cur + 1.25,
            inner_w - 0.5,
            0.7,
            subtitle,
            font_size=16,
            bold=False,
            color_hex="#334155",
            align=PP_ALIGN.CENTER,
        )

    # 3. 底部可编辑亮点与时间/地点/招商落款区
    highlights = [str(x).strip() for x in (spec.get("highlights") or []) if str(x).strip()][:4]
    footer_lines = [str(x).strip() for x in (spec.get("footer_lines") or []) if str(x).strip()][:3]
    bot_h = 1.9 if (highlights or footer_lines) else 1.2
    bot_y = h_in - margin - bot_h

    bot_card = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(margin),
        Inches(bot_y),
        Inches(inner_w),
        Inches(bot_h),
    )
    _set_shape_fill(bot_card, "#FFFFFF", alpha_pct=90)
    _set_shape_line(bot_card, roles["border_hex"], 0.75)

    cur_y = bot_y + 0.18
    if highlights:
        _add_textbox(
            slide,
            margin + 0.25,
            cur_y,
            inner_w - 0.5,
            0.5,
            " · ".join(highlights),
            font_size=14,
            bold=True,
            color_hex=roles["accent_hex"],
            align=PP_ALIGN.CENTER,
        )
        cur_y += 0.52

    footer_text = "\n".join(footer_lines) if footer_lines else "诚邀莅临 · 敬请期待"
    _add_textbox(
        slide,
        margin + 0.25,
        cur_y,
        inner_w - 0.5,
        bot_h - (cur_y - bot_y) - 0.15,
        footer_text,
        font_size=14,
        bold=False,
        color_hex="#1E293B",
        align=PP_ALIGN.CENTER,
        valign=MSO_ANCHOR.MIDDLE,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    _verify_pptx_readable(out_path, expected_slides=1)
    return out_path


def _add_slide_header(
    slide: Any,
    *,
    section_tag: str,
    title: str,
    subtitle: str,
    roles: dict[str, str],
) -> None:
    if section_tag:
        _add_textbox(
            slide,
            0.75,
            0.42,
            11.8,
            0.35,
            section_tag,
            font_size=12,
            bold=True,
            color_hex=roles["accent_hex"],
        )
    _add_textbox(
        slide,
        0.75,
        0.75,
        11.8,
        0.65,
        title,
        font_size=26,
        bold=True,
        color_hex=roles["title_hex"],
    )
    if subtitle:
        _add_textbox(
            slide,
            0.75,
            1.40,
            11.8,
            0.42,
            subtitle,
            font_size=14,
            bold=False,
            color_hex=roles["body_hex"],
        )


def _render_slide_by_layout(
    slide: Any,
    sdata: dict[str, Any],
    *,
    bg_path: Path,
    roles: dict[str, str],
    slide_idx: int,
    total_slides: int,
) -> None:
    layout = str(sdata.get("layout") or "bento_grid").strip()
    title = str(sdata.get("title") or f"第 {slide_idx + 1} 页").strip()
    subtitle = str(sdata.get("subtitle") or "").strip()
    section_tag = str(sdata.get("section_tag") or "").strip()
    items = list(sdata.get("items") or [])

    # 铺满母版无字底图
    slide.shapes.add_picture(str(bg_path), Inches(0), Inches(0), width=Inches(13.333), height=Inches(7.5))

    if layout == "title_cover":
        panel = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.85), Inches(1.45), Inches(11.63), Inches(4.6))
        _set_shape_fill(panel, roles["card_hex"], alpha_pct=90)
        _set_shape_line(panel, roles["border_hex"], 1.0)
        if section_tag:
            _add_textbox(slide, 1.35, 1.85, 10.6, 0.45, section_tag, font_size=15, bold=True, color_hex=roles["accent_hex"], align=PP_ALIGN.CENTER)
        _add_textbox(slide, 1.35, 2.45, 10.6, 1.5, title, font_size=38, bold=True, color_hex=roles["title_hex"], align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE)
        if subtitle:
            _add_textbox(slide, 1.55, 4.15, 10.2, 0.85, subtitle, font_size=18, bold=False, color_hex=roles["body_hex"], align=PP_ALIGN.CENTER)
        footer = str(sdata.get("footer") or "").strip()
        if footer:
            _add_textbox(slide, 1.55, 5.25, 10.2, 0.5, footer, font_size=14, bold=False, color_hex=roles["body_hex"], align=PP_ALIGN.CENTER)
        return

    # 内页半透明大底板保证对比度清晰
    backdrop = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.45), Inches(0.32), Inches(12.43), Inches(6.86))
    _set_shape_fill(backdrop, roles["bg_hex"], alpha_pct=88)
    _set_shape_line(backdrop, roles["border_hex"], 0.75)

    _add_slide_header(slide, section_tag=section_tag, title=title, subtitle=subtitle, roles=roles)

    if layout == "agenda_overview":
        cols = 2 if len(items) <= 4 else 3
        rows = (len(items) + cols - 1) // max(cols, 1)
        gap = 0.28
        card_w = (11.8 - gap * (cols - 1)) / max(cols, 1)
        card_h = min(2.1, (4.6 - gap * max(rows - 1, 0)) / max(rows, 1))
        for i, it in enumerate(items[:6]):
            r, c = divmod(i, cols)
            x = 0.75 + c * (card_w + gap)
            y = 2.05 + r * (card_h + gap)
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(card_w), Inches(card_h))
            _set_shape_fill(card, roles["card_hex"], alpha_pct=96)
            _set_shape_line(card, roles["border_hex"], 1.0)
            heading = it.get("heading", "") if isinstance(it, dict) else str(it)
            desc = it.get("desc", "") if isinstance(it, dict) else ""
            _add_textbox(slide, x + 0.18, y + 0.15, card_w - 0.36, 0.42, f"0{i + 1}  {heading}", font_size=16, bold=True, color_hex=roles["accent_hex"])
            if desc:
                _add_textbox(slide, x + 0.18, y + 0.62, card_w - 0.36, card_h - 0.75, desc, font_size=13, color_hex=roles["body_hex"])

    elif layout == "two_column_split":
        col_w = 5.7
        for i in range(2):
            it = items[i] if i < len(items) else {"heading": f"板块 {i + 1}", "desc": ""}
            x = 0.75 + i * (col_w + 0.4)
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(2.05), Inches(col_w), Inches(4.75))
            _set_shape_fill(card, roles["card_hex"], alpha_pct=96)
            _set_shape_line(card, roles["border_hex"], 1.0)
            bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(2.05), Inches(col_w), Inches(0.10))
            _set_shape_fill(bar, roles["accent_hex"])
            _set_shape_line(bar, None)
            heading = it.get("heading", "") if isinstance(it, dict) else str(it)
            desc = it.get("desc", "") if isinstance(it, dict) else ""
            _add_textbox(slide, x + 0.25, 2.30, col_w - 0.5, 0.55, heading, font_size=19, bold=True, color_hex=roles["title_hex"])
            _add_textbox(slide, x + 0.25, 2.95, col_w - 0.5, 3.65, desc, font_size=14, color_hex=roles["body_hex"])

    elif layout == "metrics_big_numbers":
        n = max(1, min(len(items), 4))
        gap = 0.3
        card_w = (11.8 - gap * (n - 1)) / n
        for i, it in enumerate(items[:4]):
            x = 0.75 + i * (card_w + gap)
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(2.15), Inches(card_w), Inches(3.85))
            _set_shape_fill(card, roles["card_hex"], alpha_pct=96)
            _set_shape_line(card, roles["border_hex"], 1.0)
            num_val = str(it.get("metric") or it.get("heading") or "—") if isinstance(it, dict) else str(it)
            label = str(it.get("label") or it.get("heading") or "") if isinstance(it, dict) else ""
            desc = str(it.get("desc") or "") if isinstance(it, dict) else ""
            _add_textbox(slide, x + 0.18, 2.45, card_w - 0.36, 1.25, num_val, font_size=36, bold=True, color_hex=roles["accent_hex"], align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE)
            _add_textbox(slide, x + 0.18, 3.80, card_w - 0.36, 0.55, label, font_size=16, bold=True, color_hex=roles["title_hex"], align=PP_ALIGN.CENTER)
            if desc:
                _add_textbox(slide, x + 0.18, 4.45, card_w - 0.36, 1.35, desc, font_size=13, color_hex=roles["body_hex"], align=PP_ALIGN.CENTER)
        takeaway = str(sdata.get("footer") or "").strip()
        if takeaway:
            _add_textbox(slide, 0.75, 6.25, 11.8, 0.5, takeaway, font_size=14, bold=True, color_hex=roles["title_hex"], align=PP_ALIGN.CENTER)

    elif layout == "timeline_or_closing":
        if slide_idx == total_slides - 1 and len(items) <= 2:
            # 封底致谢行动召唤页
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(1.4), Inches(2.2), Inches(10.53), Inches(3.9))
            _set_shape_fill(card, roles["card_hex"], alpha_pct=95)
            _set_shape_line(card, roles["accent_hex"], 1.5)
            body_lines = []
            for it in items:
                if isinstance(it, dict):
                    body_lines.append(f"{it.get('heading', '')}：{it.get('desc', '')}".strip("："))
                else:
                    body_lines.append(str(it))
            if sdata.get("footer"):
                body_lines.append(str(sdata["footer"]))
            _add_textbox(slide, 1.8, 2.6, 9.73, 3.1, "\n".join(body_lines) or "感谢聆听 · 诚邀合作", font_size=18, bold=False, color_hex=roles["title_hex"], align=PP_ALIGN.CENTER, valign=MSO_ANCHOR.MIDDLE)
        else:
            # 横向里程碑时间轴
            n = max(1, min(len(items), 5))
            gap = 0.24
            card_w = (11.8 - gap * (n - 1)) / n
            line_bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0.85), Inches(2.55), Inches(11.6), Inches(0.06))
            _set_shape_fill(line_bar, roles["accent_hex"])
            _set_shape_line(line_bar, None)
            for i, it in enumerate(items[:5]):
                x = 0.75 + i * (card_w + gap)
                badge = slide.shapes.add_shape(MSO_SHAPE.OVAL, Inches(x + card_w / 2 - 0.25), Inches(2.33), Inches(0.5), Inches(0.5))
                _set_shape_fill(badge, roles["accent_hex"])
                _set_shape_line(badge, None)
                card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(3.05), Inches(card_w), Inches(3.5))
                _set_shape_fill(card, roles["card_hex"], alpha_pct=96)
                _set_shape_line(card, roles["border_hex"], 1.0)
                heading = it.get("heading", "") if isinstance(it, dict) else str(it)
                desc = it.get("desc", "") if isinstance(it, dict) else ""
                _add_textbox(slide, x + 0.15, 3.25, card_w - 0.3, 0.55, heading, font_size=15, bold=True, color_hex=roles["title_hex"], align=PP_ALIGN.CENTER)
                _add_textbox(slide, x + 0.15, 3.88, card_w - 0.3, 2.5, desc, font_size=13, color_hex=roles["body_hex"])

    else:
        # 默认 bento_grid（2x2 或 3 列网格）
        n = max(1, min(len(items), 4))
        cols = 2 if n in (2, 4) else n
        rows = (n + cols - 1) // cols
        gap = 0.3
        card_w = (11.8 - gap * (cols - 1)) / cols
        card_h = (4.7 - gap * max(rows - 1, 0)) / rows
        for i, it in enumerate(items[:4]):
            r, c = divmod(i, cols)
            x = 0.75 + c * (card_w + gap)
            y = 2.05 + r * (card_h + gap)
            card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(card_w), Inches(card_h))
            _set_shape_fill(card, roles["card_hex"], alpha_pct=96)
            _set_shape_line(card, roles["border_hex"], 1.0)
            heading = it.get("heading", "") if isinstance(it, dict) else str(it)
            desc = it.get("desc", "") if isinstance(it, dict) else ""
            _add_textbox(slide, x + 0.22, y + 0.18, card_w - 0.44, 0.48, f"0{i + 1}  {heading}", font_size=17, bold=True, color_hex=roles["title_hex"])
            _add_textbox(slide, x + 0.22, y + 0.72, card_w - 0.44, card_h - 0.9, desc, font_size=13, color_hex=roles["body_hex"])

    # 页码角标
    _add_textbox(
        slide,
        11.8,
        6.82,
        0.95,
        0.32,
        f"{slide_idx + 1} / {total_slides}",
        font_size=10,
        color_hex=roles["body_hex"],
        align=PP_ALIGN.RIGHT,
    )


def build_editable_deck_pptx(
    out_path: Path,
    *,
    cover_bg_path: Path,
    content_bg_path: Path | None,
    deck_spec: dict[str, Any],
    palette_roles: dict[str, str] | None = None,
) -> Path:
    """生成多页母版共享原生可编辑 PPTX。"""
    roles = palette_roles or resolve_palette_roles(None)
    slides_data = list(deck_spec.get("slides") or [])
    if not slides_data:
        raise ValueError("deck_spec 缺少 slides 大纲数据")

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    total = len(slides_data)

    fit_cover_bg = _fit_image_to_aspect(cover_bg_path, 13.333, 7.5)
    fit_content_bg = _fit_image_to_aspect(content_bg_path, 13.333, 7.5) if content_bg_path else None

    for idx, sdata in enumerate(slides_data):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        use_cover = idx == 0 or (idx == total - 1 and sdata.get("layout") == "timeline_or_closing") or fit_content_bg is None
        bg_path = fit_cover_bg if use_cover else fit_content_bg
        _render_slide_by_layout(
            slide,
            sdata,
            bg_path=bg_path,
            roles=roles,
            slide_idx=idx,
            total_slides=total,
        )
        notes = str(sdata.get("speaker_notes") or "").strip()
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    _verify_pptx_readable(out_path, expected_slides=total)
    return out_path


def build_visual_fullbleed_deck_pptx(
    out_path: Path,
    *,
    slide_images: list[Path],
    speaker_notes: list[str] | None = None,
) -> Path:
    """整页视觉大片模式：将每张 16:9 高清图铺满一页打包为 .pptx。"""
    if not slide_images:
        raise ValueError("slide_images 不能为空")
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    for idx, img_path in enumerate(slide_images):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        fit_slide = _fit_image_to_aspect(img_path, 13.333, 7.5)
        slide.shapes.add_picture(str(fit_slide), Inches(0), Inches(0), width=Inches(13.333), height=Inches(7.5))
        if speaker_notes and idx < len(speaker_notes) and speaker_notes[idx]:
            slide.notes_slide.notes_text_frame.text = speaker_notes[idx]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    _verify_pptx_readable(out_path, expected_slides=len(slide_images), require_text=False)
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
