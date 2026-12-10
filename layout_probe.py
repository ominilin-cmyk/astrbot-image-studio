"""纯 Pillow 版面感知文字层探测模块（0 Token，双轨强一致，必须在裁切后底图执行）。"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageStat


def _rel_luminance(rgb: tuple[int, int, int]) -> float:
    def _lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])


def wcag_contrast_ratio(rgb1: tuple[int, int, int], rgb2: tuple[int, int, int]) -> float:
    l1 = _rel_luminance(rgb1)
    l2 = _rel_luminance(rgb2)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def hex_to_rgb(hex_color: str) -> tuple[int, int, int] | None:
    h = (hex_color or "").strip().lstrip("#")
    if len(h) != 6:
        return None
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return None


def blend_rgb(
    fg: tuple[int, int, int],
    bg: tuple[int, int, int],
    alpha: float,
) -> tuple[int, int, int]:
    a = max(0.0, min(1.0, float(alpha)))
    return (
        int(round(fg[0] * a + bg[0] * (1.0 - a))),
        int(round(fg[1] * a + bg[1] * (1.0 - a))),
        int(round(fg[2] * a + bg[2] * (1.0 - a))),
    )


def probe_zones(
    fitted_bg_path: Path,
    zones: dict[str, tuple[float, float, float, float]],
    *,
    thumb_max_side: int = 512,
) -> dict[str, dict[str, Any]]:
    """在 512px 缩略图上对每个归一化区域计算明度分位数、标准差、边缘繁忙度与主色。"""
    with Image.open(fitted_bg_path) as im:
        rgb = im.convert("RGB")
        rgb.thumbnail((thumb_max_side, thumb_max_side), Image.Resampling.BILINEAR)
        w, h = rgb.size
        gray = rgb.convert("L")
        edges = gray.filter(ImageFilter.FIND_EDGES)

        out: dict[str, dict[str, Any]] = {}
        for name, (x1, y1, x2, y2) in zones.items():
            px1 = max(0, min(w - 1, int(round(x1 * w))))
            py1 = max(0, min(h - 1, int(round(y1 * h))))
            px2 = max(px1 + 1, min(w, int(round(x2 * w))))
            py2 = max(py1 + 1, min(h, int(round(y2 * h))))

            g_crop = gray.crop((px1, py1, px2, py2))
            e_crop = edges.crop((px1, py1, px2, py2))
            c_crop = rgb.crop((px1, py1, px2, py2))

            raw_g = g_crop.get_flattened_data() if hasattr(g_crop, "get_flattened_data") else g_crop.getdata()
            g_vals = sorted(raw_g)
            n = len(g_vals) or 1
            p10 = float(g_vals[int(0.10 * (n - 1))])
            p90 = float(g_vals[int(0.90 * (n - 1))])
            g_stat = ImageStat.Stat(g_crop)
            e_stat = ImageStat.Stat(e_crop)
            luma_mean = float(g_stat.mean[0])
            luma_std = float(g_stat.stddev[0])
            edge_density = min(1.0, float(e_stat.mean[0]) / 255.0)

            # 轻量量化取主色
            quant = c_crop.resize((32, 32), Image.Resampling.BILINEAR).quantize(colors=4).convert("RGB")
            colors = quant.getcolors(maxcolors=16) or [(1, (128, 128, 128))]
            colors.sort(key=lambda t: t[0], reverse=True)
            dom_rgb = tuple(int(v) for v in colors[0][1][:3])

            out[name] = {
                "luma_mean": round(luma_mean, 2),
                "luma_p10": round(p10, 2),
                "luma_p90": round(p90, 2),
                "luma_std": round(luma_std, 2),
                "edge_density": round(edge_density, 4),
                "dominant_rgb": dom_rgb,
            }
        return out


def choose_overlay_tier(zone_metrics: dict[str, Any]) -> dict[str, Any]:
    """三档跨端兼容罩层决策：direct（双向 WCAG≥4.5）/ gradient（PNG 渐变遮罩）/ card（89% 实体卡片）。"""
    ed = float(zone_metrics.get("edge_density", 0.2))
    std = float(zone_metrics.get("luma_std", 40.0))
    p10 = int(round(float(zone_metrics.get("luma_p10", 128.0))))
    p90 = int(round(float(zone_metrics.get("luma_p90", 128.0))))
    mean = float(zone_metrics.get("luma_mean", 128.0))

    dark_ink = (20, 24, 31)     # #14181F
    light_ink = (255, 255, 255) # #FFFFFF

    if ed < 0.08 and std < 28.0:
        cand_ink = dark_ink if mean >= 135.0 else light_ink
        worst_cr = min(
            wcag_contrast_ratio(cand_ink, (p10, p10, p10)),
            wcag_contrast_ratio(cand_ink, (p90, p90, p90)),
        )
        if worst_cr >= 4.5:
            return {
                "tier": "direct",
                "title_hex": "#14181F" if cand_ink == dark_ink else "#FFFFFF",
                "body_hex": "#334155" if cand_ink == dark_ink else "#E2E8F0",
                "scrim_rgb": (255, 255, 255) if cand_ink == dark_ink else (15, 23, 42),
            }

    if ed < 0.16:
        use_dark_scrim = mean < 155.0
        scrim_rgb = (15, 23, 42) if use_dark_scrim else (250, 250, 250)
        cand_ink = light_ink if use_dark_scrim else dark_ink
        # 校验渐变尾部最低托底透明度（95/255）叠加底图极端明度后仍满足 WCAG >= 4.5，不达标则降级为 card 档
        tail_alpha = 95.0 / 255.0
        worst_grad_cr = min(
            wcag_contrast_ratio(cand_ink, blend_rgb(scrim_rgb, (p10, p10, p10), tail_alpha)),
            wcag_contrast_ratio(cand_ink, blend_rgb(scrim_rgb, (p90, p90, p90), tail_alpha)),
        )
        if worst_grad_cr >= 4.5:
            return {
                "tier": "gradient",
                "title_hex": "#FFFFFF" if use_dark_scrim else "#14181F",
                "body_hex": "#E2E8F0" if use_dark_scrim else "#334155",
                "scrim_rgb": scrim_rgb,
            }

    return {
        "tier": "card",
        "title_hex": "",
        "body_hex": "",
        "scrim_rgb": (255, 255, 255),
    }


def select_poster_preset(
    fitted_bg_path: Path,
    aspect_ratio: str = "3:4",
    *,
    hysteresis: float = 0.15,
) -> dict[str, Any]:
    """根据裁切后底图各区繁忙度选择成套单页海报版式，带 15% 滞回门槛防抖动。"""
    is_landscape = aspect_ratio in ("16:9", "4:3")
    if is_landscape:
        zones = {
            "top": (0.06, 0.05, 0.94, 0.36),
            "left": (0.04, 0.06, 0.44, 0.94),
            "right": (0.56, 0.06, 0.96, 0.94),
        }
        metrics = probe_zones(fitted_bg_path, zones)
        default_key = "top"
        default_preset = "top_bottom_band"
        candidates = [
            ("top_bottom_band", "top", metrics["top"]["edge_density"]),
            ("left_panel", "left", metrics["left"]["edge_density"]),
            ("right_panel", "right", metrics["right"]["edge_density"]),
        ]
    else:
        zones = {
            "top": (0.06, 0.05, 0.94, 0.35),
            "bottom": (0.06, 0.62, 0.94, 0.95),
        }
        metrics = probe_zones(fitted_bg_path, zones)
        default_key = "top"
        default_preset = "top_header_bottom_footer"
        candidates = [
            ("top_header_bottom_footer", "top", metrics["top"]["edge_density"]),
            ("bottom_hero_header", "bottom", metrics["bottom"]["edge_density"]),
        ]

    default_score = metrics[default_key]["edge_density"]
    best_preset, best_zone_key, best_score = min(candidates, key=lambda x: x[2])
    if best_preset != default_preset and best_score > default_score * (1.0 - hysteresis):
        chosen_preset, chosen_zone_key = default_preset, default_key
    else:
        chosen_preset, chosen_zone_key = best_preset, best_zone_key

    overlay = choose_overlay_tier(metrics[chosen_zone_key])
    return {
        "preset": chosen_preset,
        "primary_zone": chosen_zone_key,
        "overlay": overlay,
        "metrics": metrics,
    }


def bake_gradient_scrim_png(
    out_path: Path,
    *,
    size: tuple[int, int] = (900, 360),
    base_rgb: tuple[int, int, int] = (15, 23, 42),
    direction: str = "top",
    max_alpha: int = 195,
) -> Path:
    """用 Pillow 预烘焙轻量局部 RGBA 线性渐变透明 PNG（严禁走 JPEG 压缩，保留透明通道）。"""
    w, h = size
    r, g, b = base_rgb
    min_alpha = max(80, int(round(max_alpha * 0.45)))
    span = max(0, max_alpha - min_alpha)
    if direction in ("top", "bottom"):
        strip = Image.new("RGBA", (1, h))
        px = []
        for y in range(h):
            t = y / max(h - 1, 1)
            alpha_f = (1.0 - t) ** 1.35 if direction == "top" else (t ** 1.35)
            px.append((r, g, b, int(round(min_alpha + span * alpha_f))))
        strip.putdata(px)
        img = strip.resize((w, h), Image.Resampling.BILINEAR)
    else:
        strip = Image.new("RGBA", (w, 1))
        px = []
        for x in range(w):
            t = x / max(w - 1, 1)
            alpha_f = (1.0 - t) ** 1.35 if direction == "left" else (t ** 1.35)
            px.append((r, g, b, int(round(min_alpha + span * alpha_f))))
        strip.putdata(px)
        img = strip.resize((w, h), Image.Resampling.BILINEAR)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def pick_adaptive_accent(
    dominant_rgb: tuple[int, int, int],
    bg_luma_mean: float,
    fallback_hex: str,
    color_policy: str = "",
    *,
    bg_rgb_override: tuple[int, int, int] | None = None,
) -> str:
    """底图主色自适应强调色（严格避让用户显式色与品牌色策略，且对比度 ≥ 3.0）。"""
    if color_policy in ("user_explicit_color_or_lighting_wins", "user_explicit_brand_palette_wins"):
        return fallback_hex
    r, g, b = dominant_rgb
    mx, mn = max(r, g, b), min(r, g, b)
    sat = (mx - mn) / max(mx, 1)
    if sat < 0.25:
        return fallback_hex
    if bg_rgb_override is not None:
        bg_ref = bg_rgb_override
    else:
        bg_ref = (250, 250, 250) if bg_luma_mean >= 135.0 else (20, 24, 31)
    if wcag_contrast_ratio(dominant_rgb, bg_ref) < 3.0:
        return fallback_hex
    return f"#{r:02X}{g:02X}{b:02X}"
