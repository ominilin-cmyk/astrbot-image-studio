"""A1「续改不重画」核心辅助模块（双轨强一致）：manifest 持久化、安全校验、确定性改字映射与 ParsedIntent 重建。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .intent import ParsedIntent
from .planner_rules import SAFETY_POLICY_CLAUSE

JOB_DIR_NAME_RE = re.compile(r"^job_\w+$")
_LABEL_ALT = r"(?:主标题|标题|副标题|眉标|亮点|落款|结论)"
EDIT_KV_RE = re.compile(
    rf"(?:^|[\s,，;；]+)(?:P(\d{{1,2}})\s*)?({_LABEL_ALT})\s*[=＝:：]\s*"
    rf"((?:(?!(?:[\s,，;；]+(?:P\d{{1,2}}\s*)?{_LABEL_ALT}\s*[=＝:：])|[,，;；\n]).)+)"
)


def write_resume_manifest(job_dir: Path, payload: dict[str, Any]) -> Path:
    data = dict(payload)
    data.setdefault("schema_version", 1)
    out = job_dir / "resume_manifest.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def _safe_resolve_under(job_dir: Path, rel_name: str) -> Path | None:
    name = (rel_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    root = job_dir.resolve()
    cand = (root / name).resolve()
    try:
        cand.relative_to(root)
    except ValueError:
        return None
    return cand if cand.is_file() else None


def load_resume_manifest(jobs_root: Path, job_dir_name: str) -> tuple[Path, dict[str, Any]] | None:
    """安全加载历史任务 manifest；严格校验目录名与相对路径防穿越，缺失返回 None。"""
    if not JOB_DIR_NAME_RE.fullmatch((job_dir_name or "").strip()):
        return None
    root = jobs_root.resolve()
    job_dir = (root / job_dir_name).resolve()
    try:
        job_dir.relative_to(root)
    except ValueError:
        return None
    mf_path = job_dir / "resume_manifest.json"
    if not mf_path.is_file():
        return None
    try:
        data = json.loads(mf_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
    except Exception:
        return None
    return job_dir, data


def resolve_manifest_file(job_dir: Path, manifest: dict[str, Any], key: str) -> Path | None:
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    return _safe_resolve_under(job_dir, str(files.get(key) or ""))


def resolve_manifest_ref_files(job_dir: Path, manifest: dict[str, Any]) -> tuple[list[Path], bool]:
    """返回 `(existing_paths, missing_any)`；若原任务带参考图但部分已丢失，missing_any=True。"""
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    raw_refs = files.get("ref_files")
    if not isinstance(raw_refs, list) or not raw_refs:
        return [], False
    out: list[Path] = []
    missing = False
    for r in raw_refs:
        p = _safe_resolve_under(job_dir, str(r or ""))
        if p is None:
            missing = True
        else:
            out.append(p)
    return out, missing


def parse_deterministic_text_edits(edit_text: str, render_track: str) -> dict[str, Any] | None:
    """解析确定性键值改字语法（如 `标题=秋季音乐节 副标题=周六见` 或 `P2 标题=核心指标`）。"""
    matches = list(EDIT_KV_RE.finditer((edit_text or "").strip()))
    if not matches:
        return None
    patch: dict[str, Any] = {}
    slide_patches: dict[int, dict[str, Any]] = {}
    last_p_idx = 0
    for m in matches:
        page_str, label, val = m.group(1), m.group(2), m.group(3).strip()
        if not val:
            continue
        if render_track == "editable_poster_pptx":
            if label in ("主标题", "标题"):
                patch["title"] = val[:16]
            elif label == "副标题":
                patch["subtitle"] = val[:28]
            elif label == "眉标":
                patch["eyebrow"] = val[:20]
            elif label == "亮点":
                patch["highlights"] = [x.strip()[:14] for x in re.split(r"[/|、]", val) if x.strip()][:4]
            elif label == "落款":
                patch["footer_lines"] = [x.strip()[:36] for x in re.split(r"[/|；;]", val) if x.strip()][:3]
        elif render_track == "editable_pptx":
            if page_str:
                p_idx = max(0, int(page_str) - 1)
                last_p_idx = p_idx
            else:
                p_idx = last_p_idx
            sp = slide_patches.setdefault(p_idx, {})
            if label in ("主标题", "标题"):
                sp["title"] = val[:16]
            elif label == "副标题":
                sp["subtitle"] = val[:28]
            elif label == "结论":
                sp["footer"] = val[:28]
    if render_track == "editable_pptx" and slide_patches:
        patch["slides"] = slide_patches
    return patch or None


def has_effective_text_patch(patch: Any, render_track: str, spec: dict[str, Any]) -> bool:
    """校验补丁是否为 dict 且至少包含一个非空白名单有效字段。"""
    if not isinstance(patch, dict) or not patch:
        return False
    if render_track == "editable_poster_pptx":
        for k in ("eyebrow", "title", "subtitle"):
            if isinstance(patch.get(k), str) and patch[k].strip():
                return True
        for lk in ("highlights", "footer_lines"):
            v = patch.get(lk)
            if isinstance(v, list) and any(str(x).strip() for x in v):
                return True
        return False
    if render_track == "editable_pptx":
        slides = spec.get("slides") if isinstance(spec.get("slides"), list) else []
        sp_map = patch.get("slides") if isinstance(patch.get("slides"), dict) else {}
        for k_idx, sp in sp_map.items():
            try:
                idx = int(k_idx)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(slides) and isinstance(sp, dict):
                for fk in ("title", "subtitle", "footer"):
                    if isinstance(sp.get(fk), str) and sp[fk].strip():
                        return True
        return False
    return False


def apply_text_patch(spec: dict[str, Any], render_track: str, patch: dict[str, Any]) -> dict[str, Any]:
    """白名单应用文本补丁并统一长度截断，返回新 dict 不原地修改输入。"""
    new_spec = json.loads(json.dumps(spec, ensure_ascii=False))
    if not isinstance(patch, dict):
        return new_spec
    if render_track == "editable_poster_pptx":
        ps = dict(new_spec.get("poster_spec") if isinstance(new_spec.get("poster_spec"), dict) else new_spec)
        limits = {"eyebrow": 20, "title": 16, "subtitle": 28}
        for k, lim in limits.items():
            if k in patch and isinstance(patch[k], str) and patch[k].strip():
                ps[k] = patch[k].strip()[:lim]
        if "highlights" in patch and isinstance(patch["highlights"], list):
            ps["highlights"] = [str(x).strip()[:14] for x in patch["highlights"] if str(x).strip()][:4]
        if "footer_lines" in patch and isinstance(patch["footer_lines"], list):
            ps["footer_lines"] = [str(x).strip()[:36] for x in patch["footer_lines"] if str(x).strip()][:3]
        if "poster_spec" in new_spec and isinstance(new_spec["poster_spec"], dict):
            new_spec["poster_spec"] = ps
            return new_spec
        return ps
    if render_track == "editable_pptx":
        slides = list(new_spec.get("slides") or [])
        sp_map = patch.get("slides") if isinstance(patch.get("slides"), dict) else {}
        s_limits = {"title": 16, "subtitle": 28, "footer": 28}
        for k_idx, sp in sp_map.items():
            try:
                idx = int(k_idx)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(slides) and isinstance(slides[idx], dict) and isinstance(sp, dict):
                for fk, lim in s_limits.items():
                    if fk in sp and isinstance(sp[fk], str) and sp[fk].strip():
                        slides[idx][fk] = sp[fk].strip()[:lim]
        new_spec["slides"] = slides
    return new_spec


def build_followup_safety_and_patch_prompt(
    render_track: str,
    spec: dict[str, Any],
    instruction: str,
    *,
    deterministic_only: bool = False,
) -> tuple[str, str]:
    """构造纯文本安全复核与（可选）JSON Patch 提示词，强制注入 SAFETY_POLICY_CLAUSE（fail-closed）。"""
    if deterministic_only:
        sys_p = (
            "你是文本内容安全复核员。请检查用户准备写入可编辑海报/PPT 的新文字内容是否合规。\n"
            f"1. {SAFETY_POLICY_CLAUSE}\n"
            "2. 严格输出 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\"}"
        )
        usr_p = f"待写入的新文本内容：{instruction}"
        return sys_p, usr_p

    sys_p = (
        "你是可编辑海报/PPT 文案精修与安全复核助手。请根据用户的修改指令，对当前 JSON 文本层生成最小化白名单补丁。\n"
        f"1. {SAFETY_POLICY_CLAUSE}\n"
        "2. 仅允许修改白名单字段（单页海报：eyebrow/title/subtitle/highlights/footer_lines；"
        "多页 PPT：slides 字典，键为从 0 开始的页索引字符串，如 \"0\" 表示第 1 页、\"1\" 表示第 2 页，"
        "格式示例 {\"slides\": {\"1\": {\"title\": \"新标题\", \"footer\": \"新结论\"}}}，仅允许 title/subtitle/footer），主标题 ≤16 字、副标题 ≤28 字。\n"
        "3. `patch` 必须为 JSON 对象且至少包含一个白名单字段。严格输出 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"patch\": {...}}"
    )
    usr_p = (
        f"当前模式：{render_track}\n"
        f"当前文本层：{json.dumps(spec, ensure_ascii=False)[:3000]}\n"
        f"用户修改指令：{instruction}"
    )
    return sys_p, usr_p


def rebuild_parsed_intent_from_manifest(manifest: dict[str, Any], tweak: str = "") -> ParsedIntent:
    """从 resume_manifest.json 的 request 块重建完整 ParsedIntent，走 main 同一主路径。"""
    req_block = manifest.get("request") if isinstance(manifest.get("request"), dict) else {}
    orig_prompt = str(manifest.get("original_prompt") or req_block.get("prompt") or "").strip()
    tweak_clean = (tweak or "").strip()
    merged_prompt = f"{orig_prompt}；{tweak_clean}" if (orig_prompt and tweak_clean) else (orig_prompt or tweak_clean)
    kind = str(req_block.get("kind") or ("ppt" if req_block.get("mode") == "ppt" else ("edit" if req_block.get("mode") == "edit" else "generate")))
    return ParsedIntent(
        kind=kind,
        prompt=merged_prompt,
        category_hint=req_block.get("category_hint"),
        editable_poster=bool(req_block.get("editable_poster", False)),
        ppt_mode=str(req_block.get("ppt_mode") or "editable_pptx"),
        ppt_pages=req_block.get("ppt_pages"),
        resolution=req_block.get("resolution") or manifest.get("resolution"),
        aspect_ratio=req_block.get("aspect_ratio") or manifest.get("aspect_ratio"),
        style_hint=req_block.get("style_hint"),
        output_gif=bool(req_block.get("output_gif", False)),
        image_channel=req_block.get("image_channel") or manifest.get("image_channel"),
    )
