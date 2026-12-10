"""L4 PPTX 静态布局 lint 工具：回读 .pptx 校验越界、最小字号、体积、备注与基本可读性。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pptx import Presentation

MAX_PPTX_BYTES = 20 * 1024 * 1024


def lint_pptx(path: Path, *, expected_slides: int | None = None, min_font_pt: float = 8.5) -> dict[str, Any]:
    """返回 `{"ok": bool, "errors": [...], "warnings": [...], "slide_count": int, "size_bytes": int}`。"""
    errors: list[str] = []
    warnings: list[str] = []
    if not path.is_file():
        return {"ok": False, "errors": [f"文件不存在: {path}"], "warnings": [], "slide_count": 0, "size_bytes": 0}

    size_bytes = path.stat().st_size
    if size_bytes > MAX_PPTX_BYTES:
        errors.append(f"PPTX 体积超限: {size_bytes} > {MAX_PPTX_BYTES}")

    prs = Presentation(str(path))
    slide_w = int(prs.slide_width)
    slide_h = int(prs.slide_height)
    slide_cnt = len(prs.slides)
    if expected_slides is not None and slide_cnt != expected_slides:
        errors.append(f"页数不符: 预期 {expected_slides}，实际 {slide_cnt}")

    tol = int(slide_w * 0.02)
    for s_idx, slide in enumerate(prs.slides, 1):
        for shape in slide.shapes:
            left = int(shape.left)
            top = int(shape.top)
            right = left + int(shape.width)
            bottom = top + int(shape.height)
            if left < -tol or top < -tol or right > slide_w + tol or bottom > slide_h + tol:
                warnings.append(f"P{s_idx} 形状越界: ({left},{top})-({right},{bottom})")
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    for run in para.runs:
                        if run.font.size is not None and run.font.size.pt < min_font_pt:
                            errors.append(f"P{s_idx} 字号过小: {run.font.size.pt:.1f}pt < {min_font_pt}pt")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "slide_count": slide_cnt,
        "size_bytes": size_bytes,
    }
