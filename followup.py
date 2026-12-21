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
_FIELD_HEADER_RE = re.compile(
    rf"(?:^|(?P<sep>[\s,，;；\n]+))(?:[Pp](?P<page>\d{{1,2}})\s*)?(?P<label>{_LABEL_ALT})\s*(?P<op>[=＝:：])"
)
EDIT_KV_RE = _FIELD_HEADER_RE

_POSTER_LABELS = {"主标题", "标题", "副标题", "眉标", "亮点", "落款"}
_PPT_LABELS = {"主标题", "标题", "副标题", "结论"}

_UNKNOWN_HEAD_PAGE_RE = re.compile(r"^\s*[Pp]\d{1,2}\s+[^\s=＝:：]{1,12}\s*[=＝:：]")
_UNKNOWN_HEAD_EQ_RE = re.compile(r"^\s*[\u4e00-\u9fffA-Za-z0-9_]{1,8}\s*[=＝]\s*\S*")
_BAD_EMBED_PAGE_HEADER_RE = re.compile(r"(?:^|[\s,，;；\n]+)[Pp]\d{1,2}\s+[^\s=＝:：]{1,10}\s*[=＝:：]")
_BAD_EMBED_KNOWN_UNKNOWN_RE = re.compile(
    r"(?:^|[\s,，;；\n]+)(?:正文|要点|备注|页眉|页脚|副标|主标|子标题|未知字段|卡片|配色|字体)\s*[=＝]"
)
_DANGLING_PAGE_TAIL_RE = re.compile(r"(?:^|[\s,，;；\n]+)[Pp]\d{1,2}$")


class StructuredTextEditError(ValueError):
    """确定为结构化改字指令但存在语法、字段、页码或空值错误时抛出（拒绝部分写入）。"""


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


def _record_trunc(
    truncations: list[dict[str, Any]],
    *,
    field: str,
    limit: int,
    original_len: int,
    kind: str = "chars",
) -> None:
    if original_len > limit:
        truncations.append({
            "field": field,
            "limit": limit,
            "original_len": original_len,
            "kind": kind,
        })


def format_truncation_notice(truncations: list[dict[str, Any]]) -> str:
    """将截断记录格式化为面向用户的简洁中文提示（去重）。"""
    if not truncations:
        return ""
    seen: set[tuple[str, int, str]] = set()
    parts: list[str] = []
    for t in truncations:
        field = str(t.get("field") or "文本字段")
        limit = int(t.get("limit") or 0)
        orig = int(t.get("original_len") or 0)
        kind = str(t.get("kind") or "chars")
        key = (field, limit, kind)
        if key in seen or limit <= 0:
            continue
        seen.add(key)
        if kind == "items":
            parts.append(f"{field}（原 {orig} 项，已截断为前 {limit} 项）")
        else:
            parts.append(f"{field}（原 {orig} 字，已截断为 {limit} 字）")
    if not parts:
        return ""
    return "提示：以下内容超出长度/条数上限已自动截断：" + "；".join(parts) + "。"


