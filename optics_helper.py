"""自包含空间光学前后处理辅助模块（零外部路径耦合、仅依赖标准库 + Pillow）。

功能：
1. 前置手性硬算（mirror_reflection + 人物手部场景）：
   - 基于右手系反射矩阵 M = I - 2 n n^T（det(M) = -1）与三轴行列式 D = F · (T × P)
     严格计算平面镜/水平水面中手部的左右位置、大拇指朝向、露手背/掌心与三维手性，
     消除大模型口头推理把左手/右手或掌心/手背说反的风险。
2. 后置 Critic 局部 1:1 放大裁切：
   - 按 Critic 初审返回的归一化 ROI 框（最多 2 个），在本机裁切镜面/手部/接触面局部细节图
     （自动过滤全图大框与极小噪点框、外扩 8% 上下文；过小区域平滑放大至可读尺寸），
     供二轮放大复检使用。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from PIL import Image

Vec3 = tuple[float, float, float]

_DIR_MAP: dict[str, Vec3] = {
    "right": (1.0, 0.0, 0.0),
    "left": (-1.0, 0.0, 0.0),
    "up": (0.0, 1.0, 0.0),
    "down": (0.0, -1.0, 0.0),
    "camera": (0.0, 0.0, 1.0),
    "front": (0.0, 0.0, 1.0),
    "forward": (0.0, 0.0, 1.0),
    "mirror": (0.0, 0.0, -1.0),
    "back": (0.0, 0.0, -1.0),
    "away": (0.0, 0.0, -1.0),
}

_SURFACE_NORMALS: dict[str, tuple[Vec3, str]] = {
    "vertical_mirror": ((0.0, 0.0, 1.0), "竖直平面镜"),
    "mirror": ((0.0, 0.0, 1.0), "竖直平面镜"),
    "horizontal_water": ((0.0, 1.0, 0.0), "水平水面"),
    "water": ((0.0, 1.0, 0.0), "水平水面"),
}


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(v: Vec3) -> Vec3:
    length = math.sqrt(_dot(v, v))
    if length < 1e-9:
        return (0.0, 0.0, 0.0)
    return (v[0] / length, v[1] / length, v[2] / length)


def _reflect_vec(v: Vec3, n: Vec3) -> Vec3:
    d = _dot(v, n)
    return (v[0] - 2.0 * d * n[0], v[1] - 2.0 * d * n[1], v[2] - 2.0 * d * n[2])


def _det3(f: Vec3, t: Vec3, p: Vec3) -> float:
    """右手系手性判据 D = F · (T × P)：左手 > 0，右手 < 0。"""
    return _dot(f, _cross(t, p))


def _dir_zh(v: Vec3) -> str:
    u = _norm(v)
    items = [
        (u[0], "右", "左"),
        (u[1], "上", "下"),
        (u[2], "朝向镜头", "背离镜头朝向深处"),
    ]
    best = max(items, key=lambda x: abs(x[0]))
    if abs(best[0]) < 0.2:
        return "侧面"
    return best[1] if best[0] > 0 else best[2]


def _side_of_screen_zh(side_val: str, subject_facing: str, active_hand: str) -> str:
    s = (side_val or "").strip().lower()
    if s in ("left", "viewer_left"):
        return "画面左侧"
    if s in ("right", "viewer_right"):
        return "画面右侧"
    if s == "center":
        return "画面中央"
    # 按人物朝向推导默认屏幕左右侧
    if subject_facing == "camera":
        return "画面右侧" if active_hand == "left" else "画面左侧"
    return "画面左侧" if active_hand == "left" else "画面右侧"


def _sanitize_short_text(val: Any, max_len: int = 24) -> str:
    s = str(val or "").strip()
    s = re.sub(r"#[0-9A-Fa-f]{3,8}(?![0-9A-Fa-f])", "", s)
    s = re.sub(r"[\r\n\t]+", " ", s).strip()
    return s[:max_len]


def compute_mirror_handedness(raw_spec: Any) -> dict[str, Any] | None:
    """根据 Planner 返回的结构化 `optics_hand_check` 硬算镜面手性与正反面朝向。

    预期输入示例：
      {
        "surface": "vertical_mirror" | "horizontal_water",
        "subject_facing": "camera" | "mirror",
        "active_hand": "left" | "right" | "none",
        "screen_side": "left" | "right" | "center",
        "reach_dir": "right" | "left" | "up" | "down" | "camera" | "mirror",
        "palm_facing": "camera" | "mirror" | "left" | "right" | "up" | "down",
        "thumb_dir": "up" | "down" | "left" | "right" | "camera" | "mirror" | "auto",
        "held_object": "画笔"
      }
    无有效人手数据时返回 None（不注入任何内容）。
    """
    if not isinstance(raw_spec, dict):
        return None
    active = str(raw_spec.get("active_hand") or "").strip().lower()
    if active not in ("left", "right"):
        return None

    surf_key = str(raw_spec.get("surface") or "vertical_mirror").strip().lower()
    if surf_key not in _SURFACE_NORMALS:
        surf_key = "vertical_mirror"
    normal, surf_zh = _SURFACE_NORMALS[surf_key]

    facing = str(raw_spec.get("subject_facing") or "camera").strip().lower()
    if facing not in ("camera", "mirror"):
        facing = "camera"

    # 1. 腕 -> 指尖方向 F
    reach_key = str(raw_spec.get("reach_dir") or "").strip().lower()
    if reach_key in _DIR_MAP:
        f_vec = _DIR_MAP[reach_key]
    else:
        if facing == "camera":
            f_vec = (1.0, 0.0, 0.0) if active == "left" else (-1.0, 0.0, 0.0)
        else:
            f_vec = (-1.0, 0.0, 0.0) if active == "left" else (1.0, 0.0, 0.0)

    # 2. 掌心法线方向 P
    palm_key = str(raw_spec.get("palm_facing") or "").strip().lower()
    if palm_key in _DIR_MAP:
        p_vec = _DIR_MAP[palm_key]
    else:
        p_vec = (0.0, 0.0, 1.0) if facing == "camera" else (0.0, 0.0, -1.0)

    # 避免 F 与 P 共线导致无法解算 T
    if abs(_dot(_norm(f_vec), _norm(p_vec))) > 0.95:
        p_vec = (0.0, 0.0, 1.0) if abs(f_vec[2]) < 0.5 else (0.0, 1.0, 0.0)

    # 3. 依据真实手性（左手 D>0, 右手 D<0）正交解算大拇指方向 T
    #    D = F · (T × P) = T · (P × F)
    #    因此左手 T = norm(P × F)，右手 T = norm(F × P)
    expected_sign = 1.0 if active == "left" else -1.0
    t_solved = _norm(_cross(p_vec, f_vec) if expected_sign > 0 else _cross(f_vec, p_vec))

    thumb_key = str(raw_spec.get("thumb_dir") or "auto").strip().lower()
    thumb_corrected = False
    if thumb_key in _DIR_MAP:
        t_cand = _norm(_DIR_MAP[thumb_key])
        cand_det = _det3(f_vec, t_cand, p_vec)
        if cand_det * expected_sign > 0.2:
            t_vec = t_cand
        else:
            # Planner 填写的 thumb_dir 与 active_hand/palm_facing 物理矛盾，按真实手性纠正
            t_vec = t_solved
            thumb_corrected = True
    else:
        t_vec = t_solved

    real_det = _det3(f_vec, t_vec, p_vec)
    f_mir = _reflect_vec(f_vec, normal)
    t_mir = _reflect_vec(t_vec, normal)
    p_mir = _reflect_vec(p_vec, normal)
    mir_det = _det3(f_mir, t_mir, p_mir)

    real_hand_zh = "左手" if real_det > 0 else "右手"
    mir_hand_zh = "左手" if mir_det > 0 else "右手"

    # 判断现实与镜中朝向相机(+Z)的是掌心还是手背
    def _vis_side(pv: Vec3) -> str:
        pz = _norm(pv)[2]
        if pz > 0.25:
            return "掌心朝向镜头"
        if pz < -0.25:
            return "光滑手背朝向镜头（掌心背离镜头朝向深处）"
        return f"手掌侧面朝向镜头（掌心朝{_dir_zh(pv)}）"

    real_vis = _vis_side(p_vec)
    mir_vis = _vis_side(p_mir)
    screen_side_zh = _side_of_screen_zh(str(raw_spec.get("screen_side") or ""), facing, active)
    held_obj = _sanitize_short_text(raw_spec.get("held_object"))
    obj_phrase = f"握持「{held_obj}」的" if held_obj else ""

    if surf_key in ("vertical_mirror", "mirror"):
        axis_note = "前后翻转、左右同侧坐标不变"
        pose_label = "镜中背影" if facing == "camera" else "镜中正面虚像"
    else:
        axis_note = "上下翻转、左右同侧坐标不变"
        pose_label = "水中倒影"

    constraint_zh = (
        f"经几何硬算校验（{surf_zh}，{axis_note}）："
        f"现实中位于{screen_side_zh}、{obj_phrase}是人物的{real_hand_zh}"
        f"（{real_vis}，大拇指朝{_dir_zh(t_vec)}，指尖朝{_dir_zh(f_vec)}）；"
        f"{pose_label}中该手仍位于{screen_side_zh}同侧，"
        f"语义上映照现实{real_hand_zh}，三维几何形态为{mir_hand_zh}"
        f"（{mir_vis}，大拇指朝{_dir_zh(t_mir)}，指尖朝{_dir_zh(f_mir)}）。"
    )
    painter_constraint_zh = (
        f"手部与倒影视觉细节：现实中位于{screen_side_zh}、{obj_phrase}手表现为"
        f"{real_vis}，大拇指朝{_dir_zh(t_vec)}，指尖朝{_dir_zh(f_vec)}；"
        f"{pose_label}中对应的一只手保持在{screen_side_zh}同侧，"
        f"表现为{mir_vis}，大拇指朝{_dir_zh(t_mir)}，指尖朝{_dir_zh(f_mir)}。"
    )

    return {
        "surface": surf_key,
        "subject_facing": facing,
        "screen_side_zh": screen_side_zh,
        "held_object": held_obj,
        "real_hand": real_hand_zh,
        "real_det": round(real_det, 4),
        "real_thumb_dir_zh": _dir_zh(t_vec),
        "real_visible_side_zh": real_vis,
        "thumb_auto_corrected": thumb_corrected,
        "mirrored_hand_geometry": mir_hand_zh,
        "mirrored_det": round(mir_det, 4),
        "mirrored_thumb_dir_zh": _dir_zh(t_mir),
        "mirrored_visible_side_zh": mir_vis,
        "prompt_constraint_zh": constraint_zh,
        "painter_constraint_zh": painter_constraint_zh,
    }


def _to_pixel(val: Any, limit: int) -> int | None:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    px = f * limit if 0.0 <= f <= 1.0 else f
    return max(0, min(limit, int(round(px))))


def crop_inspect_rois(
    image_path: Path,
    raw_rois: Any,
    out_dir: Path,
    *,
    tag: str = "img",
    max_rois: int = 2,
    pad_ratio: float = 0.08,
    min_side_px: int = 384,
) -> list[dict[str, Any]]:
    """根据 Critic 初审输出的 `inspect_rois` 裁切 1:1 局部放大图供二轮复检。

    自动过滤覆盖全图过大（>65% 面积）或过小（<0.15% 面积 / <24px）的无效框。
    若裁切图单边小于 `min_side_px`，使用 LANCZOS 平滑放大以便 VLM 看清手指与镜内细节。
    """
    if not isinstance(raw_rois, list) or not raw_rois or not image_path.is_file():
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []

    with Image.open(image_path) as im:
        im.load()
        w, h = im.size
        if w < 64 or h < 64:
            return []
        total_area = float(w * h)

        for idx, item in enumerate(raw_rois):
            if len(results) >= max_rois:
                break
            if not isinstance(item, dict):
                continue
            box = item.get("box")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                continue
            x1 = _to_pixel(box[0], w)
            y1 = _to_pixel(box[1], h)
            x2 = _to_pixel(box[2], w)
            y2 = _to_pixel(box[3], h)
            if None in (x1, y1, x2, y2):
                continue
            assert x1 is not None and y1 is not None and x2 is not None and y2 is not None
            if x2 <= x1 or y2 <= y1:
                continue
            bw, bh = x2 - x1, y2 - y1
            if bw < 24 or bh < 24:
                continue
            area_frac = (bw * bh) / total_area
            if area_frac > 0.65 or area_frac < 0.0015:
                continue

            # 适度外扩上下文
            px = int(round(bw * pad_ratio))
            py = int(round(bh * pad_ratio))
            cx1 = max(0, x1 - px)
            cy1 = max(0, y1 - py)
            cx2 = min(w, x2 + px)
            cy2 = min(h, y2 + py)

            crop = im.crop((cx1, cy1, cx2, cy2))
            if crop.mode not in ("RGB", "RGBA"):
                crop = crop.convert("RGB")
            cw, ch = crop.size
            upscaled = False
            max_dim = max(cw, ch)
            if max_dim < min_side_px:
                scale = min_side_px / float(max_dim)
                crop = crop.resize(
                    (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                    Image.Resampling.LANCZOS,
                )
                upscaled = True

            raw_label = _sanitize_short_text(item.get("label") or f"roi_{idx + 1}", max_len=20)
            safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_label).strip("_") or f"roi_{idx + 1}"
            out_file = out_dir / f"zoom_{tag}_{len(results) + 1}_{safe_slug}.png"
            crop.save(out_file, format="PNG")
            results.append(
                {
                    "label": raw_label or safe_slug,
                    "box_norm": [
                        round(cx1 / w, 4),
                        round(cy1 / h, 4),
                        round(cx2 / w, 4),
                        round(cy2 / h, 4),
                    ],
                    "box_px": [cx1, cy1, cx2, cy2],
                    "crop_size_px": [cw, ch],
                    "saved_size_px": list(crop.size),
                    "upscaled": upscaled,
                    "path": out_file,
                }
            )
    return results