def parse_deterministic_text_edits_detailed(
    edit_text: str,
    render_track: str,
    *,
    slide_count: int | None = None,
) -> dict[str, Any] | None:
    """按相邻字段头边界精确解析结构化改字语法，返回 `{"patch": ..., "truncations": [...]}`。

    - 若不是结构化语法（自然语言改字），返回 None；
    - 若确定是结构化语法但含未知字段、跨模式字段、越界页码、空值或前置残余，抛出 StructuredTextEditError，绝不部分写入。
    """
    text = (edit_text or "").strip()
    if not text:
        return None

    matches = list(_FIELD_HEADER_RE.finditer(text))
    if not matches:
        if _UNKNOWN_HEAD_PAGE_RE.match(text) or _UNKNOWN_HEAD_EQ_RE.match(text):
            raise StructuredTextEditError(
                "检测到结构化改字语法，但包含无法识别的字段名，未做部分修改。"
                "请使用：单页海报（主标题/标题/副标题/眉标/亮点/落款）、多页PPT（P页码 标题/副标题/结论）。"
            )
        return None

    prefix = text[: matches[0].start()].strip()
    if prefix:
        raise StructuredTextEditError(
            f"检测到无法识别的前置内容「{prefix[:20]}」，为避免部分修改已拒绝执行。"
        )

    allowed_labels = _POSTER_LABELS if render_track == "editable_poster_pptx" else (
        _PPT_LABELS if render_track == "editable_pptx" else set()
    )
    patch: dict[str, Any] = {}
    slide_patches: dict[int, dict[str, Any]] = {}
    truncations: list[dict[str, Any]] = []
    last_p_idx = 0

    for idx, m in enumerate(matches):
        page_str = m.group("page")
        label = m.group("label")
        next_start = matches[idx + 1].start() if (idx + 1) < len(matches) else len(text)
        val = text[m.end() : next_start].strip()

        if not val:
            raise StructuredTextEditError(
                f"字段「{label}」缺少修改内容，为避免部分修改已拒绝执行。"
            )
        if (
            _BAD_EMBED_PAGE_HEADER_RE.search(val)
            or _BAD_EMBED_KNOWN_UNKNOWN_RE.search(val)
            or _DANGLING_PAGE_TAIL_RE.search(val)
        ):
            raise StructuredTextEditError(
                f"字段「{label}」之后检测到无法识别的字段或孤立页码，为避免部分修改已拒绝执行。"
                "请确认字段名属于当前模式支持的范围（海报：主标题/标题/副标题/眉标/亮点/落款；PPT：标题/副标题/结论）。"
            )

        if allowed_labels and label not in allowed_labels:
            supported = "、".join(sorted(allowed_labels))
            raise StructuredTextEditError(
                f"当前模式不支持修改字段「{label}」（支持：{supported}），未做部分修改。"
            )

        if render_track == "editable_poster_pptx":
            if page_str:
                p_num = int(page_str)
                if p_num != 1:
                    raise StructuredTextEditError(
                        f"单页可编辑海报不支持页码 P{p_num}，请去掉页码后重试，未做部分修改。"
                    )
            if label in ("主标题", "标题"):
                _record_trunc(truncations, field="标题", limit=16, original_len=len(val))
                patch["title"] = val[:16]
            elif label == "副标题":
                _record_trunc(truncations, field="副标题", limit=28, original_len=len(val))
                patch["subtitle"] = val[:28]
            elif label == "眉标":
                _record_trunc(truncations, field="眉标", limit=20, original_len=len(val))
                patch["eyebrow"] = val[:20]
            elif label == "亮点":
                raw_items = [x.strip() for x in re.split(r"[/|、]", val) if x.strip()]
                if not raw_items:
                    raise StructuredTextEditError("字段「亮点」拆分后为空，未做部分修改。")
                _record_trunc(truncations, field="亮点", limit=4, original_len=len(raw_items), kind="items")
                out_items = []
                for i_it, it in enumerate(raw_items[:4], start=1):
                    _record_trunc(truncations, field=f"亮点第{i_it}项", limit=14, original_len=len(it))
                    out_items.append(it[:14])
                patch["highlights"] = out_items
            elif label == "落款":
                raw_lines = [x.strip() for x in re.split(r"[/|；;]", val) if x.strip()]
                if not raw_lines:
                    raise StructuredTextEditError("字段「落款」拆分后为空，未做部分修改。")
                _record_trunc(truncations, field="落款", limit=3, original_len=len(raw_lines), kind="items")
                out_lines = []
                for i_ln, ln in enumerate(raw_lines[:3], start=1):
                    _record_trunc(truncations, field=f"落款第{i_ln}行", limit=36, original_len=len(ln))
                    out_lines.append(ln[:36])
                patch["footer_lines"] = out_lines
        elif render_track == "editable_pptx":
            if page_str:
                p_num = int(page_str)
                if p_num < 1:
                    raise StructuredTextEditError(f"页码 P{p_num} 非法，页码必须从 P1 开始，未做部分修改。")
                if slide_count is not None and p_num > slide_count:
                    raise StructuredTextEditError(
                        f"页码 P{p_num} 超出范围（当前共 {slide_count} 页），未做部分修改。"
                    )
                p_idx = p_num - 1
                last_p_idx = p_idx
            else:
                p_idx = last_p_idx
            disp_page = f"P{p_idx + 1} "
            sp = slide_patches.setdefault(p_idx, {})
            if label in ("主标题", "标题"):
                _record_trunc(truncations, field=f"{disp_page}标题", limit=16, original_len=len(val))
                sp["title"] = val[:16]
            elif label == "副标题":
                _record_trunc(truncations, field=f"{disp_page}副标题", limit=28, original_len=len(val))
                sp["subtitle"] = val[:28]
            elif label == "结论":
                _record_trunc(truncations, field=f"{disp_page}结论", limit=28, original_len=len(val))
                sp["footer"] = val[:28]

    if render_track == "editable_pptx" and slide_patches:
        patch["slides"] = slide_patches
    if not patch:
        return None
    return {"patch": patch, "truncations": truncations}


def parse_deterministic_text_edits(edit_text: str, render_track: str) -> dict[str, Any] | None:
    """解析确定性键值改字语法（保留原有返回值接口；非法结构化直接抛 StructuredTextEditError）。"""
    res = parse_deterministic_text_edits_detailed(edit_text, render_track)
    return res["patch"] if res is not None else None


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


def apply_text_patch_with_report(
    spec: dict[str, Any],
    render_track: str,
    patch: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """白名单应用文本补丁并统一长度截断，返回 `(new_spec, truncations)` 不原地修改输入。"""
    new_spec = json.loads(json.dumps(spec, ensure_ascii=False))
    truncations: list[dict[str, Any]] = []
    if not isinstance(patch, dict):
        return new_spec, truncations
    if render_track == "editable_poster_pptx":
        ps = dict(new_spec.get("poster_spec") if isinstance(new_spec.get("poster_spec"), dict) else new_spec)
        limits = {"eyebrow": (20, "眉标"), "title": (16, "标题"), "subtitle": (28, "副标题")}
        for k, (lim, disp) in limits.items():
            if k in patch and isinstance(patch[k], str) and patch[k].strip():
                sv = patch[k].strip()
                _record_trunc(truncations, field=disp, limit=lim, original_len=len(sv))
                ps[k] = sv[:lim]
        if "highlights" in patch and isinstance(patch["highlights"], list):
            cleaned = [str(x).strip() for x in patch["highlights"] if str(x).strip()]
            _record_trunc(truncations, field="亮点", limit=4, original_len=len(cleaned), kind="items")
            out_h = []
            for i_h, x in enumerate(cleaned[:4], start=1):
                _record_trunc(truncations, field=f"亮点第{i_h}项", limit=14, original_len=len(x))
                out_h.append(x[:14])
            ps["highlights"] = out_h
        if "footer_lines" in patch and isinstance(patch["footer_lines"], list):
            cleaned_f = [str(x).strip() for x in patch["footer_lines"] if str(x).strip()]
            _record_trunc(truncations, field="落款", limit=3, original_len=len(cleaned_f), kind="items")
            out_f = []
            for i_f, x in enumerate(cleaned_f[:3], start=1):
                _record_trunc(truncations, field=f"落款第{i_f}行", limit=36, original_len=len(x))
                out_f.append(x[:36])
            ps["footer_lines"] = out_f
        if "poster_spec" in new_spec and isinstance(new_spec["poster_spec"], dict):
            new_spec["poster_spec"] = ps
            return new_spec, truncations
        return ps, truncations
    if render_track == "editable_pptx":
        slides = list(new_spec.get("slides") or [])
        sp_map = patch.get("slides") if isinstance(patch.get("slides"), dict) else {}
        s_limits = {"title": (16, "标题"), "subtitle": (28, "副标题"), "footer": (28, "结论")}
        for k_idx, sp in sp_map.items():
            try:
                idx = int(k_idx)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(slides) and isinstance(slides[idx], dict) and isinstance(sp, dict):
                for fk, (lim, disp) in s_limits.items():
                    if fk in sp and isinstance(sp[fk], str) and sp[fk].strip():
                        sv = sp[fk].strip()
                        _record_trunc(truncations, field=f"P{idx + 1} {disp}", limit=lim, original_len=len(sv))
                        slides[idx][fk] = sv[:lim]
        new_spec["slides"] = slides
    return new_spec, truncations


def apply_text_patch(spec: dict[str, Any], render_track: str, patch: dict[str, Any]) -> dict[str, Any]:
    """白名单应用文本补丁并统一长度截断，返回新 dict 不原地修改输入。"""
    new_spec, _ = apply_text_patch_with_report(spec, render_track, patch)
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
