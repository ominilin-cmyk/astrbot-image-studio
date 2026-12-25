"""纯 Python 视觉提示词与可编辑 PPTX 核心引擎（v3.1.0，挂载 visual_kb）。

支持四大执行路径，严格遵守「检查 1 次 -> 合格放行 / 硬错最多仅修 1 次」：
1. 常规无参考图 生图（海报 / 信息图 / 动漫 -> .png）
2. 带参考图 生图 / 改图（提取不可变特征锚点 + 参考图生图 + 1 次对比质检 -> .png）
3. 可编辑海报（生图/改图含「可编辑」「能编辑」-> 无字主视觉底图 + 原生文本框单页 .pptx）
4. 严格 @bot 生成PPT（默认母版共享可编辑多页 .pptx；显式「整图版」时封装整页图 .pptx）

v2.4.0 增强：
- 新增 OpenRouter 统一图像协议（`openrouter_images` / `openrouter_images_26`）与口令前置 `2.5` / `2.6` / `2.5-flare` / `2.6-flare` 通道切换；
- `openai_compat` 大脑端支持为 OpenRouter / OpenAI / DeepSeek 官方端点自动透传 `reasoning_effort`（400 自动降级重试）；
- 全链路透传 `image_channel` 与 `image_model_used`（对非 GPT Image 协议自动安全忽略 2.5/2.6 通道词防误报 404）。

v2.3.0 增强：
- 按需激活空间与光学物理核对卡（未命中零注入）、本机反射矩阵手性硬算（optics_helper）；
- Critic 局部 1:1 放大复检（仅初审通过且返回合法 ROI 时触发 1 次，异常 fail-open）；
- `v0` vs `v1` 盲评 PK 透传空间/光学/手部专项硬错核验项。

v2.2.0 增强：
- 双引擎循环 GIF 动图（OpenAI Images 2.6 原生 GIF API + Codex CLI 沙箱合成）与通用自由赛道 `general`。

v2.1.0 增强：
- 7 套 MIT 薄封装风格档案（内部自洽，三档硬色彩优先级，传给 Planner/画师的提示词零 #HEX）；
- 修复 G1（信息图 21 版式按语义动态注入）、G2（PPT Planner 接入档案 + 整图版全局风格锁）、G3（可编辑海报注入构图留白）；
- Critic 影子模式分级：`hard_fail_items` 触发 v1，`taste_fail_items`/`style_drift_items` 仅记录不重绘（整图 PPT 逐页关闭）；
- 受控 `v1` 重绘提示词：`retry_ops`（规范化匹配）+ 短硬锚点校验（预期文字/显色词），丢锚点回退原 prompt + 追加；
- 可选 `v0` vs `v1` 多模态随机顺序硬错对比择优（平局留 v0，超时降级 v1；整图 PPT 逐页关闭）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import random
import re
import shutil
import stat
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000

from .followup import (
    apply_text_patch,
    apply_text_patch_with_report,
    build_followup_safety_and_patch_prompt,
    compute_file_sha256,
    format_truncation_notice,
    has_effective_text_patch,
    load_resume_manifest,
    parse_deterministic_text_edits,
    parse_deterministic_text_edits_detailed,
    _safe_resolve_under,
    resolve_manifest_file,
    resolve_manifest_source_asset,
    write_edit_state_sidecar,
    write_resume_manifest,
)
from .metrics import MetricsLogger
from .optics_helper import compute_mirror_handedness, crop_inspect_rois
from .planner_rules import (
    CREATIVE_STYLE_COMMAND_CLAUSE,
    SAFETY_POLICY_CLAUSE,
    compose_image_planner_prompt,
    compose_selected_edit_planner_prompt,
)
from .pptx_builder import (
    build_editable_deck_pptx,
    build_editable_poster_pptx,
    build_visual_fullbleed_deck_pptx,
    generate_gradient_fallback_cover,
    resolve_palette_roles,
)
from .providers import (
    ENABLED_ADVANCED_EDIT_MODES,
    MARKUP_SUPPORTED_MODEL_PREFIXES,
    MARKUP_SUPPORTED_PROVIDERS,
    ProviderConfigError,
    validate_edit_transport_request,
)
from .policy import PolicyDenied

MAX_PROMPT_LEN = 1200
MAX_REFERENCE_IMAGES = 4
MAX_REF_SIDE = 2048
DEFAULT_KB_ROOT = Path(__file__).resolve().parent / "visual_kb"

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INJECTION_PREFIX_RE = re.compile(
    r"(?:ignore\s+previous|system\s*:|assistant\s*:|<\s*/?system\s*>|忽略之前|系统指令[:：])",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SYS_RNG = random.SystemRandom()

CREATIVE_SINGLE_SHOT_ALLOWED_PROVIDERS: frozenset[str] = frozenset({"openrouter_images"})
CREATIVE_SINGLE_SHOT_ALLOWED_MODELS: frozenset[str] = frozenset(
    {
        "openai/gpt-image-2.5-sunburst",
        "openai/gpt-image-2.6-sunburst",
    }
)
CREATIVE_SINGLE_SHOT_HARD_FAIL_NOTICE = "已保留首图，检测到文字或结构疑点，本次未自动重画。"
CREATIVE_SINGLE_SHOT_PLAN_INCOMPLETE_NOTICE = (
    "本次画面规划结果不完整或格式异常，已停止生成且未发起生图请求，本次不扣除次数（任务次数已退回），请稍后重试。"
)
SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE = (
    "本次局部修改方案未完整生成，已停止送画且未扣除次数，原已选作品未受影响，请稍后再试。"
)
SELECTED_EDIT_HARD_FAIL_NOTICE = (
    "已交付本次修改结果，回检提示画面仍有局部疑点（本次未自动重画）。如不满意可发送「恢复上一版」免费切回原图。"
)

_BW_RELATED_RE = re.compile(
    r"(?:黑白|单色|无彩|去色|消色|灰度|纯黑纯白|monochrome|black\s*(?:and|&)\s*white|(?<![a-z0-9])b&w(?![a-z0-9])|gr[ae]yscale|achromatic)",
    re.IGNORECASE,
)
_NO_COLOR_CUE_RE = re.compile(
    r"(?:不能|不要|别|不可|禁止|勿|不带|不含)[^\n，。；、,.;!！?？]{0,4}(?:任何|一点|一丝|带有?)?彩色"
    r"|(?:no|without)\s+(?:any\s+)?colou?rs?",
    re.IGNORECASE,
)
CREATIVE_MONOCHROME_CONDITIONAL_PALETTE_NOTE = (
    "【色彩优先级 1 - 黑白/无彩条件式色彩保护】"
    "已屏蔽无关的第三方预设色板，请完整依据用户原话、显式风格与全部颜色描述，在本次规划中自行判断整体与局部色彩范围："
    "（1）若用户明确要求整幅黑白、无彩或灰度表现，严格保持整体无彩与明暗层次，不擅自添加暖冷艳色或彩色元素；"
    "（2）若黑白仅用于描述局部物体、背景区域或画中画/场景内道具，仅将其限制在对应对象或区域，不扩大到整幅画面；"
    "（3）若用户要求黑白基调配合局部留色或混合色彩，准确保留目标局部颜色；"
    "（4）若用户否定了黑白或要求彩色表现，严格尊重其彩色要求；"
    "（5）范围不确定时，不得擅自扩大或覆盖任何颜色限制。严禁在提示词或画面中写入井号色号。"
)
_STRICT_TRUNC_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens", "incomplete"})


def _has_monochrome_related_cue(
    prompt: str = "",
    *,
    explicit_style: str = "",
    explicit_color_markers: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """判断用户需求或显式风格中是否涉及黑白/无彩/灰度相关色彩要求（不做自然语言全局/局部强行二选一）。"""
    parts = [prompt.strip(), explicit_style.strip()]
    if explicit_color_markers:
        parts.extend(str(m).strip() for m in explicit_color_markers if str(m).strip())
    combined = " ".join(p for p in parts if p)
    if not combined:
        return False
    return bool(_BW_RELATED_RE.search(combined) or _NO_COLOR_CUE_RE.search(combined))


def _normalize_creative_expected_visible_texts(raw_val: Any) -> tuple[bool, list[str]]:
    """严格规范化试点 expected_visible_texts：仅接受 None/字符串/纯字符串列表。"""
    if raw_val is None:
        return True, []
    if isinstance(raw_val, str):
        s = raw_val.strip()
        return True, ([s] if s else [])
    if isinstance(raw_val, list):
        out: list[str] = []
        for item in raw_val:
            if not isinstance(item, str):
                return False, []
            s = item.strip()
            if s:
                out.append(s)
        return True, out
    return False, []


def _supports_strict_json_object(fn: Any) -> bool:
    try:
        return "strict_json_object" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _validate_creative_single_shot_plan(raw_data: Any) -> tuple[str, dict[str, Any], str, list[str]]:
    """严格校验单张创作试点规划输出：返回 ('ok'|'safety_blocked'|'invalid', dict, clean_prompt, norm_texts)。"""
    if not isinstance(raw_data, dict):
        return "invalid", {}, "", []
    data = dict(raw_data)
    if "safety_blocked" not in data or not isinstance(data.get("safety_blocked"), bool):
        return "invalid", data, "", []
    # 内容安全拦截始终优先于其余字段校验
    if data["safety_blocked"] is True:
        return "safety_blocked", data, "", []
    raw_prompt = data.get("final_image_prompt")
    if not isinstance(raw_prompt, str):
        return "invalid", data, "", []
    clean_p = _strip_hex_codes(raw_prompt).strip()
    if not clean_p:
        return "invalid", data, "", []
    ok_texts, norm_texts = _normalize_creative_expected_visible_texts(data.get("expected_visible_texts"))
    if not ok_texts:
        return "invalid", data, "", []
    data["expected_visible_texts"] = norm_texts
    return "ok", data, clean_p, norm_texts


def _strip_hex_codes(text: str) -> str:
    cleaned = _HEX_RE.sub("", text or "")
    cleaned = re.sub(r"\(\s*[,，/、\s]*\)", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned.strip()


def sanitize_user_prompt(raw: str) -> str:
    text = (raw or "").strip()
    text = _CODE_FENCE_RE.sub(" ", text)
    text = _URL_RE.sub(" ", text)
    text = _INJECTION_PREFIX_RE.sub(" ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_PROMPT_LEN]


def sanitize_reference_image(src_path: Path, dst_path: Path) -> Path:
    """重新编码参考图以剥离 EXIF、注释及尾部夹带数据，并限制最大尺寸。"""
    with Image.open(src_path) as img:
        img.load()
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        if max(img.size) > MAX_REF_SIDE:
            img = img.copy()
            img.thumbnail((MAX_REF_SIDE, MAX_REF_SIDE), Image.Resampling.LANCZOS)
        clean = Image.new(img.mode, img.size)
        clean.paste(img)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if clean.mode == "RGBA":
            clean.save(dst_path, format="PNG", optimize=True)
        else:
            clean.save(dst_path, format="JPEG", quality=94, optimize=True)
    return dst_path


def _is_matching_rgba_markup(candidate: Path, base_path: Path) -> bool:
    """只读判定聊天附带单图是否为与主底图同尺寸的透明底 RGBA PNG 标注层（透明占比 ≥50% 且有可见标注像素）。"""
    try:
        if not candidate.is_file() or candidate.is_symlink():
            return False
        if not base_path.is_file() or base_path.is_symlink():
            return False
        with candidate.open("rb") as f:
            head = f.read(8)
        if head != b"\x89PNG\r\n\x1a\n":
            return False
        with Image.open(base_path) as base_img:
            base_size = base_img.size
        with Image.open(candidate) as cand_img:
            cand_img.load()
            if cand_img.mode != "RGBA" or cand_img.size != base_size:
                return False
            w, h = cand_img.size
            total = w * h
            if total <= 0:
                return False
            hist = cand_img.getchannel("A").histogram()
            if len(hist) < 256:
                return False
            transparent_ratio = sum(hist[:128]) / total
            visible_pixels = sum(hist[1:])
            return transparent_ratio >= 0.50 and visible_pixels > 0
    except Exception:
        return False


def _sanitize_rgba_markup_png(src_path: Path, dst_path: Path) -> Path:
    """剥离 EXIF/注释/尾部夹带数据并严格保留 RGBA 透明通道与原尺寸，严禁重编码为 JPEG。"""
    with Image.open(src_path) as img:
        img.load()
        if img.mode != "RGBA":
            raise ProviderConfigError(
                f"结构化标注通道（markup）要求透明 RGBA PNG（当前为 {img.mode}），已拒绝执行。"
            )
        clean = Image.new("RGBA", img.size, (0, 0, 0, 0))
        clean.paste(img)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        clean.save(dst_path, format="PNG", optimize=True)
    return dst_path


def _render_markup_preview_for_planner(base_path: Path, markup_path: Path, dst_path: Path) -> Path:
    """生成仅供规划 VLM 查看的标注叠加预览图（JPEG ≤1536px，绝不发送给画师端）。"""
    with Image.open(base_path) as base_im, Image.open(markup_path) as mk_im:
        base_rgba = base_im.convert("RGBA")
        mk_rgba = mk_im.convert("RGBA")
        if mk_rgba.size != base_rgba.size:
            mk_rgba = mk_rgba.resize(base_rgba.size, Image.Resampling.NEAREST)
        merged = Image.alpha_composite(base_rgba, mk_rgba).convert("RGB")
        if max(merged.size) > 1536:
            merged.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        merged.save(dst_path, format="JPEG", quality=90, optimize=True)
    return dst_path


def _build_source_asset_manifest_entry(
    job_dir: Path,
    *,
    final_path: Path,
    final_sha256: str,
    gen_meta: dict[str, Any],
    default_model: str,
    persist_edit_state: bool | None = None,
) -> tuple[dict[str, Any], str]:
    """组装 manifest source_asset 条目；仅在 stateful 通道开放（或显式指定）时落盘 edit_state 侧车文件。"""
    src_prov = str(gen_meta.get("provider") or "").strip().lower()
    should_persist = (
        ("stateful" in ENABLED_ADVANCED_EDIT_MODES)
        if persist_edit_state is None
        else bool(persist_edit_state)
    )
    sidecar_info = write_edit_state_sidecar(job_dir, gen_meta.get("edit_state")) if should_persist else None
    sidecar_file = sidecar_info[0] if sidecar_info is not None else ""
    sidecar_bytes = sidecar_info[1] if sidecar_info is not None else 0
    entry = {
        "file": final_path.name,
        "sha256": final_sha256,
        "mime_type": str(gen_meta.get("mime_type") or "image/png"),
        "provider": src_prov,
        "model": str(gen_meta.get("model") or default_model),
        "is_original_provider_output": bool(src_prov),
        "edit_state": None,
        "edit_state_file": sidecar_file,
        "edit_state_bytes": sidecar_bytes,
    }
    return entry, sidecar_file


def _safe_filename(stem: str, suffix: str = ".pptx") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (stem or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip("._ ")
    if not cleaned:
        cleaned = "视觉成品"
    return f"{cleaned[:42]}{suffix}"


def _sanitize_path_token(raw: Any, fallback: str = "img") -> str:
    """将模型输出或动态标签清洗为仅含安全文件名的白名单字符，防止路径穿越或非法字符崩溃。"""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "").strip())[:24]
    return cleaned or fallback


def _is_verdict_passed(verdict: dict[str, Any]) -> bool:
    raw = verdict.get("passed", True)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in {"false", "0", "no", "n", "fail", "failed"}:
        return False
    return True


def _clean_str_list(val: Any) -> list[str]:
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if str(x).strip()]


def _normalize_plan_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def _normalize_poster_spec(raw: Any, fallback_title: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    return {"title": fallback_title}


def _normalize_slides_list(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _prepare_critic_ref_images(
    clean_refs: list[Path],
    job_dir: Path,
    *,
    max_side: int = 768,
) -> list[Path]:
    """为 Critic / Compare 准备缩放后的全量参考图（≤768px），避免修改强一致 provider 编码接口。"""
    prepared: list[Path] = []
    for idx, rp in enumerate(clean_refs[:MAX_REFERENCE_IMAGES]):
        try:
            with Image.open(rp) as im:
                if max(im.size) <= max_side:
                    prepared.append(rp)
                    continue
                out_p = job_dir / f"critic_ref_{idx + 1}.jpg"
                if not out_p.is_file():
                    rgb = im.convert("RGB")
                    rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                    rgb.save(out_p, format="JPEG", quality=85)
                prepared.append(out_p)
        except Exception:
            prepared.append(rp)
    return prepared


def _normalize_hard_items(raw: Any) -> list[dict[str, str]]:
    """统一将旧版 list[str] 与新版 list[dict] 规范化为 `{item, scope, fix}` 列表，防 dict repr 污染提示词。"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for x in raw:
        if isinstance(x, dict):
            item_txt = str(x.get("item") or x.get("desc") or x.get("issue") or "").strip()
            if not item_txt:
                continue
            scope = str(x.get("scope") or "global").strip().lower()
            if scope not in ("local", "global"):
                scope = "global"
            fix_txt = str(x.get("fix") or "").strip()
            out.append({"item": item_txt, "scope": scope, "fix": fix_txt})
        elif isinstance(x, str) and x.strip():
            out.append({"item": x.strip(), "scope": "global", "fix": ""})
    return out


def _hard_texts(items: Any) -> list[str]:
    return [x["item"] for x in _normalize_hard_items(items)]


def _clamp_visual_ppt_deck_retries(raw: Any) -> int:
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return 2
    return max(0, min(6, v))


@dataclass
class JobBudget:
    """任务级付费重试与时间预算（对齐画师真实超时下限，同步原子扣减令牌）。"""

    paid_retries_left: int = 1
    reserved_primary_retries: int = 0
    deadline_ts: float | None = None
    min_image_timeout_sec: float = 120.0
    skipped_steps: list[str] = field(default_factory=list)

    def remaining_sec(self) -> float:
        if self.deadline_ts is None:
            return float("inf")
        return self.deadline_ts - time.monotonic()

    def can_afford(self, step: str) -> bool:
        rem = self.remaining_sec()
        if rem == float("inf"):
            return True
        if step in ("compare", "zoom", "critic"):
            need = 55.0
        elif step == "replan":
            need = 95.0
        elif step in ("v1", "optional_slide", "optional_visual"):
            need = self.min_image_timeout_sec + 30.0
        else:
            need = 30.0
        ok = rem >= need
        if not ok:
            self.skipped_steps.append(step)
        return ok

    def try_consume_retry(self, *, is_primary: bool = False) -> bool:
        """同步无 await 原子扣减重试令牌；非主图不可动用主图预留令牌。"""
        if self.paid_retries_left <= 0:
            return False
        if is_primary:
            self.paid_retries_left -= 1
            if self.reserved_primary_retries > 0:
                self.reserved_primary_retries -= 1
            return True
        available_for_non_primary = self.paid_retries_left - self.reserved_primary_retries
        if available_for_non_primary <= 0:
            return False
        self.paid_retries_left -= 1
        return True

    def release_primary_reserve(self) -> None:
        """主图闭环结束后归还未消耗的主图预留令牌，供后续内页/配图竞争使用。"""
        self.reserved_primary_retries = 0


async def _gather_cancel_on_fatal(
    coros: list[Any],
    *,
    abort_event: asyncio.Event | None = None,
) -> list[Any]:
    """并发执行任务，首个未捕获致命异常（如安全拦截/配置错）出现时立即置位 abort 并取消其余任务。"""
    tasks = [asyncio.create_task(c) for c in coros]
    if not tasks:
        return []
    pending = set(tasks)
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            fatal_exc: BaseException | None = None
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if exc is not None:
                    fatal_exc = exc
                    break
            if fatal_exc is not None:
                if abort_event is not None:
                    abort_event.set()
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                raise fatal_exc
        return [t.result() for t in tasks]
    except BaseException:
        if abort_event is not None:
            abort_event.set()
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _should_retry_from_verdict(verdict: dict[str, Any]) -> tuple[bool, bool]:
    """返回 `(should_retry, shadow_taste_flagged)`。"""
    taste_items = _clean_str_list(verdict.get("taste_fail_items")) + _clean_str_list(verdict.get("style_drift_items"))
    shadow_flagged = bool(taste_items)
    if "hard_fail_items" in verdict and isinstance(verdict.get("hard_fail_items"), list):
        hard_items = _normalize_hard_items(verdict.get("hard_fail_items"))
        return bool(hard_items), shadow_flagged
    return (not _is_verdict_passed(verdict)), shadow_flagged


def _fuzzy_replace_once(text: str, find: str, repl: str) -> tuple[str, bool]:
    """先精确替换，未命中时再做空白与常见中英标点规范化匹配替换。"""
    f = (find or "").strip()
    if not f or len(f) < 2:
        return text, False
    if f in text:
        return text.replace(f, repl, 1), True

    # 规范化：允许空白与中英文逗号/句号/冒号/分号小差异
    punct_map = {
        ",": r"[,，]", "，": r"[,，]",
        ".": r"[\.。]", "。": r"[\.。]",
        ":": r"[:：]", "：": r"[:：]",
        ";": r"[;；]", "；": r"[;；]",
        "(": r"[\(（]", "（": r"[\(（]",
        ")": r"[\)）]", "）": r"[\)）]",
    }
    pieces: list[str] = []
    for ch in re.sub(r"\s+", " ", f):
        if ch == " ":
            pieces.append(r"\s*")
        elif ch in punct_map:
            pieces.append(punct_map[ch])
        else:
            pieces.append(re.escape(ch))
    pat = re.compile("".join(pieces))
    m = pat.search(text)
    if not m:
        return text, False
    return text[: m.start()] + repl + text[m.end() :], True


def _build_controlled_retry_prompt(
    *,
    orig_prompt: str,
    verdict: dict[str, Any],
    expected_texts: list[str],
    explicit_color_markers: list[str],
) -> tuple[str, str, list[str]]:
    """受控构建 v1 重绘提示词，返回 `(retry_prompt, strategy, lost_anchors)`。

    1. 优先应用结构化 `retry_ops`（replace 先精确再规范化匹配 + append）；
    2. 否则回退 `single_retry_prompt`（受控改写）；
    3. 仅校验短硬锚点（原本就在 orig_prompt 中的 `expected_texts` 与 `explicit_color_markers`，
       不对整段 `anchor_summary` 做逐字子串匹配）；若丢失任一硬锚点则回退为原 prompt + 追加修正项。
    """
    orig = (orig_prompt or "").strip()
    ops = verdict.get("retry_ops") if isinstance(verdict.get("retry_ops"), dict) else {}
    replaces = ops.get("replace") if isinstance(ops.get("replace"), list) else []
    appends = _clean_str_list(ops.get("append"))

    working = orig
    replaced_cnt = 0
    for item in replaces:
        if not isinstance(item, dict):
            continue
        f_str = str(item.get("find") or "").strip()
        w_str = str(item.get("with") or "").strip()
        if not f_str:
            continue
        new_w, ok = _fuzzy_replace_once(working, f_str, w_str)
        if ok:
            working = new_w
            replaced_cnt += 1

    if replaced_cnt > 0 or appends:
        cand = working
        if appends:
            extra = "；".join(a for a in appends if a not in cand)
            if extra:
                cand = f"{cand}\n重点修正：{extra}"
        strategy = "ops_applied" if replaced_cnt > 0 else "ops_append_only"
    else:
        hard_items = _hard_texts(verdict.get("hard_fail_items")) or _clean_str_list(verdict.get("failed_items"))
        cand = f"{orig}\n重点修正：{'；'.join(hard_items)}" if hard_items else orig
        strategy = "fallback_append"

    cand = _strip_hex_codes(cand)

    # 短硬锚点校验：只检查原本存在于 orig_prompt 的关键预期文字与用户显式色彩/光影词
    anchors: list[str] = []
    for t in expected_texts or []:
        ts = str(t).strip()
        if len(ts) >= 2 and ts in orig and ts not in anchors:
            anchors.append(ts)
    for cm in explicit_color_markers or []:
        cs = str(cm).strip()
        if len(cs) >= 2 and cs in orig and cs not in anchors:
            anchors.append(cs)

    lost = [a for a in anchors if a not in cand]
    if lost and strategy != "fallback_append":
        fix_notes = appends or _hard_texts(verdict.get("hard_fail_items")) or _clean_str_list(verdict.get("failed_items"))
        suffix_parts: list[str] = []
        if fix_notes:
            suffix_parts.append("；".join(fix_notes[:4]))
        suffix_parts.append("务必完整保留：" + "、".join(lost))
        cand = _strip_hex_codes(f"{orig}\n重点修正：{'；'.join(suffix_parts)}")
        strategy = "fallback_append_anchor_guard"

    return cand or orig, strategy, lost


JOB_OWNERSHIP_MARKER_FILE = ".image_studio_job_owner.json"
JOB_OWNERSHIP_SCHEMA_VERSION = 1
JOB_OWNERSHIP_PLUGIN_ID = "astrbot_image_studio"
AUTO_JOB_DIR_NAME_RE = re.compile(r"^job_\d{10,13}_[0-9a-f]{6}$")
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_reparse_or_symlink(path: Path) -> bool:
    """判断路径是否为符号链接、Windows 目录联接或其他重解析点（异常按不安全处理）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = int(getattr(st, "st_file_attributes", 0) or 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _write_job_ownership_marker(job_dir: Path, job_id: str) -> None:
    """仅在插件新建的自动编号任务目录中写入专属归属标记（独立于 resume_manifest.json）。"""
    marker_path = job_dir / JOB_OWNERSHIP_MARKER_FILE
    payload = {
        "schema_version": JOB_OWNERSHIP_SCHEMA_VERSION,
        "plugin_id": JOB_OWNERSHIP_PLUGIN_ID,
        "job_id": job_id,
        "created_at": time.time(),
    }
    marker_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _create_owned_job_dir(jobs_root: Path, requested_job_id: str | None = None) -> tuple[str, Path]:
    """创建任务目录：仅原子新建成功的自动编号目录写入归属标记，绝不给已存在目录补标。"""
    jobs_root.mkdir(parents=True, exist_ok=True)
    if requested_job_id:
        job_id = str(requested_job_id)
        job_dir = jobs_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        return job_id, job_dir

    for _ in range(8):
        job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        job_dir = jobs_root / job_id
        try:
            job_dir.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            continue
        _write_job_ownership_marker(job_dir, job_id)
        return job_id, job_dir
    raise RuntimeError("连续多次创建唯一任务目录失败")


def _verify_owned_job_dir(root_resolved: Path, cand: Path) -> tuple[bool, float]:
    """严格校验直接子目录归属：名称格式 + 非链接/重解析点 + 归属标记字段全匹配。"""
    if not AUTO_JOB_DIR_NAME_RE.fullmatch(cand.name):
        return False, 0.0
    if _is_reparse_or_symlink(cand):
        return False, 0.0
    try:
        st_dir = os.lstat(cand)
        if not stat.S_ISDIR(st_dir.st_mode):
            return False, 0.0
        if cand.parent.resolve() != root_resolved:
            return False, 0.0
        if cand.resolve().parent != root_resolved:
            return False, 0.0
        marker = cand / JOB_OWNERSHIP_MARKER_FILE
        if _is_reparse_or_symlink(marker):
            return False, 0.0
        st_mf = os.lstat(marker)
        if not stat.S_ISREG(st_mf.st_mode) or st_mf.st_size <= 0 or st_mf.st_size > 4096:
            return False, 0.0
        data = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False, 0.0
        if data.get("schema_version") != JOB_OWNERSHIP_SCHEMA_VERSION:
            return False, 0.0
        if data.get("plugin_id") != JOB_OWNERSHIP_PLUGIN_ID:
            return False, 0.0
        if data.get("job_id") != cand.name:
            return False, 0.0
        return True, float(st_dir.st_mtime)
    except (OSError, ValueError, TypeError):
        return False, 0.0


def _prune_old_jobs(
    jobs_root: Path,
    *,
    max_age_days: int = 7,
    max_dirs: int = 100,
    min_protect_sec: int = 3600,
    protected_dir_names: set[str] | frozenset[str] | None = None,
) -> None:
    """安全轮转清理超过保留期或数量上限的历史自有 job_ 目录（绝不误删无标记/外部/链接/受保护版本链目录）。"""
    try:
        if not jobs_root.is_dir() or _is_reparse_or_symlink(jobs_root):
            return
        root_resolved = jobs_root.resolve()
        now_ts = time.time()
        cutoff = now_ts - max_age_days * 86400
        protect_cutoff = now_ts - max(3600, int(min_protect_sec))
        protected_set = {str(x) for x in (protected_dir_names or ()) if str(x)}
        kept: list[tuple[float, Path]] = []

        for p in list(jobs_root.iterdir()):
            ok, mtime = _verify_owned_job_dir(root_resolved, p)
            if not ok:
                continue
            if p.name in protected_set:
                kept.append((mtime, p))
                continue
            if mtime < cutoff and mtime < protect_cutoff:
                ok2, mtime2 = _verify_owned_job_dir(root_resolved, p)
                if ok2 and p.name not in protected_set and mtime2 < cutoff and mtime2 < protect_cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            else:
                kept.append((mtime, p))

        if len(kept) > max_dirs:
            kept.sort(key=lambda x: x[0], reverse=True)
            for _mtime, p in kept[max_dirs:]:
                if p.name in protected_set:
                    continue
                ok2, mtime2 = _verify_owned_job_dir(root_resolved, p)
                if ok2 and p.name not in protected_set and mtime2 < protect_cutoff:
                    shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def _load_kb_router(kb_root: Path):
    router_file = kb_root / "kb_router.py"
    if not router_file.is_file():
        raise RuntimeError(f"未找到知识库路由文件：{router_file}")
    spec = importlib.util.spec_from_file_location("visual_kb_router_dyn", str(router_file))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass(slots=True)
class HarnessRequest:
    prompt: str
    mode: str = "generate"                 # "generate" | "edit" | "ppt"
    category_hint: str | None = None       # None | "poster" | "anime" | "ppt" | "general"
    editable_poster: bool = False          # True -> 单页可编辑海报 .pptx
    ppt_mode: str = "editable_pptx"        # "editable_pptx" | "visual_slide_pptx"
    ppt_pages: int | None = None
    aspect_ratio: str | None = None        # None | "1:1" | "3:4" | "4:3" | "9:16" | "16:9"
    resolution: str = "1K"                 # "1K" | "2K"
    reference_images: list[Path] = field(default_factory=list)
    enable_critic: bool = True
    enable_color_rules: bool = True
    enable_v0_v1_compare: bool = False     # 默认 False 兼容旧单测；可在插件配置按需开启
    max_refinements: int = 1
    style_hint: str | None = None
    output_gif: bool = False
    image_channel: str | None = None
    job_id: str | None = None
    deadline_ts: float | None = None
    edit_v0_enabled_providers: tuple[str, ...] = ()
    visual_ppt_max_deck_retries: int = 2
    budget_context: Any | None = None
    creative_single_shot: bool = False
    style_command: str | None = None
    protected_job_dirs: tuple[str, ...] = ()


@dataclass(slots=True)
class HarnessResult:
    job_id: str
    job_dir: Path
    final_image_path: Path | None
    status: str                            # PASS | PASS_AFTER_EDIT | SAFETY_BLOCKED | PPT_DONE | PLAN_INCOMPLETE
    category: str
    render_track: str
    template_id: str
    aspect_ratio: str
    resolution: str
    spec: dict[str, Any]
    final_pptx_path: Path | None = None
    final_pptx_name: str = ""
    v0_verdict: dict[str, Any] | None = None
    v1_verdict: dict[str, Any] | None = None
    compare_verdict: dict[str, Any] | None = None
    selected_version: str = "v0"
    image_model_used: str = ""
    style_profile_id: str = ""
    layout_engine: str = ""
    color_rule_mode: str = ""
    color_palette_id: str = ""
    total_elapsed_sec: float = 0.0
    step_timings: dict[str, float] = field(default_factory=dict)
    user_notice: str = ""
    partial_completed: bool = False
    planned_pages: int = 0
    completed_pages: int = 0
    failed_pages: list[int] = field(default_factory=list)

    def to_report_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["job_dir"] = str(self.job_dir)
        d["final_image_path"] = str(self.final_image_path) if self.final_image_path else None
        d["final_pptx_path"] = str(self.final_pptx_path) if self.final_pptx_path else None
        return d


class ImageHarnessEngine:
    def __init__(
        self,
        *,
        client: Any,
        jobs_root: Path | str = Path(__file__).resolve().parent / ".runtime" / "jobs",
        kb_root: Path | str = DEFAULT_KB_ROOT,
        metrics_logger: MetricsLogger | None = None,
        followup_ttl_sec: int = 1800,
    ):
        self.client = client
        self.jobs_root = Path(jobs_root)
        self.kb_root = Path(kb_root)
        self.kb_router = _load_kb_router(self.kb_root)
        self.metrics_logger = metrics_logger
        self.followup_ttl_sec = max(60, min(86400, int(followup_ttl_sec or 1800)))

    async def _emit_metrics(self, entry: dict[str, Any]) -> None:
        if self.metrics_logger is None:
            return
        try:
            await asyncio.to_thread(self.metrics_logger.record, entry)
        except Exception:
            pass

    @staticmethod
    def _is_non_fallback_error(exc: Exception) -> bool:
        """安全拦截与配置/凭据错误绝不走静默兜底。"""
        if getattr(exc, "safety_blocked", False):
            return True
        if getattr(exc, "config_error", False):
            return True
        if getattr(exc, "error_category", "") in {"safety", "auth"}:
            return True
        if getattr(exc, "status", None) == 401:
            return True
        name = type(exc).__name__
        return "ConfigError" in name

    @staticmethod
    def _supports_before_submit(fn: Any) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        return "before_submit" in sig.parameters

    async def _invoke_billable_generation(
        self,
        *,
        fn: Any,
        kwargs: dict[str, Any],
        budget_ctx: Any | None,
        op_id: str | None = None,
        job_id: str = "",
        stage: str = "",
        use_reserved: bool,
        abort_event: asyncio.Event | None = None,
    ) -> Any:
        """统一提交前原子记账边界：为每个实际操作分配唯一内部编号，duplicate=True 严禁继续发起请求。"""
        if abort_event is not None and abort_event.is_set():
            raise asyncio.CancelledError()
        committed = False
        clean_op = str(op_id or "").strip()
        if not clean_op:
            if budget_ctx is not None and hasattr(budget_ctx, "next_op_id"):
                clean_op = budget_ctx.next_op_id(job_id or "job", stage or "gen")
            else:
                clean_op = f"{job_id or 'job'}:{stage or 'gen'}:{uuid.uuid4().hex[:8]}"
        effective_op_id = clean_op

        async def _commit_gate() -> None:
            nonlocal committed
            if abort_event is not None and abort_event.is_set():
                raise asyncio.CancelledError()
            if committed:
                raise PolicyDenied(f"检测到重复提交同一生图操作（{effective_op_id}），已阻止再次发起付费请求。")
            if budget_ctx is None:
                committed = True
                return
            consume_fn = budget_ctx.consume_attempt
            try:
                sig = inspect.signature(consume_fn)
                has_reject = "reject_duplicate" in sig.parameters
            except (TypeError, ValueError):
                has_reject = False
            if has_reject:
                res = await asyncio.to_thread(
                    consume_fn, effective_op_id, use_reserved=use_reserved, reject_duplicate=True
                )
            else:
                res = await asyncio.to_thread(consume_fn, effective_op_id, use_reserved=use_reserved)
            if isinstance(res, dict) and res.get("duplicate"):
                raise PolicyDenied(f"检测到重复生图记账编号（{effective_op_id}），已阻止再次发起付费请求。")
            committed = True

        if self._supports_before_submit(fn):
            call_kwargs = dict(kwargs)
            call_kwargs["before_submit"] = _commit_gate
            return await fn(**call_kwargs)
        await _commit_gate()
        return await fn(**kwargs)

    def _infer_aspect_ratio(self, req: HarnessRequest, domain: str) -> str:
        if req.aspect_ratio:
            return req.aspect_ratio
        if domain in ("ppt", "anime"):
            return "16:9"
        if domain == "general":
            return "1:1"
        return "3:4"

    @staticmethod
    def _resolve_explicit_style_override(activation: dict[str, Any]) -> tuple[str, bool]:
        """返回 `(explicit_style, is_unmatched_explicit)`；未命中内置档案时需屏蔽默认商业档案与档案配色。"""
        explicit_style = str(activation.get("explicit_style_requested") or "").strip()
        sel_reason = str(activation.get("style_selection_reason") or "")
        is_unmatched = bool(explicit_style) and not sel_reason.startswith("explicit_style_hint:")
        return explicit_style, is_unmatched

    def _palette_prompt_text(self, activation: dict[str, Any], enable_color_rules: bool) -> str:
        """生成传给 Planner 的自然语言色彩描述（严格零 #HEX，色号仅交由 pptx_builder 使用）。"""
        if not enable_color_rules:
            return "未启用配色库增强，严格按用户原话描述用色，严禁在提示词或画面中写入色号。"
        policy = activation.get("color_policy", "")
        palettes = activation.get("selected_palettes") or []
        profile = activation.get("style_profile") or {}
        explicit_style, is_unmatched_explicit = self._resolve_explicit_style_override(activation)

        if policy == "user_explicit_brand_palette_wins":
            return "【色彩优先级 1 - 品牌配色】用户明确要求符合品牌配色，优先遵循品牌经典视觉色系与干净高对比背景，不要套用无关第三方色卡，勿写任何色号。"
        if policy == "user_explicit_color_or_lighting_wins":
            return "【色彩优先级 1 - 用户显色/光影】用户原话已明确指定光影与色彩氛围，100% 保留用户原氛围，禁止强行覆盖。"
        if policy == "woken_extended_or_primary_matched" and palettes:
            parts: list[str] = []
            for p in palettes[:2]:
                lm = p.get("lightness_mode") or "balanced"
                parts.append(f"- {p['name']}（来自 {p['source_repo']}，明暗倾向：{lm}）")
            return (
                "【色彩优先级 2 - 点名色板家族】请用自然中文颜色名称体现以下参考色板气质与高对比角色分配，"
                "严禁在生图提示词或画面中写入任何井号色号或英文色名：\n" + "\n".join(parts)
            )
        if policy == "style_profile_palette" and profile.get("color_prompt_zh") and not is_unmatched_explicit:
            color_zh = _strip_hex_codes(str(profile["color_prompt_zh"]))
            return (
                f"【色彩优先级 3 - 风格档案内置配色（{profile.get('display_name', '')}）】"
                f"{color_zh}（仅用自然语言颜色名描述，严禁出现井号色号）。"
            )
        if is_unmatched_explicit:
            return f"用户已显式指定风格「{explicit_style}」，色彩与光影氛围严格服从该风格及用户原话，严禁写入井号色号。"
        return "未匹配特定第三方色板，保持画面干净协调与用户原话一致，严禁写入井号色号。"

    def _style_profile_prompt_block(self, activation: dict[str, Any]) -> tuple[str, str]:
        """返回 `(positive_block, internal_avoid_note)`；控制精简字数避免 Token 膨胀。"""
        _, is_unmatched_explicit = self._resolve_explicit_style_override(activation)
        if is_unmatched_explicit:
            return "", ""
        profile = activation.get("style_profile")
        if not isinstance(profile, dict) or not profile:
            return "", ""
        name = str(profile.get("display_name") or profile.get("profile_id") or "")
        vis = _strip_hex_codes(str(profile.get("visual_direction_zh") or ""))
        typo = _strip_hex_codes(str(profile.get("typography_feel_zh") or ""))
        slops = _clean_str_list(profile.get("critic_slop_checks"))

        pos = f"【风格档案：{name}】画面方向：{vis}"
        if typo:
            pos += f" 字感气质：{typo}"
        avoid_note = ""
        if slops:
            avoid_note = (
                "【内部规划避坑参考（仅用于你构思时主动绕开，严禁把“不要xxx”否定句直接写进最终生图提示词，以免反向激活）】：\n- "
                + "\n- ".join(slops[:4])
            )
        return pos, avoid_note

    def _spatial_optics_prompt_blocks(self, activation: dict[str, Any]) -> tuple[str, str, str]:
        """返回 `(planner_note, critic_hard_note, critic_soft_note)`；未命中空间/光学关键词时全为空串。"""
        card = activation.get("spatial_optics_card")
        if not isinstance(card, dict) or not card.get("matched_ids"):
            return "", "", ""
        rules = card.get("planner_rules") or []
        rule_parts = []
        for item in rules[:3]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            guidance = _strip_hex_codes(str(item.get("guidance") or "").strip())
            if guidance:
                rule_parts.append(f"（{title}）{guidance}" if title else guidance)
        matched_ids = set(str(x) for x in (card.get("matched_ids") or []))
        hand_schema_tip = ""
        if "mirror_reflection" in matched_ids:
            hand_schema_tip = (
                "\n   - （可选字段 `optics_hand_check`）若画面含人物手部反射/倒影，请在输出 JSON 中附带："
                "{\"surface\":\"vertical_mirror|horizontal_water\",\"subject_facing\":\"camera|mirror\","
                "\"active_hand\":\"left|right\",\"screen_side\":\"left|right|center\","
                "\"reach_dir\":\"right|left|up|down|camera|mirror\","
                "\"palm_facing\":\"camera|mirror|left|right|up|down\",\"thumb_dir\":\"auto\","
                "\"held_object\":\"器物名\"}，由本机做精确反射矩阵硬算；若为纯风景/静物无人像请填 `null`。"
            )
        planner_note = (
            "【空间与光学物理核对卡（按需激活，正向落地，零井号色号）】：\n   - "
            + "\n   - ".join(rule_parts)
            + hand_schema_tip
            if rule_parts
            else ""
        )
        hard_items = _clean_str_list(card.get("critic_hard_checks"))
        soft_items = _clean_str_list(card.get("critic_soft_checks"))
        critic_hard_note = (
            f"\n- 【空间/光学/手部专项硬错核验（按需激活）】：{json.dumps(hard_items, ensure_ascii=False)}"
            if hard_items
            else ""
        )
        critic_soft_note = (
            f"\n- 【微缩/景深物理观察项（仅记入影子记录 taste_fail_items，不因主观审美触发硬错重绘）】：{json.dumps(soft_items, ensure_ascii=False)}"
            if soft_items
            else ""
        )
        return planner_note, critic_hard_note, critic_soft_note

    def _apply_handedness_precheck(
        self,
        *,
        activation: dict[str, Any],
        plan_data: dict[str, Any],
        base_prompt: str,
        job_dir: Path,
        timings: dict[str, float],
    ) -> str:
        """命中镜面/水面核对卡且含有效人物手部描述时，本机用反射矩阵硬算手性与朝向并追加约束。"""
        card = activation.get("spatial_optics_card")
        matched_ids = set(str(x) for x in ((card or {}).get("matched_ids") or [])) if isinstance(card, dict) else set()
        if "mirror_reflection" not in matched_ids or not isinstance(plan_data, dict):
            return base_prompt
        t0 = time.perf_counter()
        try:
            computed = compute_mirror_handedness(plan_data.get("optics_hand_check"))
        except Exception as exc:
            (job_dir / "optics_precheck.json").write_text(
                json.dumps({"degraded": True, "error": type(exc).__name__}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return base_prompt
        if not computed:
            return base_prompt
        timings["optics_handedness_precheck"] = round(time.perf_counter() - t0, 5)
        (job_dir / "optics_precheck.json").write_text(
            json.dumps(computed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        constraint = _strip_hex_codes(
            str(computed.get("painter_constraint_zh") or computed.get("prompt_constraint_zh") or "").strip()
        )
        if not constraint or constraint in base_prompt:
            return base_prompt
        return f"{base_prompt}\n{constraint}"

    def _build_global_style_lock(self, activation: dict[str, Any], enable_color_rules: bool) -> str:
        """为整图版 PPT 构造每页共享的正向视觉风格锁（零否定词、零 #HEX）。"""
        profile = activation.get("style_profile") or {}
        explicit_style, is_unmatched_explicit = self._resolve_explicit_style_override(activation)
        parts: list[str] = []
        if is_unmatched_explicit:
            parts.append(f"整套演示文稿统一采用用户显式指定的「{explicit_style}」视觉风格")
        elif profile:
            parts.append(f"整套演示文稿统一采用「{profile.get('display_name', '')}」视觉系统")
            vis = _strip_hex_codes(str(profile.get("visual_direction_zh") or ""))
            if vis:
                parts.append(vis)
            typo = _strip_hex_codes(str(profile.get("typography_feel_zh") or ""))
            if typo:
                parts.append(typo)
        if enable_color_rules:
            policy = activation.get("color_policy", "")
            if policy == "style_profile_palette" and profile.get("color_prompt_zh") and not is_unmatched_explicit:
                parts.append(_strip_hex_codes(str(profile["color_prompt_zh"])))
            elif policy == "user_explicit_color_or_lighting_wins":
                markers = activation.get("explicit_color_markers") or []
                if markers:
                    parts.append(f"全套严格保持用户指定的「{'、'.join(markers)}」光影与色系")
            elif policy == "user_explicit_brand_palette_wins":
                parts.append("全套严格保持品牌经典色系与干净高对比背景")
        return "；".join(p.strip("；。") for p in parts if p.strip())

    def _resolve_effective_image_model(self, image_channel: str | None) -> tuple[str | None, str]:
        """解析传入画师接口的显式模型覆盖值与最终生效模型 ID。"""
        has_resolver = hasattr(self.client, "resolve_image_model")
        resolved_override = (
            self.client.resolve_image_model(image_channel)
            if (image_channel and has_resolver)
            else None
        )
        if resolved_override:
            return resolved_override, str(resolved_override)
        if has_resolver:
            try:
                eff = self.client.resolve_image_model(None)
                if eff:
                    return None, str(eff)
            except Exception:
                pass
        cfg = getattr(self.client, "config", None)
        img_cfg = getattr(cfg, "image", None)
        eff = str(getattr(img_cfg, "model", "") or getattr(cfg, "image_model", "") or "")
        return None, eff

    def _is_creative_single_shot_active(
        self,
        *,
        req: HarnessRequest,
        domain: str,
        has_refs: bool,
        effective_img_model: str,
    ) -> bool:
        if (
            not req.creative_single_shot
            or req.mode != "generate"
            or req.editable_poster
            or req.output_gif
            or has_refs
            or bool(req.reference_images)
            or domain not in ("general", "anime")
        ):
            return False
        img_prov = str(getattr(getattr(getattr(self.client, "config", None), "image", None), "provider", "") or "").strip().lower()
        if img_prov not in CREATIVE_SINGLE_SHOT_ALLOWED_PROVIDERS:
            return False
        return effective_img_model.strip().lower() in CREATIVE_SINGLE_SHOT_ALLOWED_MODELS

    def _creative_palette_prompt_text(
        self,
        activation: dict[str, Any],
        enable_color_rules: bool,
        *,
        user_prompt: str = "",
    ) -> str:
        """试点专用色彩提示：涉及黑白/无彩/灰度时下发统一条件式色彩保护并屏蔽无关预设色板，由大脑自行判断整体与局部范围。"""
        if not enable_color_rules:
            return "未启用配色库增强，严格按用户原话描述用色，严禁在提示词或画面中写入色号。"
        explicit_style = str(activation.get("explicit_style_requested") or "").strip()
        markers = [str(x).strip() for x in (activation.get("explicit_color_markers") or []) if str(x).strip()]
        if _has_monochrome_related_cue(
            user_prompt,
            explicit_style=explicit_style,
            explicit_color_markers=markers,
        ):
            return CREATIVE_MONOCHROME_CONDITIONAL_PALETTE_NOTE
        base = self._palette_prompt_text(activation, enable_color_rules)
        if activation.get("color_policy") == "woken_extended_or_primary_matched":
            return base + "\n以上色板仅作气氛参考；若与用户明确指定的媒介、色调或禁色要求冲突，一律服从用户原话。"
        return base

    def _extract_creative_kb_note(self, activation: dict[str, Any]) -> str:
        """仅从知识库提取与当前无参考图构图/光影直接相关的精简短要点，绝不 dump 整份模板 JSON。"""
        dp = activation.get("domain_payload") or {}
        tips: list[str] = []
        tone = dp.get("activated_tone")
        if isinstance(tone, dict):
            lc = tone.get("lighting_and_composition")
            if isinstance(lc, dict):
                for k in ("Composition", "Lighting"):
                    raw_val = _strip_hex_codes(str(lc.get(k) or "")).replace("\n", " ").strip()
                    if raw_val:
                        tips.append(raw_val[:120])
        tpls = dp.get("matched_templates") or []
        if isinstance(tpls, list) and tpls and isinstance(tpls[0], dict):
            guidance = tpls[0].get("guidance") or []
            zh_items = [
                _strip_hex_codes(str(g)).strip()
                for g in guidance
                if isinstance(g, str)
                and any("\u4e00" <= ch <= "\u9fff" for ch in g)
                and "参考图" not in g
                and "reference" not in g.lower()
            ]
            for item in zh_items[:2]:
                if item and item not in tips:
                    tips.append(item[:100])
        if not tips:
            return ""
        return "【构图与光影参考要点（仅按需吸收，服从用户媒介与原话）】：\n   - " + "\n   - ".join(tips[:3])

    def _build_image_planner_sys(
        self,
        activation: dict[str, Any],
        *,
        has_refs: bool,
        editable_poster: bool,
        enable_color_rules: bool,
        creative_single_shot: bool = False,
        user_prompt: str = "",
        has_style_command: bool = False,
    ) -> str:
        optics_planner_note, _, _ = self._spatial_optics_prompt_blocks(activation)
        explicit_style, is_unmatched_explicit = self._resolve_explicit_style_override(activation)
        if creative_single_shot and not editable_poster and not has_refs and activation.get("domain") in ("general", "anime"):
            palette_text = self._creative_palette_prompt_text(activation, enable_color_rules, user_prompt=user_prompt)
            kb_creative_note = self._extract_creative_kb_note(activation)
            explicit_style_clause = (
                f"【用户显式风格/媒介最高权】：用户显式指定「{explicit_style}」，请严格以该风格的视觉语言、媒介质感与构图落地，不被默认模板覆盖。"
                if explicit_style
                else ""
            )
            if has_style_command:
                explicit_style_clause += CREATIVE_STYLE_COMMAND_CLAUSE
            return compose_image_planner_prompt(
                activation=activation,
                has_refs=has_refs,
                editable_poster=editable_poster,
                palette_text=palette_text,
                pos_style="",
                avoid_note="",
                optics_planner_note=optics_planner_note,
                explicit_style_clause=explicit_style_clause,
                creative_single_shot=True,
                kb_creative_note=kb_creative_note,
            )

        palette_text = self._palette_prompt_text(activation, enable_color_rules)
        pos_style, avoid_note = self._style_profile_prompt_block(activation)
        explicit_style_clause = (
            f"【用户显式风格最高权】：用户显式指定风格「{explicit_style}」，请严格以该风格的视觉语言、媒介质感与构图落地，不被默认模板覆盖。"
            if is_unmatched_explicit
            else ""
        )
        return compose_image_planner_prompt(
            activation=activation,
            has_refs=has_refs,
            editable_poster=editable_poster,
            palette_text=palette_text,
            pos_style=pos_style,
            avoid_note=avoid_note,
            optics_planner_note=optics_planner_note,
            explicit_style_clause=explicit_style_clause,
        )

    def _build_image_critic_sys(
        self,
        activation: dict[str, Any],
        *,
        has_refs: bool,
        text_free: bool,
        shadow_taste: bool = True,
        ref_count: int = 0,
    ) -> str:
        domain = activation["domain"]
        dp = activation.get("domain_payload") or {}
        qa_list = dp.get("qa_checklist") or []
        univ = activation.get("universal_qa_checks") or []
        fix_dirs = dp.get("single_retry_fix_directions") or []
        profile = activation.get("style_profile") or {}
        slop_checks = _clean_str_list(profile.get("critic_slop_checks")) if (shadow_taste and isinstance(profile, dict)) else []
        _, optics_critic_hard, optics_critic_soft = self._spatial_optics_prompt_blocks(activation)
        eff_ref_cnt = ref_count if ref_count > 0 else (1 if has_refs else 0)

        if text_free:
            ref_order_note = (
                f"（图序说明：前 {eff_ref_cnt} 张为原参考图（允许含原文字），第 {eff_ref_cnt + 1} 张为本次生成的无字成图，请仅核查最后一张成图是否存在多余文字。）"
                if eff_ref_cnt > 0
                else ""
            )
            focus = (
                f"【纯视觉无字图专项硬错核验】{ref_order_note}：1）检查生成成图是否干净无明显可见文字（不得出现中文、英文字母、数字、Logo文字、水印或伪文字涂鸦）；"
                "2）画面构图、光影与主体结构是否自然完整无明显畸变（海报底图需留意上下文字叠放区，PPT 封面与内容配图只需主体饱满无明显文字即可）。"
            )
        elif eff_ref_cnt > 0:
            focus = (
                f"【参考图对比硬错核验】：前 {eff_ref_cnt} 张为原参考图，第 {eff_ref_cnt + 1} 张为本次生成图，"
                "请综合全部参考图检查：1）用户要求修改或组合的部分是否到位；2）参考图人物五官/发型/服饰或主体结构是否走样；3）有无手部/肢体/文字穿帮。"
            )
        elif domain == "anime":
            focus = "【动漫硬错核验】：1）人物五官、手部五指及（若用户描述了武器/道具）武器数量与握持是否穿帮；2）景别与画面节奏是否忠实于用户原话；3）是否保留用户指定的光影色调。"
        elif domain == "general":
            focus = (
                "【通用纯图硬错核验】：1）核对用户原话要求的主体、体型特征、数量与位置关系是否完整准确；"
                "2）若预期可见文字为空（`[]`），检查画面是否被误画成带主标题/副标题/落款/边框的海报排版或出现多余文字/水印（若是则算硬错）；"
                "若用户明确要求了文字，核对文字清晰无错漏；"
                "3）检查有无明显的肢体/腿脚/手指/五官畸变穿帮，以及是否误印井号色号或元词。"
            )
        else:
            focus = "【海报/信息图硬错核验】：1）中英文文字是否清晰准确无乱码/错别字/漏字；2）是否误印了井号色号或“做一张/高级感”元词；3）是否把举办地址错画成大门实景照；4）文字对比度是否清晰可读。"

        taste_block = ""
        if shadow_taste and domain not in ("anime", "general") and profile and not has_refs:
            p_name = profile.get("display_name") or "当前风格"
            taste_block = (
                f"\n- 【影子记录项（仅统计不触发重绘）】：对照选定风格「{p_name}」检查是否出现风格偏离或专属俗套"
                f"（{json.dumps(slop_checks, ensure_ascii=False)}），写入 `style_drift_items` 与 `taste_fail_items`，"
                "**切勿把纯主观审美/风格偏离写进 `hard_fail_items`**。"
            )

        roi_note = ""
        roi_schema = ""
        if optics_critic_hard:
            roi_note = (
                "\n- 【可选局部放大复检框 `inspect_rois`】：若全图初审暂时判 `passed=true`，但画面包含小尺寸镜面/倒影、"
                "执笔/持物手部或靠垫压合接缝等易漏细节，请返回最多 2 个归一化坐标框 `[x1, y1, x2, y2]`（0~1），"
                "由本机裁切 1:1 放大图做二次细查；若已判 `passed=false` 或无小细节疑点请返回 `[]`。"
            )
            roi_schema = ", \"inspect_rois\": [{\"label\": \"mirror|hand|contact\", \"box\": [0.0, 0.0, 0.0, 0.0]}]"

        return (
            "你是视觉成品回检门禁。请严格区分「硬错（hard_fail_items）」与「审美/风格影子记录（taste_fail_items / style_drift_items）」。\n"
            "仅当存在真实硬错时才设 `passed=false` 并填写 `retry_ops`（优先对原提示词做最小片段 `replace` 与正向 `append`，严禁删除预期可见文字或用户指定光影色彩，严禁写入井号色号）：\n"
            f"- 通用核验：{json.dumps(univ, ensure_ascii=False)}\n"
            f"- 赛道核验：{json.dumps(qa_list, ensure_ascii=False)}\n"
            f"- {focus}"
            f"{optics_critic_hard}"
            f"{optics_critic_soft if shadow_taste else ''}"
            f"{roi_note}"
            f"{taste_block}\n"
            f"- 修正方向参考：{json.dumps(fix_dirs, ensure_ascii=False)}\n"
            "- `hard_fail_items` 每项必须按对象输出，并严格区分 `scope`：`local` 仅限局部小区域缺陷（如单字错别字/漏字、单手多指或握姿穿帮、局部水印/色号误印、镜中局部倒影细节错误）；"
            "`global` 为整体构图、主体走样、核心场景错误、全局光影/画风严重偏移或大面积崩坏。\n\n"
            "输出严格 JSON：\n"
            "{\"passed\": true/false, \"hard_fail_items\": [{\"item\": \"具体硬错描述\", \"scope\": \"local|global\", \"fix\": \"最小定点修正指令\"}], "
            "\"style_drift_items\": [...], \"taste_fail_items\": [...], "
            f"\"retry_ops\": {{\"replace\": [{{\"find\": \"原提示词中引发硬错的短句\", \"with\": \"正向修正后的短句\"}}], \"append\": [\"正向补充修正项\"]}}{roi_schema}}}"
        )

    async def _compare_v0_v1(
        self,
        *,
        job_dir: Path,
        tag: str,
        v0_path: Path,
        v1_path: Path,
        clean_refs: list[Path],
        expected_texts: list[str],
        text_free: bool,
        user_prompt: str,
        timings: dict[str, float],
        optics_hard_checks: list[str] | None = None,
        target_defects: list[str] | None = None,
        zoom_rois: list[dict[str, Any]] | None = None,
    ) -> tuple[Path, str, dict[str, Any]]:
        """随机顺序多模态硬错对比：双向兼容新旧 schema，支持 Zoom ROI 同框裁切对比，异常或畸形响应降级交付 v1。"""
        order = ["v0", "v1"] if _SYS_RNG.random() < 0.5 else ["v1", "v0"]
        img_a = v0_path if order[0] == "v0" else v1_path
        img_b = v1_path if order[0] == "v0" else v0_path
        critic_refs = await asyncio.to_thread(_prepare_critic_ref_images, clean_refs, job_dir) if clean_refs else []
        imgs: list[Path] = [*critic_refs, img_a, img_b] if critic_refs else [img_a, img_b]

        roi_extra_note = ""
        if zoom_rois:
            try:
                crops_a = await asyncio.to_thread(crop_inspect_rois, img_a, zoom_rois, job_dir, tag=f"{tag}_cmpA", max_rois=1)
                crops_b = await asyncio.to_thread(crop_inspect_rois, img_b, zoom_rois, job_dir, tag=f"{tag}_cmpB", max_rois=1)
                if crops_a and crops_b:
                    imgs.extend([crops_a[0]["path"], crops_b[0]["path"]])
                    roi_extra_note = " 最后两张依次为图 A 与图 B 的同区域 1:1 局部放大切片，请重点结合放大图核查细节缺陷。"
            except Exception:
                pass

        ref_n = len(critic_refs)
        ref_note = (
            f"前 {ref_n} 张是原参考图，第 {ref_n + 1} 张是图 A，第 {ref_n + 2} 张是图 B。{roi_extra_note}"
            if ref_n > 0
            else f"第 1 张是图 A，第 2 张是图 B。{roi_extra_note}"
        )
        optics_list = _clean_str_list(optics_hard_checks)
        optics_note = (
            f" 此外，本次同步启用了空间/光学/手部专项硬错核验，请一并逐项客观核查：{json.dumps(optics_list, ensure_ascii=False)}。"
            if optics_list
            else ""
        )
        t_defects = _clean_str_list(target_defects)
        defect_note = (
            f" 重点核验缺陷清单：{json.dumps(t_defects, ensure_ascii=False)}。"
            if t_defects
            else ""
        )
        mode_note = (
            "本任务要求纯视觉无字底图：任何中文、英文字母、数字、Logo文字或伪文字涂鸦都算硬错。"
            if text_free
            else "硬错仅限：错别字/乱码/漏字、预期可见文字为空却擅自出现海报标题或多余文字水印、误印井号色号或元词、手部/肢体/武器穿帮、参考图人物/主体走样、文字糊到不可读。"
        ) + optics_note + defect_note
        if t_defects:
            cmp_schema = (
                "输出严格 JSON：{\"image_a\": {\"target_defects_present\": [...], \"other_hard_errors\": [...]}, "
                "\"image_b\": {\"target_defects_present\": [...], \"other_hard_errors\": [...]}, "
                "\"summary\": \"一句话客观说明\"}"
            )
        else:
            cmp_schema = (
                "输出严格 JSON：{\"image_a_hard_errors\": [...], \"image_b_hard_errors\": [...], \"summary\": \"一句话客观说明\"}"
            )
        sys_p = (
            "你是双图硬错对比裁判。请勿按主观喜好评判“哪张更好看”，只需客观、分别列出图 A 与图 B 存在的真实硬性缺陷清单。"
            f"{ref_note}{mode_note}\n"
            f"{cmp_schema}"
        )
        usr_p = (
            f"用户需求：{user_prompt}\n"
            f"预期可见文字：{json.dumps(expected_texts, ensure_ascii=False)}"
        )
        try:
            res = await self.client.generate_json(
                system_prompt=sys_p,
                user_prompt=usr_p,
                images=imgs,
                temperature=0.1,
                timeout_sec=45.0,
                allow_retry=False,
            )
            timings[f"compare_{tag}"] = res.elapsed_sec
            data = res.data if isinstance(res.data, dict) else None
            has_new = (
                isinstance(data, dict)
                and isinstance(data.get("image_a"), dict)
                and isinstance(data.get("image_b"), dict)
                and isinstance(data["image_a"].get("target_defects_present"), list)
                and isinstance(data["image_b"].get("target_defects_present"), list)
            )
            has_old = (
                isinstance(data, dict)
                and isinstance(data.get("image_a_hard_errors"), list)
                and isinstance(data.get("image_b_hard_errors"), list)
            )
            if not has_new and not has_old:
                report = {
                    "order": order,
                    "compare_degraded": True,
                    "error": "MalformedComparePayload",
                    "winner": "v1",
                    "reason": "compare_malformed_fallback_v1",
                }
                (job_dir / f"compare_{tag}.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                return v1_path, "v1", report
            assert isinstance(data, dict)
            if has_new:
                a_t = _clean_str_list(data["image_a"].get("target_defects_present"))
                a_o = _clean_str_list(data["image_a"].get("other_hard_errors"))
                b_t = _clean_str_list(data["image_b"].get("target_defects_present"))
                b_o = _clean_str_list(data["image_b"].get("other_hard_errors"))
                v0_t, v0_o = (a_t, a_o) if order[0] == "v0" else (b_t, b_o)
                v1_t, v1_o = (b_t, b_o) if order[0] == "v0" else (a_t, a_o)
                v0_errs = v0_t + v0_o
                v1_errs = v1_t + v1_o
                if v0_t or v1_t:
                    winner = "v1" if (len(v1_t) < len(v0_t) and len(v1_o) <= len(v0_o)) else "v0"
                    reason = "targeted_defects_fixed" if winner == "v1" else "tie_or_not_improved_keep_v0"
                else:
                    winner = "v1" if len(v1_errs) < len(v0_errs) else "v0"
                    reason = "fewer_hard_errors" if len(v1_errs) != len(v0_errs) else "tie_keep_v0"
            else:
                err_a = _clean_str_list(data.get("image_a_hard_errors"))
                err_b = _clean_str_list(data.get("image_b_hard_errors"))
                v0_errs = err_a if order[0] == "v0" else err_b
                v1_errs = err_b if order[0] == "v0" else err_a
                winner = "v1" if len(v1_errs) < len(v0_errs) else "v0"
                reason = "fewer_hard_errors" if len(v1_errs) != len(v0_errs) else "tie_keep_v0"
            report = {
                "order": order,
                "v0_hard_errors": v0_errs,
                "v1_hard_errors": v1_errs,
                "v0_error_count": len(v0_errs),
                "v1_error_count": len(v1_errs),
                "winner": winner,
                "reason": reason,
                "summary": str(data.get("summary") or ""),
            }
            (job_dir / f"compare_{tag}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return (v1_path if winner == "v1" else v0_path), winner, report
        except Exception as exc:
            if self._is_non_fallback_error(exc):
                raise
            # 异常降级交付 v1（不丢图、不计熔断）
            report = {
                "order": order,
                "compare_degraded": True,
                "error": type(exc).__name__,
                "winner": "v1",
                "reason": "compare_error_fallback_v1",
            }
            (job_dir / f"compare_{tag}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v1_path, "v1", report

    async def _generate_and_single_check_image(
        self,
        *,
        job_dir: Path,
        tag: str,
        prompt: str,
        user_prompt: str = "",
        aspect_ratio: str,
        resolution: str = "1K",
        activation: dict[str, Any],
        clean_refs: list[Path],
        expected_texts: list[str],
        text_free: bool,
        enable_critic: bool,
        shadow_taste: bool = True,
        enable_compare: bool = False,
        max_refinements: int,
        timings: dict[str, float],
        image_model: str | None = None,
        budget: JobBudget | None = None,
        is_primary: bool = True,
        edit_v0_enabled_providers: tuple[str, ...] = (),
        budget_ctx: Any | None = None,
        abort_event: asyncio.Event | None = None,
        creative_single_shot: bool = False,
        preserve_lossless_refs: set[Path] | frozenset[Path] | None = None,
        edit_transport_mode: str = "reference_image",
        edit_state: dict[str, Any] | list[dict[str, Any]] | None = None,
        markup_spec: dict[str, Any] | None = None,
        mask_path: Path | None = None,
        source_asset_meta: dict[str, Any] | None = None,
        enabled_advanced_modes: set[str] | frozenset[str] | None = None,
        out_meta: dict[str, Any] | None = None,
    ) -> tuple[Path, str, dict[str, Any] | None, dict[str, Any] | None]:
        """核心单图闭环：生图 v0 -> 检查 1 次（异常降级放行 v0）-> 仅硬错触发最多 1 次 v1 -> 可选 v0/v1 硬错二选一。"""
        try:
            return await self._generate_and_single_check_image_impl(
                job_dir=job_dir,
                tag=tag,
                prompt=prompt,
                user_prompt=user_prompt,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                activation=activation,
                clean_refs=clean_refs,
                expected_texts=expected_texts,
                text_free=text_free,
                enable_critic=enable_critic,
                shadow_taste=shadow_taste,
                enable_compare=enable_compare,
                max_refinements=max_refinements,
                timings=timings,
                image_model=image_model,
                budget=budget,
                is_primary=is_primary,
                edit_v0_enabled_providers=edit_v0_enabled_providers,
                budget_ctx=budget_ctx,
                abort_event=abort_event,
                creative_single_shot=creative_single_shot,
                preserve_lossless_refs=preserve_lossless_refs,
                edit_transport_mode=edit_transport_mode,
                edit_state=edit_state,
                markup_spec=markup_spec,
                mask_path=mask_path,
                source_asset_meta=source_asset_meta,
                enabled_advanced_modes=enabled_advanced_modes,
                out_meta=out_meta,
            )
        finally:
            if is_primary and budget is not None:
                budget.release_primary_reserve()

    async def _generate_and_single_check_image_impl(
        self,
        *,
        job_dir: Path,
        tag: str,
        prompt: str,
        user_prompt: str = "",
        aspect_ratio: str,
        resolution: str = "1K",
        activation: dict[str, Any],
        clean_refs: list[Path],
        expected_texts: list[str],
        text_free: bool,
        enable_critic: bool,
        shadow_taste: bool = True,
        enable_compare: bool = False,
        max_refinements: int,
        timings: dict[str, float],
        image_model: str | None = None,
        budget: JobBudget | None = None,
        is_primary: bool = True,
        edit_v0_enabled_providers: tuple[str, ...] = (),
        budget_ctx: Any | None = None,
        abort_event: asyncio.Event | None = None,
        creative_single_shot: bool = False,
        preserve_lossless_refs: set[Path] | frozenset[Path] | None = None,
        edit_transport_mode: str = "reference_image",
        edit_state: dict[str, Any] | list[dict[str, Any]] | None = None,
        markup_spec: dict[str, Any] | None = None,
        mask_path: Path | None = None,
        source_asset_meta: dict[str, Any] | None = None,
        enabled_advanced_modes: set[str] | frozenset[str] | None = None,
        out_meta: dict[str, Any] | None = None,
    ) -> tuple[Path, str, dict[str, Any] | None, dict[str, Any] | None]:
        tag = _sanitize_path_token(tag, "img")
        clean_gen_prompt = _strip_hex_codes(prompt)
        img_prov_name = str(
            getattr(getattr(getattr(self.client, "config", None), "image", None), "provider", "") or ""
        ).strip().lower()
        eff_model_for_guard = image_model or str(
            getattr(getattr(getattr(self.client, "config", None), "image", None), "model", "") or ""
        ).strip()
        if edit_transport_mode != "reference_image" or markup_spec or mask_path or edit_state:
            validate_edit_transport_request(
                provider=img_prov_name,
                model=eff_model_for_guard,
                edit_transport_mode=edit_transport_mode,
                reference_images=clean_refs or None,
                mask_path=mask_path,
                markup_spec=markup_spec,
                edit_state=edit_state,
                source_asset_meta=source_asset_meta,
                enabled_advanced_modes=enabled_advanced_modes,
            )
        gen_kwargs_v0: dict[str, Any] = {
            "prompt": clean_gen_prompt,
            "reference_images": clean_refs or None,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
        }
        if image_model:
            gen_kwargs_v0["model"] = image_model
        gen_fn = self.client.generate_image
        if preserve_lossless_refs and _supports_kwarg(gen_fn, "preserve_lossless_refs"):
            gen_kwargs_v0["preserve_lossless_refs"] = preserve_lossless_refs
        if edit_transport_mode != "reference_image" and _supports_kwarg(gen_fn, "edit_transport_mode"):
            gen_kwargs_v0["edit_transport_mode"] = edit_transport_mode
        if edit_state and _supports_kwarg(gen_fn, "edit_state"):
            gen_kwargs_v0["edit_state"] = edit_state
        if markup_spec and _supports_kwarg(gen_fn, "markup_spec"):
            gen_kwargs_v0["markup_spec"] = markup_spec
        if mask_path and _supports_kwarg(gen_fn, "mask_path"):
            gen_kwargs_v0["mask_path"] = mask_path
        if source_asset_meta and _supports_kwarg(gen_fn, "source_asset_meta"):
            gen_kwargs_v0["source_asset_meta"] = source_asset_meta
        if enabled_advanced_modes is not None and _supports_kwarg(gen_fn, "enabled_advanced_modes"):
            gen_kwargs_v0["enabled_advanced_modes"] = enabled_advanced_modes
        res_v0 = await self._invoke_billable_generation(
            fn=gen_fn,
            kwargs=gen_kwargs_v0,
            budget_ctx=budget_ctx,
            job_id=job_dir.name,
            stage=f"{tag}:v0",
            use_reserved=True,
            abort_event=abort_event,
        )
        timings[f"generate_{tag}_v0"] = res_v0.elapsed_sec
        v0_path = job_dir / f"{tag}_v0.png"
        v0_path.write_bytes(res_v0.image_bytes)
        v0_meta = {
            "mime_type": str(getattr(res_v0, "mime_type", "") or "image/png"),
            "model": str(getattr(res_v0, "model", "") or eff_model_for_guard),
            "provider": img_prov_name,
            "edit_state": getattr(res_v0, "edit_state", None),
        }
        if out_meta is not None:
            out_meta.clear()
            out_meta.update(v0_meta)

        if not enable_critic or (budget is not None and not budget.can_afford("critic")):
            return v0_path, "v0", None, None

        critic_refs = await asyncio.to_thread(_prepare_critic_ref_images, clean_refs, job_dir) if clean_refs else []
        critic_images = [*critic_refs, v0_path] if critic_refs else [v0_path]
        try:
            critic_res = await self.client.generate_json(
                system_prompt=self._build_image_critic_sys(
                    activation,
                    has_refs=bool(critic_refs),
                    text_free=text_free,
                    shadow_taste=shadow_taste,
                    ref_count=len(critic_refs),
                ),
                user_prompt=(
                    f"用户原始需求：{user_prompt or clean_gen_prompt}\n"
                    f"生成提示词：{clean_gen_prompt}\n"
                    f"预期可见文字：{json.dumps(expected_texts, ensure_ascii=False)}"
                ),
                images=critic_images,
                temperature=0.1,
                timeout_sec=45.0,
                allow_retry=False,
            )
            timings[f"critic_{tag}_v0"] = critic_res.elapsed_sec
            verdict = dict(critic_res.data or {})
        except Exception as exc:
            if self._is_non_fallback_error(exc):
                if abort_event is not None:
                    abort_event.set()
                raise
            verdict = {"passed": True, "critic_degraded": True, "error": type(exc).__name__}
            err_cat = str(getattr(exc, "error_category", "") or "").strip()
            if err_cat:
                verdict["error_category"] = err_cat
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        should_retry, shadow_flagged = _should_retry_from_verdict(verdict)
        verdict["shadow_taste_flagged"] = shadow_flagged
        if (not _is_verdict_passed(verdict)) and (not should_retry):
            verdict["unclassified_fail"] = True

        optics_card = activation.get("spatial_optics_card")
        optics_hard_checks = (
            _clean_str_list(optics_card.get("critic_hard_checks"))
            if isinstance(optics_card, dict)
            else []
        )

        # 初审通过但命中了空间/光学/手部硬错卡且返回了合法 ROI 时，本机裁切 1:1 放大图复检 1 次（fail-open）
        raw_rois = verdict.get("inspect_rois")
        zoom_triggered_rois: list[dict[str, Any]] | None = None
        if (
            not should_retry
            and max_refinements >= 1
            and optics_hard_checks
            and isinstance(raw_rois, list)
            and raw_rois
            and (budget is None or budget.can_afford("zoom"))
        ):
            try:
                t_crop = time.perf_counter()
                zoom_crops = await asyncio.to_thread(crop_inspect_rois, v0_path, raw_rois, job_dir, tag=tag, max_rois=2)
                if zoom_crops:
                    timings[f"crop_{tag}_v0"] = round(time.perf_counter() - t_crop, 4)
                    crop_desc = "；".join(
                        f"第 {idx + 1} 张为「{c['label']}」局部放大（原图归一化框 {c['box_norm']}）"
                        for idx, c in enumerate(zoom_crops)
                    )
                    zoom_sys = (
                        "你是局部 1:1 放大复检门禁。输入图片是从成品图中裁切出的关键细节放大切片。"
                        "请**仅**核查以下真实物理/结构硬错，严禁因主观审美吹毛求疵或写入井号色号：\n"
                        f"- 专项硬错核验：{json.dumps(optics_hard_checks, ensure_ascii=False)}\n"
                        "仅当在放大图中肉眼确认存在明显硬错（如手指数量错误/剪刀夹笔/反手拧腕、镜中掌心手背拧反、"
                        "镜中人物高度明显违背遮挡、倒影左右错乱、靠枕多余部件等）时才设 `passed=false` 并给出最小 `retry_ops`。\n"
                        "输出严格 JSON：{\"passed\": true/false, \"hard_fail_items\": [{\"item\": \"具体硬错描述\", \"scope\": \"local|global\", \"fix\": \"最小定点修正指令\"}], "
                        "\"retry_ops\": {\"replace\": [{\"find\": \"...\", \"with\": \"...\"}], \"append\": [\"...\"]}, "
                        "\"summary\": \"一句话结论\"}"
                    )
                    zoom_res = await self.client.generate_json(
                        system_prompt=zoom_sys,
                        user_prompt=(
                            f"切片说明：{crop_desc}\n"
                            f"用户原始需求：{user_prompt or clean_gen_prompt}\n"
                            f"原生成提示词：{clean_gen_prompt}"
                        ),
                        images=[c["path"] for c in zoom_crops],
                        temperature=0.1,
                        timeout_sec=45.0,
                        allow_retry=False,
                    )
                    timings[f"critic_{tag}_v0_zoom"] = zoom_res.elapsed_sec
                    zdata = dict(zoom_res.data or {})
                    zdata["rois"] = [
                        {k: (str(v) if isinstance(v, Path) else v) for k, v in c.items()}
                        for c in zoom_crops
                    ]
                    (job_dir / f"critic_{tag}_v0_zoom.json").write_text(
                        json.dumps(zdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                    )
                    z_hard = _normalize_hard_items(zdata.get("hard_fail_items"))
                    z_passed = _is_verdict_passed(zdata)
                    verdict["zoom_critic_checked"] = True
                    verdict["zoom_critic_roi_count"] = len(zoom_crops)
                    if (not z_passed) and z_hard:
                        verdict["passed"] = False
                        merged_struct = _normalize_hard_items(verdict.get("hard_fail_items")) + z_hard
                        verdict["hard_fail_items_structured"] = merged_struct
                        verdict["hard_fail_items"] = _hard_texts(merged_struct)
                        if isinstance(zdata.get("retry_ops"), dict):
                            verdict["retry_ops"] = zdata["retry_ops"]
                        verdict["zoom_critic_triggered_retry"] = True
                        zoom_triggered_rois = raw_rois
                        should_retry = True
            except Exception as exc:
                if self._is_non_fallback_error(exc):
                    if abort_event is not None:
                        abort_event.set()
                    raise
                verdict["zoom_critic_degraded"] = True
                verdict["zoom_critic_error"] = type(exc).__name__

        can_retry = bool(should_retry and max_refinements >= 1)
        if can_retry and budget is not None:
            if not budget.can_afford("v1") or not budget.try_consume_retry(is_primary=is_primary):
                can_retry = False
                verdict["retry_skipped_by_budget"] = True
        verdict["retry_triggered"] = can_retry
        if creative_single_shot and should_retry and not can_retry:
            verdict["retry_suppressed_by_single_shot"] = True

        if not can_retry:
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        norm_hard = _normalize_hard_items(verdict.get("hard_fail_items_structured") or verdict.get("hard_fail_items"))
        img_prov = str(getattr(getattr(getattr(self.client, "config", None), "image", None), "provider", "") or "").strip().lower()
        supports_edit = bool(
            hasattr(self.client, "supports_edit_v0")
            and self.client.supports_edit_v0(image_model)
        )
        use_edit_v0 = (
            bool(norm_hard)
            and all(x.get("scope") == "local" for x in norm_hard)
            and supports_edit
            and img_prov in {p.strip().lower() for p in edit_v0_enabled_providers}
        )
        if use_edit_v0:
            fixes = [x.get("fix") or x.get("item") for x in norm_hard if (x.get("fix") or x.get("item"))]
            retry_prompt = _strip_hex_codes(
                f"基于第一张图仅做局部定点修正：{'；'.join(fixes)}。严禁改动其余构图、主体姿态、背景与整体色调。"
            )
            retry_strategy = "edit_v0_local"
            lost_anchors: list[str] = []
            v1_refs: list[Path] | None = [v0_path, *clean_refs[:3]]
        else:
            retry_prompt, retry_strategy, lost_anchors = _build_controlled_retry_prompt(
                orig_prompt=clean_gen_prompt,
                verdict=verdict,
                expected_texts=expected_texts,
                explicit_color_markers=list(activation.get("explicit_color_markers") or []),
            )
            v1_refs = clean_refs or None

        verdict["retry_strategy"] = retry_strategy
        verdict["lost_anchors_recovered"] = lost_anchors
        verdict["resolved_retry_prompt"] = retry_prompt
        (job_dir / f"critic_{tag}_v0.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        try:
            gen_kwargs_v1: dict[str, Any] = {
                "prompt": retry_prompt,
                "reference_images": v1_refs,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
            }
            if image_model:
                gen_kwargs_v1["model"] = image_model
            res_v1 = await self._invoke_billable_generation(
                fn=self.client.generate_image,
                kwargs=gen_kwargs_v1,
                budget_ctx=budget_ctx,
                job_id=job_dir.name,
                stage=f"{tag}:v1",
                use_reserved=False,
                abort_event=abort_event,
            )
        except PolicyDenied:
            verdict = {**verdict, "retry_skipped_by_global_budget": True}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None
        except Exception as exc:
            if self._is_non_fallback_error(exc):
                if abort_event is not None:
                    abort_event.set()
                raise
            verdict = {**verdict, "v1_degraded": True, "v1_error": type(exc).__name__}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        timings[f"generate_{tag}_v1"] = res_v1.elapsed_sec
        v1_path = job_dir / f"{tag}_v1.png"
        v1_path.write_bytes(res_v1.image_bytes)
        v1_meta = {
            "mime_type": str(getattr(res_v1, "mime_type", "") or "image/png"),
            "model": str(getattr(res_v1, "model", "") or eff_model_for_guard),
            "provider": img_prov_name,
            "edit_state": getattr(res_v1, "edit_state", None),
        }

        if enable_compare and (budget is None or budget.can_afford("compare")):
            best_path, winner, cmp_report = await self._compare_v0_v1(
                job_dir=job_dir,
                tag=tag,
                v0_path=v0_path,
                v1_path=v1_path,
                clean_refs=clean_refs,
                expected_texts=expected_texts,
                text_free=text_free,
                user_prompt=user_prompt or clean_gen_prompt,
                timings=timings,
                optics_hard_checks=optics_hard_checks,
                target_defects=_hard_texts(norm_hard),
                zoom_rois=zoom_triggered_rois,
            )
            if out_meta is not None:
                out_meta.clear()
                out_meta.update(v1_meta if winner == "v1" else v0_meta)
            return best_path, winner, verdict, cmp_report

        if out_meta is not None:
            out_meta.clear()
            out_meta.update(v1_meta)
        return v1_path, "v1", verdict, None

    async def _run_ppt_job(
        self,
        *,
        req: HarnessRequest,
        clean_prompt: str,
        job_id: str,
        job_dir: Path,
        timings: dict[str, float],
    ) -> HarnessResult:
        activation = self.kb_router.match_and_activate(
            clean_prompt,
            has_reference_image=False,
            pptx_mode=req.ppt_mode,
            domain_override="ppt",
            style_hint=req.style_hint,
        )
        (job_dir / "activation.json").write_text(
            json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        dp = activation.get("domain_payload") or {}
        profile = activation.get("style_profile") or {}
        profile_id = str(profile.get("profile_id") or "")
        layout_params = profile.get("pptx_layout_params") or {}
        pos_style, avoid_note = self._style_profile_prompt_block(activation)
        palette_text = self._palette_prompt_text(activation, req.enable_color_rules)
        palette_roles = resolve_palette_roles(
            activation.get("selected_palettes"),
            style_profile_roles=profile.get("palette_roles") if activation.get("color_policy") == "style_profile_palette" else None,
        )
        matched_style = dp.get("matched_slide_style") or {}
        style_do = "；".join((matched_style.get("do") or [])[:3])
        style_excerpt = _strip_hex_codes(str(matched_style.get("excerpt") or ""))

        explicit_style, is_unmatched_explicit = self._resolve_explicit_style_override(activation)
        explicit_style_clause = (
            f"【用户显式风格最高权】：用户显式指定风格「{explicit_style}」，全套演示文稿严格按该风格表现，不被默认模板覆盖。"
            if is_unmatched_explicit
            else ""
        )

        job_t0 = time.perf_counter()
        if req.ppt_mode == "visual_slide_pptx":
            # 整页视觉大片模式：严格上限 6 页，注入全局风格锁；逐页关闭审美重绘与 v0/v1 二选一
            accepted_pages = min(max(1, int(req.ppt_pages)), 6) if req.ppt_pages else None
            target_pages = accepted_pages or 5
            style_lock = self._build_global_style_lock(activation, req.enable_color_rules)
            sys_prompt = (
                "你是视觉大片演示文稿策划师（整页图模式）。请根据用户主题规划演示大纲。\n"
                f"1. 【页数要求】：严格规划 {target_pages} 页（上限不超过 6 页）。\n"
                f"2. 【全局视觉风格锁（全套每页必须一致）】：{style_lock}\n"
                + (f"2b. {explicit_style_clause}\n" if explicit_style_clause else "")
                + (f"3. 【原仓风格要点】：{style_excerpt}" + (f"；建议：{style_do}" if style_do else "") + "\n" if (style_excerpt and not is_unmatched_explicit) else "")
                + f"4. {palette_text}\n"
                + (f"5. {avoid_note}\n" if avoid_note else "")
                + "6. 【输出规范】：每页 `image_prompt` 使用正向具体的视觉描述，严禁写入井号色号或否定句堆砌，每页文字精炼易读。\n"
                + f"7. {SAFETY_POLICY_CLAUSE}\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"deck_title\": \"简短文件名\", "
                "\"slides\": [{\"title\": \"...\", \"image_prompt\": \"完整的16:9幻灯片画面提示词\", \"speaker_notes\": \"...\"}]}"
            )
            plan_res = await self.client.generate_json(
                system_prompt=sys_prompt,
                user_prompt=f"PPT 主题与要求：{clean_prompt}",
                temperature=0.2,
            )
            timings["plan_ppt"] = plan_res.elapsed_sec
            plan_data = _normalize_plan_dict(plan_res.data)
            (job_dir / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if plan_data.get("safety_blocked"):
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category="ppt", render_track="visual_slide_pptx",
                    template_id="visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                    spec=plan_data, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice="请求内容未通过安全审查。",
                )
            slides_raw = _normalize_slides_list(plan_data.get("slides"))[:target_pages]
            if not slides_raw or (accepted_pages is not None and len(slides_raw) < accepted_pages):
                if accepted_pages is not None:
                    diff = accepted_pages - len(slides_raw)
                    p_notice = (
                        f"规划页数不足：本次按模式上限核定 {accepted_pages} 页，模型仅规划出 {len(slides_raw)} 页"
                        f"（缺少 {diff} 页）。已停止生成，未发起任何生图请求，任务次数已退回，请重试或精简需求。"
                    )
                else:
                    p_notice = "规划结果为空，未能生成有效大纲。已停止生成，未发起任何生图请求，任务次数已退回，请重试。"
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category="ppt", render_track="visual_slide_pptx",
                    template_id="visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                    spec=plan_data, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=p_notice,
                    planned_pages=accepted_pages or 0, completed_pages=0,
                )
            plan_data["slides"] = slides_raw

            if req.budget_context is not None:
                await asyncio.to_thread(req.budget_context.reserve_initial, len(slides_raw))

            cap = _clamp_visual_ppt_deck_retries(req.visual_ppt_max_deck_retries)
            deck_retries = 0 if (req.max_refinements < 1 or cap <= 0) else min(cap, len(slides_raw))
            min_to = self.client.min_image_timeout_sec() if hasattr(self.client, "min_image_timeout_sec") else 120.0
            budget = JobBudget(
                paid_retries_left=deck_retries,
                reserved_primary_retries=1 if deck_retries >= 1 else 0,
                deadline_ts=req.deadline_ts,
                min_image_timeout_sec=min_to,
            )
            sem = asyncio.Semaphore(2)
            abort_event = asyncio.Event()
            lock_tag = str(profile.get("display_name") or "")

            async def _gen_visual_slide(idx_s: int, sl: dict[str, Any]) -> tuple[int, Path | None, str, Exception | None, str]:
                raw_sp = _strip_hex_codes(str(sl.get("image_prompt") or sl.get("title") or clean_prompt))
                if style_lock and (not lock_tag or lock_tag not in raw_sp):
                    locked_prompt = f"【整套共享视觉风格（第 {idx_s+1}/{len(slides_raw)} 页）】{style_lock}\n【本页画面】{raw_sp}"
                else:
                    locked_prompt = raw_sp
                async with sem:
                    if abort_event.is_set():
                        raise asyncio.CancelledError()
                    if idx_s > 0 and not budget.can_afford("optional_slide"):
                        return idx_s, None, "", None, "时间预算不足"
                    try:
                        img_p, _, _, _ = await self._generate_and_single_check_image(
                            job_dir=job_dir,
                            tag=f"slide_{idx_s+1}",
                            prompt=locked_prompt,
                            user_prompt=f"{clean_prompt} - 第{idx_s+1}页 {sl.get('title', '')}",
                            aspect_ratio="16:9",
                            resolution=req.resolution,
                            activation=activation,
                            clean_refs=[],
                            expected_texts=[str(sl.get("title") or "")],
                            text_free=False,
                            enable_critic=req.enable_critic,
                            shadow_taste=False,
                            enable_compare=False,
                            max_refinements=req.max_refinements,
                            timings=timings,
                            budget=budget,
                            is_primary=(idx_s == 0),
                            edit_v0_enabled_providers=req.edit_v0_enabled_providers,
                            budget_ctx=req.budget_context,
                            abort_event=abort_event,
                        )
                        return idx_s, img_p, str(sl.get("speaker_notes") or ""), None, ""
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if self._is_non_fallback_error(exc) or isinstance(exc, PolicyDenied):
                            abort_event.set()
                            raise
                        reason = "生成超时" if ("timeout" in str(exc).lower() or isinstance(exc, TimeoutError) or getattr(exc, "status", None) == 504) else "生成失败"
                        return idx_s, None, "", exc, reason

            results_raw = await _gather_cancel_on_fatal(
                [_gen_visual_slide(i, sl) for i, sl in enumerate(slides_raw)],
                abort_event=abort_event,
            )
            slide_imgs: list[Path] = []
            notes_list: list[str] = []
            failed_pages: list[int] = []
            failed_reasons: list[str] = []
            last_slide_exc: Exception | None = None
            for idx_r, r_item in enumerate(results_raw):
                if isinstance(r_item, Exception):
                    raise r_item
                idx_s, img_p, note_s, err, fail_reason = r_item
                if img_p is not None:
                    slide_imgs.append(img_p)
                    notes_list.append(note_s)
                else:
                    if err is not None:
                        last_slide_exc = err
                    pno = idx_s + 1
                    failed_pages.append(pno)
                    failed_reasons.append(f"原第 {pno} 页{fail_reason or '生成异常'}")
            if not slide_imgs:
                raise (last_slide_exc or RuntimeError("整图版 PPT 全部页面均生成失败"))
            fname = _safe_filename(str(plan_data.get("deck_title") or "演示文稿"), ".pptx")
            pptx_path = job_dir / fname
            await asyncio.to_thread(
                build_visual_fullbleed_deck_pptx,
                pptx_path,
                slide_images=slide_imgs,
                speaker_notes=notes_list,
            )
            wall_s = round(time.perf_counter() - job_t0, 2)
            notice = (
                f"原计划 {len(slides_raw)} 页，已交付 {len(slide_imgs)} 页。{'；'.join(failed_reasons)}，已跳过。"
                if failed_pages
                else ""
            )
            res = HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=slide_imgs[0],
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PPT_DONE", category="ppt", render_track="visual_slide_pptx",
                template_id=profile_id or "visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, selected_version="v0", style_profile_id=profile_id,
                color_rule_mode=activation.get("color_policy", ""),
                color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
                total_elapsed_sec=wall_s, step_timings=timings, user_notice=notice,
                partial_completed=bool(failed_pages),
                planned_pages=len(slides_raw),
                completed_pages=len(slide_imgs),
                failed_pages=failed_pages,
            )
            write_resume_manifest(job_dir, {
                "job_id": job_id, "render_track": "visual_slide_pptx", "domain": "ppt",
                "aspect_ratio": "16:9", "resolution": req.resolution, "image_channel": req.image_channel,
                "style_profile_id": profile_id, "color_policy": activation.get("color_policy", ""),
                "original_prompt": clean_prompt,
                "request": {
                    "kind": "ppt", "mode": "ppt", "category_hint": "ppt", "ppt_mode": "visual_slide_pptx",
                    "ppt_pages": req.ppt_pages, "aspect_ratio": "16:9", "resolution": req.resolution,
                    "style_hint": req.style_hint, "image_channel": req.image_channel,
                },
                "files": {"final_image_file": slide_imgs[0].name, "final_pptx_file": pptx_path.name, "final_pptx_name": fname},
            })
            await self._emit_metrics({
                "mode": "ppt_visual", "domain": "ppt", "style_profile_id": profile_id,
                "color_policy": activation.get("color_policy", ""), "paid_image_calls": len(slide_imgs),
                "degraded_flags": ["visual_slide_partial_skip"] if failed_pages else [],
                "wall_elapsed_sec": wall_s, "step_timings": timings, "status": res.status,
            })
            return res

        # 默认：杂志级原生可编辑 .pptx 模式（路线 A：封面大片 + 内页真实配图 + 7 种版式 + 无白罩遮挡）
        layouts_avail = [
            "title_cover",
            "metrics_big_numbers",
            "split_image_text",
            "two_column_split",
            "bento_grid",
            "agenda_overview",
            "timeline_or_closing",
        ]
        pref_layouts = layout_params.get("preferred_layouts") or layouts_avail[1:-1]
        planned_pages = req.ppt_pages or 6
        target_visual_cnt = 0 if planned_pages <= 1 else (1 if planned_pages <= 3 else 2)
        matched_strategy = dp.get("matched_strategy")
        strat_hint = ""
        if isinstance(matched_strategy, dict):
            s_name = matched_strategy.get("strategy_name") or matched_strategy.get("name") or ""
            s_desc = matched_strategy.get("description") or matched_strategy.get("structure") or matched_strategy.get("flow") or ""
            if s_name or s_desc:
                strat_hint = f"叙事策略参考：{s_name} {str(s_desc)[:120]}".strip()

        sys_prompt = (
            "你是顶级商业演示策划与可编辑 PPTX 架构师。请规划一套**有真实视觉冲击力、色彩干净活泼、内容扎实、绝不单调苍白**的可编辑演示文稿。\n"
            f"1. 【页数与版式节奏】：{'严格 ' + str(req.ppt_pages) + ' 页' if req.ppt_pages else '6-8 页（默认 6 页左右）'}；\n"
            f"   - 第 1 页用 `title_cover`（左侧自动叠加深色标题面板，右侧 55% 完整露出封面大片）；\n"
            f"   - 内页优先交替选用 {pref_layouts}，**严禁相邻两页重复同版式**；"
            + (f"其中必须安排 **{target_visual_cnt} 页** `split_image_text`（左图右文/右图左文图文混排，并绑定 `image_id` 与 `image_caption`；若为 2 页请尽量错开不相邻，如用数据/双栏/Bento 隔开）；\n" if target_visual_cnt > 0 else "\n")
            + "   - 多页时最后 1 页用 `timeline_or_closing`（3～5 个落地阶段会自动排成带箭头的横向路线图；1～2 项会排成封底致谢页）。\n"
            + (f"2. {explicit_style_clause}\n" if explicit_style_clause else (f"2. {pos_style}" + (f"（原仓要点：{style_do}）" if style_do else "") + "\n" if pos_style else ""))
            + (f"   {strat_hint}\n" if strat_hint else "")
            + "3. 【高清无字视觉资产（内页背景由程序原生绘制，把生图额度全部用来画真正精彩的场景大片；正向视觉描述，严禁写入井号色号）】：\n"
            "   - `cover_bg_prompt`：16:9 **饱满、有真实场景感、色彩明快且光影高级的封面摄影/艺术插画大片**（例如自然阳光洒入的活力现代空间/产品/主题场景），"
            "主体视觉焦点偏向画面右侧 55%，左侧 45% 相对简洁柔和；**严禁画成几乎空白的纯白墙面**；画面内所有招牌/器物/屏幕保持纯色无文字、无水印；\n"
            + (
                f"   - `content_images`：规划 **{target_visual_cnt} 张** 4:3 高清无字内页内容配图（`id` 为 `img_1`、`img_2`），"
                "分别紧扣对应 `split_image_text` 页面的核心业务场景（画风、光线与色调和封面统一，色彩饱满耐看、绝无文字/招牌字/Logo/水印）。\n"
                if target_visual_cnt > 0
                else "   - `content_images`：返回空数组 `[]`。\n"
            )
            + f"4. {palette_text}\n"
            + "5. 【文案饱满且精炼（告别大卡片里只躺一句话，同时防止溢出）】：\n"
            "   - 主标题 ≤ 16 字、副标题 ≤ 28 字；卡片 `heading` **直接写业务短标题（≤ 12 字），严禁写“左栏｜/右栏｜/第1栏”等布局前缀**；\n"
            "   - 每个 item 推荐带 `tag`（2～5 字短徽章，如 `基本盘`/`增长极`/`Q1`/`核心`）与 **`bullets`（2～3 条实质要点，每条 12～26 字）**；\n"
            "   - `metrics_big_numbers` 的 items 用 `{metric, label, tag, desc}`（用户未提供真实数字时用 `［待填］` 占位，切勿编造虚假业绩；仅当有真实百分比时才附 `bar_pct`）；\n"
            "   - **每页内页必须写 1 句有力度的 `footer` 核心结论（≤ 28 字）**，将渲染在底部洞察条；详细口播稿放进 `speaker_notes`。\n"
            + (f"6. {avoid_note}\n" if avoid_note else "")
            + f"7. {SAFETY_POLICY_CLAUSE}\n"
            + "\n输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"deck_title\": \"简短文件名\", \"cover_bg_prompt\": \"...\", "
            "\"content_images\": [{\"id\": \"img_1\", \"caption\": \"简短图注\", \"prompt\": \"4:3 高清无字场景配图提示词\"}], "
            "\"slides\": [{\"layout\": \"title_cover|metrics_big_numbers|split_image_text|two_column_split|bento_grid|agenda_overview|timeline_or_closing\", "
            "\"section_tag\": \"01 · 章节名\", \"title\": \"...\", \"subtitle\": \"...\", "
            "\"image_id\": \"img_1（仅 split_image_text 填写）\", \"image_caption\": \"...\", "
            "\"items\": [{\"tag\": \"短徽章\", \"heading\": \"业务标题\", \"bullets\": [\"要点1\", \"要点2\", \"要点3\"]}], "
            "\"footer\": \"本页核心结论\", \"speaker_notes\": \"...\"}]}"
        )
        plan_res = await self.client.generate_json(
            system_prompt=sys_prompt,
            user_prompt=f"PPT 主题与要求：{clean_prompt}",
            temperature=0.2,
        )
        timings["plan_ppt"] = plan_res.elapsed_sec
        plan_data = _normalize_plan_dict(plan_res.data)
        (job_dir / "plan.json").write_text(json.dumps(plan_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if plan_data.get("safety_blocked"):
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=None,
                status="SAFETY_BLOCKED", category="ppt", render_track="editable_pptx",
                template_id="editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, style_profile_id=profile_id,
                total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings, user_notice="请求内容未通过安全审查。",
            )

        accepted_ed_pages = min(max(1, int(req.ppt_pages)), 15) if req.ppt_pages else None
        max_ed_pages = accepted_ed_pages or 8
        slides_list = _normalize_slides_list(plan_data.get("slides"))[:max_ed_pages]
        if not slides_list or (accepted_ed_pages is not None and len(slides_list) < accepted_ed_pages):
            if accepted_ed_pages is not None:
                diff = accepted_ed_pages - len(slides_list)
                p_notice = (
                    f"规划页数不足：本次按模式上限核定 {accepted_ed_pages} 页，模型仅规划出 {len(slides_list)} 页"
                    f"（缺少 {diff} 页）。已停止生成，未发起任何生图请求，任务次数已退回，请重试或精简需求。"
                )
            else:
                p_notice = "规划结果为空，未能生成有效大纲。已停止生成，未发起任何生图请求，任务次数已退回，请重试。"
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=None, final_pptx_path=None,
                status="PLAN_INCOMPLETE", category="ppt", render_track="editable_pptx",
                template_id="editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, style_profile_id=profile_id,
                total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings, user_notice=p_notice,
                planned_pages=accepted_ed_pages or 0, completed_pages=0,
            )
        plan_data["slides"] = slides_list

        referenced_ids = {
            str(sl.get("image_id") or "").strip()
            for sl in slides_list
            if str(sl.get("image_id") or "").strip()
        }
        raw_assets = plan_data.get("content_images") if isinstance(plan_data.get("content_images"), list) else []
        # 提前消除重复原始编号歧义：同一 raw_aid 至多保留 1 个有效槽位（空 prompt 允许被后续同名有效项替换）
        all_raw_by_id: dict[str, dict[str, Any]] = {}
        for asset in raw_assets:
            if not isinstance(asset, dict):
                continue
            aid = str(asset.get("id") or "").strip()
            if not aid:
                continue
            if aid not in all_raw_by_id:
                all_raw_by_id[aid] = asset
            else:
                prev_prompt = str(all_raw_by_id[aid].get("prompt") or "").strip()
                cur_prompt = str(asset.get("prompt") or "").strip()
                if not prev_prompt and cur_prompt:
                    all_raw_by_id[aid] = asset
        matched_unique_assets = [asset for aid, asset in all_raw_by_id.items() if aid in referenced_ids]
        filtered_assets = matched_unique_assets[:target_visual_cnt]
        truncated_asset_ids = {
            str(a.get("id") or "").strip() for a in matched_unique_assets[target_visual_cnt:] if str(a.get("id") or "").strip()
        }

        initial_img_need = 1 + sum(1 for a in filtered_assets if str(a.get("prompt") or "").strip())
        if req.budget_context is not None:
            await asyncio.to_thread(req.budget_context.reserve_initial, initial_img_need)

        min_to = self.client.min_image_timeout_sec() if hasattr(self.client, "min_image_timeout_sec") else 120.0
        ed_retries = 1 if req.max_refinements >= 1 else 0
        ed_budget = JobBudget(
            paid_retries_left=ed_retries,
            reserved_primary_retries=ed_retries,
            deadline_ts=req.deadline_ts,
            min_image_timeout_sec=min_to,
        )
        ed_sem = asyncio.Semaphore(2)
        abort_event = asyncio.Event()

        cover_prompt = str(
            plan_data.get("cover_bg_prompt")
            or f"16:9 阳光明媚的现代高端商业场景摄影大片，主题围绕{clean_prompt}，色彩饱满自然、木质与绿植光影层次丰富，主体偏向画面右侧，纯视觉无任何文字。"
        ).strip()

        async def _gen_cover() -> tuple[Path, str, dict[str, Any] | None, dict[str, Any] | None, bool, str]:
            async with ed_sem:
                if abort_event.is_set():
                    raise asyncio.CancelledError()
                try:
                    c_bg, c_ver, c_crit, c_cmp = await self._generate_and_single_check_image(
                        job_dir=job_dir, tag="cover_bg", prompt=cover_prompt, user_prompt=f"{clean_prompt}（封面高清大片，纯视觉无字）",
                        aspect_ratio="16:9", resolution=req.resolution,
                        activation=activation, clean_refs=[], expected_texts=[], text_free=True,
                        enable_critic=req.enable_critic, shadow_taste=True,
                        enable_compare=req.enable_v0_v1_compare,
                        max_refinements=req.max_refinements, timings=timings,
                        budget=ed_budget, is_primary=True,
                        edit_v0_enabled_providers=req.edit_v0_enabled_providers,
                        budget_ctx=req.budget_context,
                        abort_event=abort_event,
                    )
                    return c_bg, c_ver, c_crit, c_cmp, False, ""
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._is_non_fallback_error(exc) or isinstance(exc, PolicyDenied):
                        abort_event.set()
                        raise
                    fb_bg = await asyncio.to_thread(
                        generate_gradient_fallback_cover, job_dir / "cover_bg_fallback.png", palette_roles
                    )
                    return fb_bg, "fallback", None, None, True, "提示：封面图生成遇到上游临时异常，已自动采用配色渐变封面兜底并完成整份 PPT 排版。"

        async def _gen_asset(idx_a: int, asset: dict[str, Any]) -> tuple[str, str, Path | None, str]:
            raw_aid = str(asset.get("id") or f"img_{idx_a + 1}").strip()
            # 分配稳定唯一的内部槽位标签，彻底避免 img.1 与 img1 或中文名清洗后重名/覆盖/少记账
            slot_tag = f"visual_asset_{idx_a + 1}"
            aprompt = str(asset.get("prompt") or "").strip()
            if not aprompt:
                return raw_aid, slot_tag, None, "empty_prompt"
            async with ed_sem:
                if abort_event.is_set():
                    raise asyncio.CancelledError()
                if not ed_budget.can_afford("optional_visual"):
                    return raw_aid, slot_tag, None, "time_budget"
                try:
                    vis_path, _, _, _ = await self._generate_and_single_check_image(
                        job_dir=job_dir,
                        tag=slot_tag,
                        prompt=aprompt,
                        user_prompt=f"{clean_prompt}（内页配图 {idx_a + 1}：{asset.get('caption', '')}，纯视觉无字）",
                        aspect_ratio="4:3",
                        resolution=req.resolution,
                        activation=activation,
                        clean_refs=[],
                        expected_texts=[],
                        text_free=True,
                        enable_critic=req.enable_critic,
                        shadow_taste=True,
                        enable_compare=req.enable_v0_v1_compare,
                        max_refinements=req.max_refinements,
                        timings=timings,
                        budget=ed_budget,
                        is_primary=False,
                        edit_v0_enabled_providers=req.edit_v0_enabled_providers,
                        budget_ctx=req.budget_context,
                        abort_event=abort_event,
                    )
                    return raw_aid, slot_tag, vis_path, "ok"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._is_non_fallback_error(exc) or isinstance(exc, PolicyDenied):
                        abort_event.set()
                        raise
                    try:
                        (job_dir / f"{slot_tag}_error.txt").write_text(
                            f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
                        )
                    except OSError:
                        pass
                    is_to = (
                        "timeout" in str(exc).lower()
                        or isinstance(exc, TimeoutError)
                        or getattr(exc, "status", None) == 504
                    )
                    return raw_aid, slot_tag, None, ("timeout" if is_to else "gen_failed")

        gathered = await _gather_cancel_on_fatal(
            [_gen_cover(), *(_gen_asset(i, a) for i, a in enumerate(filtered_assets))],
            abort_event=abort_event,
        )
        cover_bg, cover_ver, cover_critic, cover_cmp, cover_is_fallback, cover_notice = gathered[0]
        slide_visuals: dict[str, Path] = {}
        asset_status: dict[str, str] = {}
        for raw_aid, _slot_tag, vis_path, status_code in gathered[1:]:
            if raw_aid:
                asset_status[raw_aid] = status_code
            if vis_path is not None and vis_path.is_file() and raw_aid:
                # 仅按精确原始编号映射，绝不写入清洗后的同名键覆盖其他配图
                slide_visuals[raw_aid] = vis_path

        # 以最终实际页面需求为准，逐页核对 split_image_text 是否真实具备独立配图
        missing_visual_entries: list[tuple[int, str]] = []
        for pno, sl in enumerate(slides_list, start=1):
            if str(sl.get("layout") or "").strip() != "split_image_text":
                continue
            iid = str(sl.get("image_id") or "").strip()
            feat_path = slide_visuals.get(iid) if iid else slide_visuals.get(f"slide_{pno}")
            if feat_path is not None and feat_path.is_file():
                continue
            if not iid:
                reason = "未指定配图编号"
            elif iid in asset_status:
                sc = asset_status[iid]
                if sc == "empty_prompt":
                    reason = "配图提示词为空"
                elif sc == "time_budget":
                    reason = "剩余时间不足已跳过"
                elif sc == "timeout":
                    reason = "配图生成失败（超时）"
                else:
                    reason = "配图生成失败"
            elif iid in truncated_asset_ids:
                reason = "超出单次内页配图上限未生成"
            elif iid in all_raw_by_id:
                raw_p = str(all_raw_by_id[iid].get("prompt") or "").strip()
                reason = "配图提示词为空" if not raw_p else "未生成独立配图"
            else:
                reason = "配图清单缺失或引用编号不匹配"
            missing_visual_entries.append((pno, reason))
        missing_visual_pages = [p for p, _ in missing_visual_entries]

        notice_parts: list[str] = []
        if cover_notice:
            notice_parts.append(cover_notice)
        if missing_visual_entries:
            detail_str = "；".join(f"第 {p} 页（{r}）" for p, r in missing_visual_entries)
            if cover_is_fallback:
                notice_parts.append(f"提示：{detail_str}缺少独立配图，且封面已采用渐变兜底，已自动切换为纯文字版式。")
            else:
                notice_parts.append(f"提示：{detail_str}缺少独立配图，已使用封面图片替代。")
        final_ed_notice = "\n".join(notice_parts)

        fname = _safe_filename(str(plan_data.get("deck_title") or "可编辑演示文稿"), ".pptx")
        pptx_path = job_dir / fname
        await asyncio.to_thread(
            build_editable_deck_pptx,
            pptx_path,
            cover_bg_path=cover_bg,
            content_bg_path=None,
            deck_spec=plan_data,
            palette_roles=palette_roles,
            layout_params=layout_params,
            slide_visuals=slide_visuals,
            cover_is_fallback=cover_is_fallback,
        )

        wall_s = round(time.perf_counter() - job_t0, 2)
        res = HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=cover_bg,
            final_pptx_path=pptx_path, final_pptx_name=fname,
            status="PPT_DONE", category="ppt", render_track="editable_pptx",
            template_id=profile_id or "editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
            spec=plan_data, v0_verdict=cover_critic, compare_verdict=cover_cmp,
            selected_version=cover_ver, style_profile_id=profile_id,
            layout_engine="python-pptx",
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
            total_elapsed_sec=wall_s, step_timings=timings, user_notice=final_ed_notice,
            partial_completed=bool(cover_is_fallback or missing_visual_pages),
            planned_pages=len(slides_list),
            completed_pages=len(slides_list),
            failed_pages=[],
        )
        write_resume_manifest(job_dir, {
            "job_id": job_id, "render_track": "editable_pptx", "domain": "ppt",
            "aspect_ratio": "16:9", "resolution": req.resolution, "image_channel": req.image_channel,
            "style_profile_id": profile_id, "color_policy": activation.get("color_policy", ""),
            "original_prompt": clean_prompt, "is_cover_fallback": cover_is_fallback,
            "request": {
                "kind": "ppt", "mode": "ppt", "category_hint": "ppt", "ppt_mode": "editable_pptx",
                "ppt_pages": req.ppt_pages, "aspect_ratio": "16:9", "resolution": req.resolution,
                "style_hint": req.style_hint, "image_channel": req.image_channel,
            },
            "spec": plan_data, "palette_roles": palette_roles, "layout_params": layout_params,
            "files": {"cover_file": cover_bg.name, "asset_files": {k: v.name for k, v in slide_visuals.items()}, "final_pptx_file": pptx_path.name, "final_pptx_name": fname},
        })
        degraded_flags: list[str] = []
        if cover_is_fallback:
            degraded_flags.append("cover_gradient_fallback")
        if missing_visual_pages:
            degraded_flags.append(
                "editable_visual_text_fallback" if cover_is_fallback else "editable_visual_cover_fallback"
            )
        await self._emit_metrics({
            "mode": "ppt_editable", "domain": "ppt", "style_profile_id": profile_id,
            "color_policy": activation.get("color_policy", ""),
            "degraded_flags": degraded_flags,
            "wall_elapsed_sec": wall_s, "step_timings": timings, "status": res.status,
        })
        return res

    async def _run_gif_job(
        self,
        *,
        req: HarnessRequest,
        clean_prompt: str,
        clean_refs: list[Path],
        job_id: str,
        job_dir: Path,
        timings: dict[str, float],
    ) -> HarnessResult:
        has_refs = bool(clean_refs)
        aspect_ratio = req.aspect_ratio or "1:1"
        gif_backend = self.client.resolve_gif_backend() if hasattr(self.client, "resolve_gif_backend") else "codex_subscription"
        if not gif_backend:
            raise ProviderConfigError(
                "当前未配置可用的 GIF 生成后端：请将 gif_provider 设为 openrouter_images_26 / openai_images_26，"
                "或设为 codex_subscription（使用本机已登录的官方 Codex CLI 沙箱合成）。"
            )

        if gif_backend in {"openai_images_26", "openrouter_images_26"}:
            sys_prompt = (
                "你是原生 GIF 动图规划专家。请根据用户需求"
                + ("与已附带的参考原图" if has_refs else "")
                + "输出严格 JSON（严禁写入井号色号）：\n"
                "1. 忠实遵照用户指定的画面主体、风格与循环动作；若用户未指定帧数，默认 frame_count=9（范围 2~16）、frame_duration_ms=200（范围 20~2000，10 的倍数）。\n"
                "2. 在 gif_prompt 中输出清晰、可直接交给原生 GIF 生图模型（GPT Image 2.6）的完整画面与无缝循环动作描述。\n"
                "3. 若涉及暴力、色情或极端违法内容，设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", "
                "\"frame_count\": 9, \"frame_duration_ms\": 200, \"gif_prompt\": \"\"}"
            )
            plan_res = await self.client.generate_json(
                system_prompt=sys_prompt,
                user_prompt=f"用户原始需求：{clean_prompt}\n目标画幅比例：{aspect_ratio}",
                images=clean_refs or None,
                temperature=0.2,
            )
            timings["gif_plan"] = plan_res.elapsed_sec
            plan = plan_res.data if isinstance(plan_res.data, dict) else {}
            (job_dir / "gif_plan.json").write_text(
                json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            if plan.get("safety_blocked"):
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category="gif", render_track="blocked",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=plan, style_profile_id="",
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=str(plan.get("safety_reason") or "请求内容未通过安全复核。"),
                )
            try:
                frame_count = max(2, min(int(plan.get("frame_count") or 9), 16))
            except (TypeError, ValueError):
                frame_count = 9
            try:
                frame_duration_ms = max(20, min(int(round(int(plan.get("frame_duration_ms") or 200) / 10.0) * 10), 2000))
            except (TypeError, ValueError):
                frame_duration_ms = 200
            gif_prompt = _strip_hex_codes(str(plan.get("gif_prompt") or clean_prompt).strip())
            resolved_gif_model = (
                self.client.resolve_image_model(req.image_channel, for_gif=True)
                if (req.image_channel and hasattr(self.client, "resolve_image_model"))
                else None
            )
            gif_call_kwargs: dict[str, Any] = {
                "prompt": gif_prompt,
                "reference_images": clean_refs or None,
                "strategy": "native_api",
                "frame_count": frame_count,
                "frame_duration_ms": frame_duration_ms,
                "aspect_ratio": aspect_ratio,
                "timeout_sec": 240.0,
            }
            if resolved_gif_model:
                gif_call_kwargs["model"] = resolved_gif_model
            if req.budget_context is not None:
                await asyncio.to_thread(req.budget_context.reserve_initial, 1)
            gif_res = await self._invoke_billable_generation(
                fn=self.client.generate_gif,
                kwargs=gif_call_kwargs,
                budget_ctx=req.budget_context,
                job_id=job_dir.name,
                stage="gif_native:v0",
                use_reserved=True,
            )
            timings["gif_native_api"] = gif_res.elapsed_sec
            final_gif = job_dir / "final.gif"
            final_gif.write_bytes(gif_res.image_bytes)
            is_or_gif = gif_backend == "openrouter_images_26"
            return HarnessResult(
                job_id=job_id,
                job_dir=job_dir,
                final_image_path=final_gif,
                status="PASS",
                category="gif",
                render_track="gif_openrouter_26_native" if is_or_gif else "gif_openai_26_native",
                template_id="openrouter_images_26_gif" if is_or_gif else "openai_images_26_gif",
                aspect_ratio=aspect_ratio,
                resolution=req.resolution,
                spec=plan,
                image_model_used=gif_res.model,
                style_profile_id="",
                color_rule_mode="gif_native_api",
                color_palette_id="",
                total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings,
            )

        sys_prompt = (
            "你是循环 GIF 动图规划专家。请根据用户需求"
            + ("与已附带的参考原图" if has_refs else "")
            + "输出严格 JSON（严禁写入井号色号）：\n"
            "1. 【忠实遵照用户动作】：若用户明确指定了具体动作（如眨眼、挥手、摇尾巴、晃饭碗等），"
            "100% 严格按用户指定动作规划，严禁擅自替换或硬塞无关动作；"
            "仅当用户未写明具体动作时，设计自然、克制、Q 弹的小幅无缝循环动作。\n"
            "2. 【策略选择】："
            + (
                "本次有参考原图，strategy 固定设为 \"layered_motion\"（对原图做分层微动并像素级锁死所有原始文字/气泡与背景，不重绘原图）。\n"
                if has_refs
                else (
                    "本次无参考图：若为小幅表情/立绘微动，设 strategy=\"layered_motion\"，在 base_image_prompt 写一张干净完整的单主体高清图（纯视觉无多余标题水印）；"
                    "若为大幅度连续动作（如奔跑、跳舞、翻跟头），设 strategy=\"spritesheet_grid\"，在 base_image_prompt 写一张无边框、无分割线、等距 3x3 九宫格同角色连续动作序列帧（纯色背景、9 格无缝循环）。\n"
                )
            )
            + "3. 【文字与背景锁死】：在 static_regions_hint 中明确指出画面中需要 100% 静止不动的文字、气泡或背景区域。\n"
            "4. 【2D 动画物理铁律（仅在涉及对应动作时生效）】：若涉及眨眼/闭眼，必须固定下眼眶不动、由上眼皮从上往下遮盖闭合，严禁把眼睛向上眼线或眉毛方向压缩！完全闭眼线必须落在原眼眶高度约 65%～80%（偏中下方），上眼皮下移后上方露出的眼窝用周围肤色平滑补底，压在眼眶上的刘海原像素保留在最上层，眉毛保持原位（或仅微沉 1～2px）。若涉及呆毛/尾巴/耳朵/蝴蝶结等小部件摇摆且用户未指定角度，建议采用肉眼清晰可见的自然摆幅（约 ±5°～8°），避免 ±1°～2° 几乎看不出动静。\n"
            "5. 【帧参数】：frame_count 范围 4~16（默认 9），frame_duration_ms 范围 60~400（默认 160）。\n"
            "6. 【安全检查】：若涉及暴力、色情或极端违法内容，设 safety_blocked=true。\n\n"
            "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"strategy\": \"layered_motion\", "
            "\"frame_count\": 9, \"frame_duration_ms\": 160, \"base_image_prompt\": \"\", "
            "\"static_regions_hint\": \"\", \"motion_plan\": \"\"}"
        )
        plan_res = await self.client.generate_json(
            system_prompt=sys_prompt,
            user_prompt=f"用户原始需求：{clean_prompt}\n目标画幅比例：{aspect_ratio}",
            images=clean_refs or None,
            temperature=0.2,
        )
        timings["gif_plan"] = plan_res.elapsed_sec
        plan = plan_res.data if isinstance(plan_res.data, dict) else {}
        (job_dir / "gif_plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        if plan.get("safety_blocked"):
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=None,
                status="SAFETY_BLOCKED", category="gif", render_track="blocked",
                template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                spec=plan, style_profile_id="",
                total_elapsed_sec=round(sum(timings.values()), 2),
                step_timings=timings, user_notice=str(plan.get("safety_reason") or "请求内容未通过安全复核。"),
            )

        raw_strat = str(plan.get("strategy") or "layered_motion").strip()
        strategy = "layered_motion" if has_refs else (
            raw_strat if raw_strat in ("layered_motion", "spritesheet_grid") else "layered_motion"
        )
        try:
            frame_count = max(4, min(int(plan.get("frame_count") or 9), 16))
        except (TypeError, ValueError):
            frame_count = 9
        try:
            frame_duration_ms = max(60, min(int(plan.get("frame_duration_ms") or 160), 400))
        except (TypeError, ValueError):
            frame_duration_ms = 160

        if req.budget_context is not None:
            await asyncio.to_thread(req.budget_context.reserve_initial, 1 if clean_refs else 2)

        if clean_refs:
            gif_refs = clean_refs
        else:
            base_prompt = _strip_hex_codes(str(plan.get("base_image_prompt") or clean_prompt).strip())
            base_res = await self._invoke_billable_generation(
                fn=self.client.generate_image,
                kwargs={
                    "prompt": base_prompt,
                    "reference_images": None,
                    "aspect_ratio": aspect_ratio,
                    "resolution": req.resolution,
                },
                budget_ctx=req.budget_context,
                job_id=job_dir.name,
                stage="gif_base:v0",
                use_reserved=True,
            )
            timings["gif_base_image"] = base_res.elapsed_sec
            base_path = job_dir / "base.png"
            base_path.write_bytes(base_res.image_bytes)
            gif_refs = [base_path]

        static_hint = str(plan.get("static_regions_hint") or "").strip()
        motion_plan = str(plan.get("motion_plan") or "").strip() or "对主体执行自然温和的无缝循环微动"
        motion_prompt = f"循环动作要求：{motion_plan}"
        if static_hint:
            motion_prompt += f"\n必须保持静止不变的区域：{static_hint}"

        gif_res = await self._invoke_billable_generation(
            fn=self.client.generate_gif,
            kwargs={
                "prompt": motion_prompt,
                "reference_images": gif_refs,
                "strategy": strategy,
                "frame_count": frame_count,
                "frame_duration_ms": frame_duration_ms,
                "aspect_ratio": aspect_ratio,
                "timeout_sec": 480.0,
            },
            budget_ctx=req.budget_context,
            job_id=job_dir.name,
            stage="gif_synth:v0",
            use_reserved=True,
        )
        timings["gif_synthesize"] = gif_res.elapsed_sec
        final_gif = job_dir / "final.gif"
        final_gif.write_bytes(gif_res.image_bytes)

        return HarnessResult(
            job_id=job_id,
            job_dir=job_dir,
            final_image_path=final_gif,
            status="PASS",
            category="gif",
            render_track=f"gif_{strategy}",
            template_id="codex_sandbox_gif",
            aspect_ratio=aspect_ratio,
            resolution=req.resolution,
            spec=plan,
            style_profile_id="",
            color_rule_mode="gif_sandbox",
            color_palette_id="",
            total_elapsed_sec=round(sum(timings.values()), 2),
            step_timings=timings,
        )

    async def run(self, req: HarnessRequest) -> HarnessResult:
        job_t0 = time.perf_counter()
        await asyncio.to_thread(
            _prune_old_jobs,
            self.jobs_root,
            min_protect_sec=max(3600, self.followup_ttl_sec),
            protected_dir_names=req.protected_job_dirs or None,
        )
        job_id, job_dir = _create_owned_job_dir(self.jobs_root, req.job_id)
        timings: dict[str, float] = {}

        try:
            return await self._run_impl(req=req, job_t0=job_t0, job_id=job_id, job_dir=job_dir, timings=timings)
        finally:
            if req.budget_context is not None:
                try:
                    await asyncio.to_thread(req.budget_context.release_unused)
                except Exception:
                    pass

    async def _run_impl(
        self,
        *,
        req: HarnessRequest,
        job_t0: float,
        job_id: str,
        job_dir: Path,
        timings: dict[str, float],
    ) -> HarnessResult:
        clean_prompt = sanitize_user_prompt(req.prompt)
        if hasattr(self.kb_router, "extract_explicit_style_hint"):
            inline_style, stripped_prompt = self.kb_router.extract_explicit_style_hint(clean_prompt)
            if stripped_prompt:
                clean_prompt = stripped_prompt
            effective_style_hint = (req.style_hint or "").strip() or inline_style
        else:
            effective_style_hint = req.style_hint

        if req.mode == "ppt":
            req_ppt = HarnessRequest(
                prompt=clean_prompt,
                mode=req.mode,
                category_hint=req.category_hint,
                editable_poster=req.editable_poster,
                ppt_mode=req.ppt_mode,
                ppt_pages=req.ppt_pages,
                aspect_ratio=req.aspect_ratio,
                resolution=req.resolution,
                reference_images=req.reference_images,
                enable_critic=req.enable_critic,
                enable_color_rules=req.enable_color_rules,
                enable_v0_v1_compare=req.enable_v0_v1_compare,
                max_refinements=req.max_refinements,
                style_hint=effective_style_hint,
                image_channel=req.image_channel,
                job_id=job_id,
                deadline_ts=req.deadline_ts,
                edit_v0_enabled_providers=req.edit_v0_enabled_providers,
                visual_ppt_max_deck_retries=req.visual_ppt_max_deck_retries,
                budget_context=req.budget_context,
            )
            return await self._run_ppt_job(
                req=req_ppt, clean_prompt=clean_prompt, job_id=job_id, job_dir=job_dir, timings=timings
            )

        clean_refs: list[Path] = []
        for idx, rp in enumerate(req.reference_images[:MAX_REFERENCE_IMAGES]):
            src = Path(rp)
            if src.is_file():
                clean_refs.append(await asyncio.to_thread(sanitize_reference_image, src, job_dir / f"ref_{idx + 1}.png"))

        has_refs = bool(clean_refs)
        if req.output_gif and not req.editable_poster:
            gif_res = await self._run_gif_job(
                req=req,
                clean_prompt=clean_prompt,
                clean_refs=clean_refs,
                job_id=job_id,
                job_dir=job_dir,
                timings=timings,
            )
            if gif_res.status != "SAFETY_BLOCKED" and gif_res.final_image_path is not None:
                write_resume_manifest(job_dir, {
                    "job_id": job_id, "render_track": "gif", "domain": "gif",
                    "aspect_ratio": gif_res.aspect_ratio, "resolution": req.resolution,
                    "image_channel": req.image_channel, "original_prompt": clean_prompt,
                    "request": {
                        "kind": "edit" if has_refs else "generate", "mode": req.mode,
                        "category_hint": req.category_hint, "editable_poster": False, "output_gif": True,
                        "aspect_ratio": gif_res.aspect_ratio, "resolution": req.resolution,
                        "style_hint": effective_style_hint, "image_channel": req.image_channel,
                    },
                    "files": {"final_image_file": gif_res.final_image_path.name, "ref_files": [p.name for p in clean_refs]},
                })
            return gif_res

        t_act = time.perf_counter()
        non_ppt_allowed = {"general", "poster", "anime"}
        domain_override = req.category_hint if req.category_hint in non_ppt_allowed else None
        if req.editable_poster and domain_override is None:
            domain_override = "poster"
        activation = self.kb_router.match_and_activate(
            clean_prompt,
            has_reference_image=has_refs,
            domain_override=domain_override,
            style_hint=effective_style_hint,
            allowed_domains=non_ppt_allowed,
        )
        timings["activate"] = round(time.perf_counter() - t_act, 4)
        (job_dir / "activation.json").write_text(
            json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        domain = activation["domain"]
        profile = activation.get("style_profile") or {}
        profile_id = str(profile.get("profile_id") or "")
        aspect_ratio = self._infer_aspect_ratio(req, domain)

        resolved_img_model, effective_img_model = self._resolve_effective_image_model(req.image_channel)
        creative_single_shot_active = self._is_creative_single_shot_active(
            req=req,
            domain=domain,
            has_refs=has_refs,
            effective_img_model=effective_img_model,
        )

        planner_user_prompt = f"用户原始需求：{clean_prompt}\n目标画幅比例：{aspect_ratio}"
        if creative_single_shot_active and req.style_command:
            planner_user_prompt += f"\n用户明确指定的画风：{req.style_command}"
        if creative_single_shot_active and effective_style_hint and effective_style_hint not in clean_prompt:
            planner_user_prompt += f"\n用户指定画风/媒介：{effective_style_hint}"

        plan_kwargs: dict[str, Any] = {
            "system_prompt": self._build_image_planner_sys(
                activation,
                has_refs=has_refs,
                editable_poster=req.editable_poster,
                enable_color_rules=req.enable_color_rules,
                creative_single_shot=creative_single_shot_active,
                user_prompt=clean_prompt,
                has_style_command=bool(req.style_command),
            ),
            "user_prompt": planner_user_prompt,
            "images": clean_refs or None,
            "temperature": 0.2,
        }
        if creative_single_shot_active and _supports_strict_json_object(self.client.generate_json):
            plan_kwargs["strict_json_object"] = True

        try:
            plan_res = await self.client.generate_json(**plan_kwargs)
        except Exception as exc:
            err_cat = str(getattr(exc, "error_category", "") or "").strip().lower()
            if (
                creative_single_shot_active
                and not self._is_non_fallback_error(exc)
                and err_cat in {"invalid_json_structure", "plan_truncated"}
            ):
                diag_dump = {"_raw_invalid": True, "error_category": err_cat, "detail": str(exc)[:200]}
                (job_dir / "plan.json").write_text(
                    json.dumps(diag_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                wall_s = round(time.perf_counter() - job_t0, 2)
                await self._emit_metrics({
                    "mode": req.mode,
                    "domain": domain,
                    "style_profile_id": profile_id,
                    "color_policy": activation.get("color_policy", ""),
                    "creative_single_shot": True,
                    "paid_image_calls": 0,
                    "wall_elapsed_sec": wall_s,
                    "step_timings": timings,
                    "status": "PLAN_INCOMPLETE",
                })
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category=domain, render_track="creative_single_shot_incomplete",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=diag_dump, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=CREATIVE_SINGLE_SHOT_PLAN_INCOMPLETE_NOTICE,
                )
            raise
        timings["plan"] = plan_res.elapsed_sec
        validated_expected_texts: list[str] = []
        if creative_single_shot_active:
            fin_attr = str(getattr(plan_res, "finish_reason", "") or "").strip().lower()
            if fin_attr in _STRICT_TRUNC_FINISH_REASONS:
                diag_dump = {"_raw_invalid": True, "error_category": "plan_truncated", "finish_reason": fin_attr}
                (job_dir / "plan.json").write_text(
                    json.dumps(diag_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                wall_s = round(time.perf_counter() - job_t0, 2)
                await self._emit_metrics({
                    "mode": req.mode,
                    "domain": domain,
                    "style_profile_id": profile_id,
                    "color_policy": activation.get("color_policy", ""),
                    "creative_single_shot": True,
                    "paid_image_calls": 0,
                    "wall_elapsed_sec": wall_s,
                    "step_timings": timings,
                    "status": "PLAN_INCOMPLETE",
                })
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category=domain, render_track="creative_single_shot_incomplete",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=diag_dump, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=CREATIVE_SINGLE_SHOT_PLAN_INCOMPLETE_NOTICE,
                )
            plan_state, plan_data, validated_prompt, validated_expected_texts = _validate_creative_single_shot_plan(plan_res.data)
            raw_plan_dump = plan_data if plan_data else {"_raw_invalid": True}
            (job_dir / "plan.json").write_text(
                json.dumps(raw_plan_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            if plan_state == "safety_blocked":
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category=domain, render_track="blocked",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=plan_data, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=str(plan_data.get("safety_reason") or "请求内容未通过安全复核。"),
                )
            if plan_state != "ok":
                wall_s = round(time.perf_counter() - job_t0, 2)
                await self._emit_metrics({
                    "mode": req.mode,
                    "domain": domain,
                    "style_profile_id": profile_id,
                    "color_policy": activation.get("color_policy", ""),
                    "creative_single_shot": True,
                    "paid_image_calls": 0,
                    "wall_elapsed_sec": wall_s,
                    "step_timings": timings,
                    "status": "PLAN_INCOMPLETE",
                })
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category=domain, render_track="creative_single_shot_incomplete",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=raw_plan_dump, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=CREATIVE_SINGLE_SHOT_PLAN_INCOMPLETE_NOTICE,
                )
        else:
            validated_prompt = ""
            plan_data = _normalize_plan_dict(plan_res.data)
            # S1 路由否决闭环（硬上限 1 次，超时/异常无缝回退已过安全校验的首轮结果）
            veto_info = plan_data.get("route") if isinstance(plan_data.get("route"), dict) else {}
            veto_domain = str(veto_info.get("veto_domain") or "").strip().lower()
            if (
                veto_domain
                and veto_domain in non_ppt_allowed
                and veto_domain != domain
                and not has_refs
                and not req.editable_poster
                and not plan_data.get("safety_blocked")
            ):
                try:
                    re_act = self.kb_router.match_and_activate(
                        clean_prompt,
                        has_reference_image=has_refs,
                        domain_override=veto_domain,
                        style_hint=effective_style_hint,
                        allowed_domains=non_ppt_allowed,
                    )
                    re_ar = self._infer_aspect_ratio(req, veto_domain)
                    re_res = await self.client.generate_json(
                        system_prompt=self._build_image_planner_sys(
                            re_act,
                            has_refs=has_refs,
                            editable_poster=req.editable_poster,
                            enable_color_rules=req.enable_color_rules,
                        ),
                        user_prompt=f"用户原始需求：{clean_prompt}\n目标画幅比例：{re_ar}",
                        images=clean_refs or None,
                        temperature=0.2,
                        allow_retry=False,
                    )
                    timings["plan_veto_replan"] = re_res.elapsed_sec
                    re_data = _normalize_plan_dict(re_res.data)
                    if re_data.get("safety_blocked") or str(re_data.get("final_image_prompt") or "").strip():
                        activation = re_act
                        domain = activation["domain"]
                        profile = activation.get("style_profile") or {}
                        profile_id = str(profile.get("profile_id") or "")
                        aspect_ratio = re_ar
                        plan_data = re_data
                except Exception as exc:
                    if self._is_non_fallback_error(exc):
                        raise
                    # 重规划异常时无缝回退首轮已过安全校验的结果
                    pass
            (job_dir / "plan.json").write_text(
                json.dumps(plan_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            if plan_data.get("safety_blocked"):
                return HarnessResult(
                    job_id=job_id, job_dir=job_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category=domain, render_track="blocked",
                    template_id="", aspect_ratio=aspect_ratio, resolution=req.resolution,
                    spec=plan_data, style_profile_id=profile_id,
                    total_elapsed_sec=round(sum(timings.values()), 2),
                    step_timings=timings, user_notice=str(plan_data.get("safety_reason") or "请求内容未通过安全复核。"),
                )

        effective_max_refinements = 0 if creative_single_shot_active else req.max_refinements
        single_min_to = self.client.min_image_timeout_sec() if hasattr(self.client, "min_image_timeout_sec") else 120.0
        single_budget = JobBudget(
            paid_retries_left=1 if effective_max_refinements >= 1 else 0,
            reserved_primary_retries=1 if effective_max_refinements >= 1 else 0,
            deadline_ts=req.deadline_ts,
            min_image_timeout_sec=single_min_to,
        )

        if req.budget_context is not None:
            await asyncio.to_thread(req.budget_context.reserve_initial, 1)

        if req.editable_poster:
            bg_prompt = str(plan_data.get("bg_image_prompt") or clean_prompt).strip()
            bg_prompt = self._apply_handedness_precheck(
                activation=activation, plan_data=plan_data, base_prompt=bg_prompt, job_dir=job_dir, timings=timings
            )
            poster_spec = _normalize_poster_spec(plan_data.get("poster_spec"), clean_prompt[:20])
            bg_path, sel_ver, verdict, cmp_report = await self._generate_and_single_check_image(
                job_dir=job_dir, tag="poster_bg", prompt=bg_prompt, user_prompt=clean_prompt,
                aspect_ratio=aspect_ratio, resolution=req.resolution,
                activation=activation, clean_refs=clean_refs, expected_texts=[], text_free=True,
                enable_critic=req.enable_critic, shadow_taste=True,
                enable_compare=req.enable_v0_v1_compare,
                max_refinements=req.max_refinements, timings=timings,
                image_model=resolved_img_model,
                budget=single_budget, is_primary=True,
                edit_v0_enabled_providers=req.edit_v0_enabled_providers,
                budget_ctx=req.budget_context,
            )
            palette_roles = resolve_palette_roles(
                activation.get("selected_palettes"),
                style_profile_roles=profile.get("palette_roles") if activation.get("color_policy") == "style_profile_palette" else None,
            )
            fname = _safe_filename(f"{poster_spec.get('title') or '海报'}-可编辑海报", ".pptx")
            pptx_path = job_dir / fname
            await asyncio.to_thread(
                build_editable_poster_pptx,
                pptx_path,
                bg_image_path=bg_path,
                spec=poster_spec,
                aspect_ratio=aspect_ratio,
                palette_roles=palette_roles,
                layout_params=profile.get("pptx_layout_params") or None,
                color_policy=activation.get("color_policy", ""),
            )
            wall_s = round(time.perf_counter() - job_t0, 2)
            res = HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=bg_path,
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PASS_AFTER_EDIT" if sel_ver == "v1" else "PASS",
                category="poster", render_track="editable_poster_pptx",
                template_id=profile_id or "editable_poster_pptx", aspect_ratio=aspect_ratio,
                resolution=req.resolution, spec=plan_data,
                v0_verdict=verdict, compare_verdict=cmp_report,
                selected_version=sel_ver, image_model_used=effective_img_model, style_profile_id=profile_id,
                layout_engine="python-pptx",
                color_rule_mode=activation.get("color_policy", ""),
                color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
                total_elapsed_sec=wall_s, step_timings=timings,
            )
            write_resume_manifest(job_dir, {
                "job_id": job_id, "render_track": "editable_poster_pptx", "domain": "poster",
                "aspect_ratio": aspect_ratio, "resolution": req.resolution, "image_channel": req.image_channel,
                "image_model_used": effective_img_model, "style_profile_id": profile_id,
                "color_policy": activation.get("color_policy", ""), "original_prompt": clean_prompt,
                "request": {
                    "kind": "edit" if req.mode == "edit" else "generate", "mode": req.mode,
                    "category_hint": req.category_hint, "editable_poster": True, "output_gif": False,
                    "aspect_ratio": aspect_ratio, "resolution": req.resolution, "style_hint": effective_style_hint,
                    "image_channel": req.image_channel,
                },
                "spec": poster_spec, "palette_roles": palette_roles,
                "layout_params": profile.get("pptx_layout_params") or {},
                "files": {"bg_file": bg_path.name, "ref_files": [p.name for p in clean_refs], "final_pptx_file": pptx_path.name, "final_pptx_name": fname},
            })
            await self._emit_metrics({
                "mode": "editable_poster", "domain": "poster", "style_profile_id": profile_id,
                "color_policy": activation.get("color_policy", ""),
                "compare_winner": (cmp_report or {}).get("winner", ""),
                "wall_elapsed_sec": wall_s, "step_timings": timings, "status": res.status,
            })
            return res

        final_prompt = validated_prompt if creative_single_shot_active else str(plan_data.get("final_image_prompt") or clean_prompt).strip()
        final_prompt = self._apply_handedness_precheck(
            activation=activation, plan_data=plan_data, base_prompt=final_prompt, job_dir=job_dir, timings=timings
        )
        expected_texts = (
            validated_expected_texts
            if creative_single_shot_active
            else [str(x) for x in (plan_data.get("expected_visible_texts") or []) if str(x).strip()]
        )
        gen_meta: dict[str, Any] = {}
        img_path, sel_ver, verdict, cmp_report = await self._generate_and_single_check_image(
            job_dir=job_dir, tag="img", prompt=final_prompt, user_prompt=clean_prompt,
            aspect_ratio=aspect_ratio, resolution=req.resolution,
            activation=activation, clean_refs=clean_refs, expected_texts=expected_texts, text_free=False,
            enable_critic=req.enable_critic, shadow_taste=(domain not in ("anime", "general")),
            enable_compare=(False if creative_single_shot_active else req.enable_v0_v1_compare),
            max_refinements=effective_max_refinements, timings=timings,
            image_model=resolved_img_model,
            budget=single_budget, is_primary=True,
            edit_v0_enabled_providers=req.edit_v0_enabled_providers,
            budget_ctx=req.budget_context,
            creative_single_shot=creative_single_shot_active,
            out_meta=gen_meta,
        )
        single_shot_notice = ""
        if (
            creative_single_shot_active
            and isinstance(verdict, dict)
            and not verdict.get("critic_degraded")
            and _should_retry_from_verdict(verdict)[0]
        ):
            single_shot_notice = CREATIVE_SINGLE_SHOT_HARD_FAIL_NOTICE
        final_path = job_dir / "final.png"
        shutil.copy2(img_path, final_path)
        final_sha256 = await asyncio.to_thread(compute_file_sha256, final_path)

        matched_tpls = [t["id"] for t in (activation.get("domain_payload") or {}).get("matched_templates") or []]
        wall_s = round(time.perf_counter() - job_t0, 2)
        res = HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=final_path,
            status="PASS_AFTER_EDIT" if sel_ver == "v1" else "PASS",
            category=domain, render_track=activation.get("prompt_reinforcement_mode", ""),
            template_id=profile_id or (matched_tpls[0] if matched_tpls else domain),
            aspect_ratio=aspect_ratio, resolution=req.resolution,
            spec=plan_data, v0_verdict=verdict, compare_verdict=cmp_report,
            selected_version=sel_ver, image_model_used=effective_img_model, style_profile_id=profile_id,
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
            total_elapsed_sec=wall_s, step_timings=timings, user_notice=single_shot_notice,
        )
        src_asset_entry, sidecar_file = await asyncio.to_thread(
            _build_source_asset_manifest_entry,
            job_dir,
            final_path=final_path,
            final_sha256=final_sha256,
            gen_meta=gen_meta,
            default_model=effective_img_model,
        )
        img_files_entry: dict[str, Any] = {
            "final_image_file": final_path.name,
            "ref_files": [p.name for p in clean_refs],
        }
        if sidecar_file:
            img_files_entry["edit_state_file"] = sidecar_file
        write_resume_manifest(job_dir, {
            "schema_version": 2,
            "job_id": job_id, "render_track": "image_only", "domain": domain,
            "creative_single_shot": bool(creative_single_shot_active),
            "aspect_ratio": aspect_ratio, "resolution": req.resolution, "image_channel": req.image_channel,
            "image_model_used": effective_img_model, "style_profile_id": profile_id,
            "color_policy": activation.get("color_policy", ""), "original_prompt": clean_prompt,
            "request": {
                "kind": "edit" if req.mode == "edit" else "generate", "mode": req.mode,
                "category_hint": req.category_hint, "editable_poster": False, "output_gif": False,
                "aspect_ratio": aspect_ratio, "resolution": req.resolution, "style_hint": effective_style_hint,
                "image_channel": req.image_channel,
            },
            "source_asset": src_asset_entry,
            "version_meta": {
                "action_kind": "edit" if req.mode == "edit" else "generate",
                "edit_transport_mode": "reference_image",
            },
            "extension_meta": {},
            "files": img_files_entry,
        })
        await self._emit_metrics({
            "mode": req.mode, "domain": domain, "style_profile_id": profile_id,
            "color_policy": activation.get("color_policy", ""),
            "creative_single_shot": bool(creative_single_shot_active),
            "compare_winner": (cmp_report or {}).get("winner", ""),
            "wall_elapsed_sec": wall_s, "step_timings": timings, "status": res.status,
        })
        return res

    async def run_followup_edit_text(
        self,
        *,
        job_dir_name: str,
        instruction: str,
        is_admin: bool = False,
    ) -> HarnessResult:
        """A1 续改改字（0 生图调用）：非管理员统一走纯文本安全复核（fail-closed），新副本落盘至新 job_dir。"""
        job_t0 = time.perf_counter()
        loaded = load_resume_manifest(self.jobs_root, job_dir_name)
        if loaded is None:
            raise FileNotFoundError("上一作品已过期清理，请重新生成。")
        old_dir, manifest = loaded
        render_track = str(manifest.get("render_track") or "")
        if render_track not in ("editable_poster_pptx", "editable_pptx"):
            raise ValueError("纯改字不重画仅支持可编辑海报/PPT，如需改图请发「改图 ...」或「再来一张」。")

        spec = manifest.get("spec") if isinstance(manifest.get("spec"), dict) else {}
        slide_count = len(spec.get("slides") or []) if render_track == "editable_pptx" else None
        det_info = parse_deterministic_text_edits_detailed(instruction, render_track, slide_count=slide_count)
        det_patch = det_info["patch"] if det_info is not None else None
        det_truncs = list(det_info["truncations"]) if det_info is not None else []
        if det_patch is not None and is_admin:
            patch = det_patch
        else:
            sys_p, usr_p = build_followup_safety_and_patch_prompt(
                render_track, spec, instruction, deterministic_only=(det_patch is not None)
            )
            res = await self.client.generate_json(
                system_prompt=sys_p,
                user_prompt=usr_p,
                temperature=0.1,
                thinking_level="low",
                timeout_sec=30.0,
                allow_retry=False,
            )
            data = res.data if isinstance(res.data, dict) else {}
            # fail-closed：必须显式返回 safety_blocked is False
            if data.get("safety_blocked") is not False:
                return HarnessResult(
                    job_id=f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}",
                    job_dir=old_dir,
                    final_image_path=None,
                    status="SAFETY_BLOCKED",
                    category="poster" if render_track == "editable_poster_pptx" else "ppt",
                    render_track=render_track,
                    template_id=str(manifest.get("style_profile_id") or render_track),
                    aspect_ratio=str(manifest.get("aspect_ratio") or "3:4"),
                    resolution=str(manifest.get("resolution") or "1K"),
                    spec=spec,
                    total_elapsed_sec=round(time.perf_counter() - job_t0, 2),
                    user_notice=str(data.get("safety_reason") or "修改内容未通过安全复核，已拦截未生成。"),
                )
            raw_patch = data.get("patch")
            patch = det_patch if det_patch is not None else raw_patch

        if not has_effective_text_patch(patch, render_track, spec):
            raise ValueError(
                "未能从指令中解析出有效的文字修改字段（示例：改字 标题=新标题 副标题=新副标题；多页PPT可写 改字 P2 标题=新标题）。"
            )
        new_spec, apply_truncs = apply_text_patch_with_report(spec, render_track, patch)
        trunc_notice = format_truncation_notice(det_truncs + apply_truncs)
        return await self._repack_followup_pptx(
            old_dir=old_dir,
            manifest=manifest,
            new_spec=new_spec,
            new_palette_roles=manifest.get("palette_roles") or resolve_palette_roles(None),
            color_policy=str(manifest.get("color_policy") or ""),
            notice=trunc_notice,
            job_t0=job_t0,
        )

    async def run_followup_recolor(
        self,
        *,
        job_dir_name: str,
        color_query: str,
    ) -> HarnessResult:
        """A1 续改换色（0 生图调用）：纯本地映射新配色并置用户显式色策略，底图不变。"""
        job_t0 = time.perf_counter()
        loaded = load_resume_manifest(self.jobs_root, job_dir_name)
        if loaded is None:
            raise FileNotFoundError("上一作品已过期清理，请重新生成。")
        old_dir, manifest = loaded
        render_track = str(manifest.get("render_track") or "")
        if render_track not in ("editable_poster_pptx", "editable_pptx"):
            raise ValueError("纯换色不重画仅支持可编辑海报/PPT。")

        matched, label = self.kb_router.resolve_palette_by_name(color_query)
        if not matched:
            raise ValueError(f"未找到与「{color_query}」匹配的色系或色板（可尝试：暖金/黑金/深蓝/青绿/莫兰迪/活力橙/吉卜力/和田三造）。")
        if "title_hex" in matched and "accent_hex" in matched:
            new_roles = resolve_palette_roles(None, style_profile_roles=matched)
        else:
            new_roles = resolve_palette_roles([matched])

        return await self._repack_followup_pptx(
            old_dir=old_dir,
            manifest=manifest,
            new_spec=manifest.get("spec") if isinstance(manifest.get("spec"), dict) else {},
            new_palette_roles=new_roles,
            color_policy="user_explicit_color_or_lighting_wins",
            notice=f"已切换为「{label}」配色（底图不变，只换文字和色块的颜色）。",
            job_t0=job_t0,
        )

    async def _repack_followup_pptx(
        self,
        *,
        old_dir: Path,
        manifest: dict[str, Any],
        new_spec: dict[str, Any],
        new_palette_roles: dict[str, str],
        color_policy: str,
        notice: str,
        job_t0: float,
    ) -> HarnessResult:
        new_job_id, new_dir = _create_owned_job_dir(self.jobs_root)
        render_track = str(manifest.get("render_track") or "")
        aspect_ratio = str(manifest.get("aspect_ratio") or ("16:9" if render_track == "editable_pptx" else "3:4"))
        layout_params = manifest.get("layout_params") if isinstance(manifest.get("layout_params"), dict) else {}

        # P2-6：延续并复制原参考图，防止“带参考图生成可编辑海报 -> 改字 -> 再来一张”静默退化为纯文生图
        old_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
        new_ref_files: list[str] = []
        raw_old_refs = old_files.get("ref_files")
        if isinstance(raw_old_refs, list):
            for r_name in raw_old_refs:
                r_str = str(r_name or "").strip()
                if not r_str:
                    continue
                p_ref = resolve_manifest_file(old_dir, {"files": {"r": r_str}}, "r")
                if p_ref is not None:
                    shutil.copy2(p_ref, new_dir / p_ref.name)
                    new_ref_files.append(p_ref.name)
                else:
                    new_ref_files.append(r_str)

        if render_track == "editable_poster_pptx":
            old_bg = resolve_manifest_file(old_dir, manifest, "bg_file")
            if old_bg is None:
                raise FileNotFoundError("上一作品底图已过期清理，请重新生成。")
            new_bg = new_dir / old_bg.name
            shutil.copy2(old_bg, new_bg)
            fname = _safe_filename(f"{new_spec.get('title') or '海报'}-可编辑海报", ".pptx")
            pptx_path = new_dir / fname
            await asyncio.to_thread(
                build_editable_poster_pptx,
                pptx_path,
                bg_image_path=new_bg,
                spec=new_spec,
                aspect_ratio=aspect_ratio,
                palette_roles=new_palette_roles,
                layout_params=layout_params or None,
                color_policy=color_policy,
            )
            new_files: dict[str, Any] = {"bg_file": new_bg.name, "final_pptx_file": pptx_path.name, "final_pptx_name": fname}
            if new_ref_files:
                new_files["ref_files"] = new_ref_files
            new_manifest = dict(manifest)
            new_manifest.update({
                "job_id": new_job_id, "spec": new_spec, "palette_roles": new_palette_roles,
                "color_policy": color_policy, "files": new_files,
            })
            write_resume_manifest(new_dir, new_manifest)
            return HarnessResult(
                job_id=new_job_id, job_dir=new_dir, final_image_path=new_bg,
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PASS", category="poster", render_track=render_track,
                template_id=str(manifest.get("style_profile_id") or render_track),
                aspect_ratio=aspect_ratio, resolution=str(manifest.get("resolution") or "1K"),
                spec=new_spec, selected_version="followup",
                total_elapsed_sec=round(time.perf_counter() - job_t0, 2),
                user_notice=notice,
            )

        # editable_pptx
        old_cov = resolve_manifest_file(old_dir, manifest, "cover_file")
        if old_cov is None:
            raise FileNotFoundError("上一作品封面图已过期清理，请重新生成。")
        new_cov = new_dir / old_cov.name
        shutil.copy2(old_cov, new_cov)
        slide_visuals: dict[str, Path] = {}
        new_asset_files: dict[str, str] = {}
        old_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
        for aid, rel_n in (old_files.get("asset_files") or {}).items():
            p_a = resolve_manifest_file(old_dir, {"files": {"a": rel_n}}, "a")
            if p_a is not None:
                dst_a = new_dir / p_a.name
                shutil.copy2(p_a, dst_a)
                slide_visuals[str(aid)] = dst_a
                new_asset_files[str(aid)] = dst_a.name
        fname = _safe_filename(str(new_spec.get("deck_title") or "可编辑演示文稿"), ".pptx")
        pptx_path = new_dir / fname
        await asyncio.to_thread(
            build_editable_deck_pptx,
            pptx_path,
            cover_bg_path=new_cov,
            deck_spec=new_spec,
            palette_roles=new_palette_roles,
            layout_params=layout_params or None,
            slide_visuals=slide_visuals,
            cover_is_fallback=bool(manifest.get("is_cover_fallback", False)),
        )
        new_deck_files: dict[str, Any] = {"cover_file": new_cov.name, "asset_files": new_asset_files, "final_pptx_file": pptx_path.name, "final_pptx_name": fname}
        if new_ref_files:
            new_deck_files["ref_files"] = new_ref_files
        new_manifest = dict(manifest)
        new_manifest.update({
            "job_id": new_job_id, "spec": new_spec, "palette_roles": new_palette_roles,
            "color_policy": color_policy, "files": new_deck_files,
        })
        write_resume_manifest(new_dir, new_manifest)
        return HarnessResult(
            job_id=new_job_id, job_dir=new_dir, final_image_path=new_cov,
            final_pptx_path=pptx_path, final_pptx_name=fname,
            status="PPT_DONE", category="ppt", render_track=render_track,
            template_id=str(manifest.get("style_profile_id") or render_track),
            aspect_ratio="16:9", resolution=str(manifest.get("resolution") or "1K"),
            spec=new_spec, selected_version="followup",
            total_elapsed_sec=round(time.perf_counter() - job_t0, 2),
            user_notice=notice,
        )

    def inspect_selected_edit_target(self, job_dir_name: str) -> tuple[Path, dict[str, Any]]:
        """只读预检「改这张」目标版本（在申请并发锁与发接话之前拦掉不可编辑轨道或过期原图）。"""
        loaded = load_resume_manifest(self.jobs_root, job_dir_name)
        if loaded is None:
            raise FileNotFoundError("上一作品已过期清理，无法继续修改，请重新生成。")
        old_dir, manifest = loaded
        render_track = str(manifest.get("render_track") or "")
        if render_track in ("editable_poster_pptx", "editable_pptx"):
            raise ValueError(
                "当前已选作品是可编辑海报/PPT：改文案请发「改字 ...」，换配色请发「换色 ...」，重画整稿请发「再来一张」。"
            )
        if render_track == "visual_slide_pptx":
            raise ValueError("当前已选作品是整图版 PPT，暂不支持「改这张」局部精修；如需重做请发「再来一张」。")
        if render_track == "gif":
            raise ValueError("当前已选作品是 GIF 动图，暂不支持单图局部精修；请用「改图 gif ...」或「再来一张」。")
        if render_track != "image_only":
            raise ValueError("当前已选作品类型暂不支持「改这张」局部修改。")
        src_asset = resolve_manifest_source_asset(old_dir, manifest)
        if src_asset is None:
            raise FileNotFoundError("上一作品的原图文件已过期清理，无法继续修改，请重新生成。")
        return old_dir, manifest

    async def run_followup_edit_selected(
        self,
        *,
        job_dir_name: str,
        instruction: str,
        extra_reference_images: list[Path] | None = None,
        resolution: str | None = None,
        image_channel: str | None = None,
        enable_critic: bool = True,
        enable_color_rules: bool = True,
        deadline_ts: float | None = None,
        budget_context: Any | None = None,
        edit_transport_mode: str = "reference_image",
        edit_state: dict[str, Any] | list[dict[str, Any]] | None = None,
        markup_spec: dict[str, Any] | None = None,
        mask_path: Path | None = None,
        enable_markup_edit: bool = False,
        markup_image_path: Path | None = None,
        protected_job_dirs: tuple[str, ...] = (),
    ) -> HarnessResult:
        """第 4 阶段：对已选普通静图做原地定点续改（无损 PNG 透传，单次主动编辑硬封顶最多 1 次画师提交）。"""
        job_t0 = time.perf_counter()
        timings: dict[str, float] = {}
        try:
            old_dir, manifest = self.inspect_selected_edit_target(job_dir_name)
            src_asset = resolve_manifest_source_asset(old_dir, manifest)
            assert src_asset is not None
            base_src_path: Path = src_asset["path"]
            base_sha256: str = str(src_asset["sha256"])

            clean_instr = sanitize_user_prompt(instruction)
            if not clean_instr:
                raise ValueError("请写明你想修改的具体内容（例如：改这张 只修多余的剑刃，保留人物和机位）。")

            req_block = manifest.get("request") if isinstance(manifest.get("request"), dict) else {}
            aspect_ratio = str(manifest.get("aspect_ratio") or req_block.get("aspect_ratio") or "1:1")
            eff_res = str(resolution or manifest.get("resolution") or req_block.get("resolution") or "1K").upper()
            eff_channel = image_channel if image_channel is not None else (
                manifest.get("image_channel") or req_block.get("image_channel")
            )
            domain = str(manifest.get("domain") or "general")
            if domain not in ("general", "poster", "anime"):
                domain = "general"
            resolved_img_model, effective_img_model = self._resolve_effective_image_model(eff_channel)
            img_prov = str(
                getattr(getattr(getattr(self.client, "config", None), "image", None), "provider", "") or ""
            ).strip().lower()
            guard_model = resolved_img_model or effective_img_model
            eff_enabled_adv: frozenset[str] = frozenset({"markup"}) if enable_markup_edit else frozenset()

            eff_mode = (edit_transport_mode or "reference_image").strip().lower()
            eff_edit_state = edit_state
            eff_markup_spec: dict[str, Any] | None = dict(markup_spec) if isinstance(markup_spec, dict) else None
            effective_extra_refs = list(extra_reference_images or [])
            markup_src_path: Path | None = None

            # 情况 A：显式请求高级模式或附加参数，必须在规划 VLM 前严格 fail-closed 校验（0 VLM、0 画师）
            if (
                eff_mode != "reference_image"
                or eff_markup_spec is not None
                or markup_image_path is not None
                or mask_path is not None
                or eff_edit_state is not None
            ):
                if markup_image_path is not None:
                    if eff_mode == "reference_image":
                        eff_mode = "markup"
                    if eff_markup_spec is None:
                        eff_markup_spec = {}
                    if not str(eff_markup_spec.get("path") or "").strip():
                        eff_markup_spec["path"] = str(markup_image_path)
                candidate_refs: list[Path | str] = [base_src_path, *effective_extra_refs]
                validate_edit_transport_request(
                    provider=img_prov,
                    model=guard_model,
                    edit_transport_mode=eff_mode,
                    reference_images=candidate_refs,
                    mask_path=mask_path,
                    markup_spec=eff_markup_spec,
                    edit_state=eff_edit_state,
                    source_asset_meta=src_asset,
                    enabled_advanced_modes=eff_enabled_adv,
                )
                if eff_mode == "markup" and eff_markup_spec is not None:
                    markup_src_path = Path(str(eff_markup_spec["path"]))
                    eff_edit_state = None
            # 情况 B：普通聊天入口满足条件时自动将单张同尺寸透明 RGBA PNG 标注图升级为原生 markup 通道
            elif (
                enable_markup_edit
                and img_prov in MARKUP_SUPPORTED_PROVIDERS
                and guard_model.lower().startswith(MARKUP_SUPPORTED_MODEL_PREFIXES)
                and len(effective_extra_refs) == 1
                and await asyncio.to_thread(_is_matching_rgba_markup, Path(effective_extra_refs[0]), base_src_path)
            ):
                eff_mode = "markup"
                markup_src_path = Path(effective_extra_refs[0])
                eff_markup_spec = {"path": str(markup_src_path)}
                effective_extra_refs = []
                eff_edit_state = None

            await asyncio.to_thread(
                _prune_old_jobs,
                self.jobs_root,
                min_protect_sec=max(3600, self.followup_ttl_sec),
                protected_dir_names=protected_job_dirs or None,
            )
            new_job_id, new_dir = _create_owned_job_dir(self.jobs_root)

            # 校验底图可读，但严禁 JPEG 重编码，保持 100% 原始字节透传
            def _verify_and_copy_lossless(src: Path, dst: Path) -> None:
                with Image.open(src) as im:
                    im.verify()
                shutil.copy2(src, dst)

            orig_ext = base_src_path.suffix.lower() if base_src_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else ".png"
            base_copy_path = new_dir / f"base_selected{orig_ext}"
            await asyncio.to_thread(_verify_and_copy_lossless, base_src_path, base_copy_path)

            extra_clean_refs: list[Path] = []
            markup_copy_path: Path | None = None
            planner_images: list[Path]
            if eff_mode == "markup" and markup_src_path is not None:
                markup_copy_path = await asyncio.to_thread(
                    _sanitize_rgba_markup_png, markup_src_path, new_dir / "markup_overlay.png"
                )
                eff_markup_spec = {"path": str(markup_copy_path)}
                markup_preview_path = await asyncio.to_thread(
                    _render_markup_preview_for_planner,
                    base_copy_path,
                    markup_copy_path,
                    new_dir / "markup_preview.jpg",
                )
                clean_refs = [base_copy_path]
                planner_images = [base_copy_path, markup_preview_path]
            else:
                for idx, rp in enumerate(effective_extra_refs[: MAX_REFERENCE_IMAGES - 1]):
                    p = Path(rp)
                    if p.is_file():
                        extra_clean_refs.append(
                            await asyncio.to_thread(sanitize_reference_image, p, new_dir / f"extra_ref_{idx + 1}.png")
                        )
                clean_refs = [base_copy_path, *extra_clean_refs]
                planner_images = clean_refs

            t_act = time.perf_counter()
            activation = self.kb_router.match_and_activate(
                clean_instr,
                has_reference_image=True,
                domain_override=domain,
                allowed_domains={"general", "poster", "anime"},
            )
            timings["activate"] = round(time.perf_counter() - t_act, 4)
            (new_dir / "activation.json").write_text(
                json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            optics_planner_note, _, _ = self._spatial_optics_prompt_blocks(activation)
            explicit_style, is_unmatched_explicit = self._resolve_explicit_style_override(activation)
            explicit_style_clause = (
                f"【用户显式风格最高权】：用户显式指定「{explicit_style}」，仅在本次修改中严格服从该风格语言。"
                if is_unmatched_explicit
                else ""
            )
            palette_text = (
                self._palette_prompt_text(activation, enable_color_rules)
                if activation.get("color_policy") == "user_explicit_color_or_lighting_wins"
                else ""
            )
            planner_sys = compose_selected_edit_planner_prompt(
                has_extra_refs=bool(extra_clean_refs),
                palette_text=palette_text,
                optics_planner_note=optics_planner_note,
                explicit_style_clause=explicit_style_clause,
                has_markup=(eff_mode == "markup" and markup_copy_path is not None),
            )
            orig_brief = str(manifest.get("original_prompt") or "").strip()
            user_prompt = (
                f"原作品主题背景：{orig_brief}\n"
                f"目标画幅比例：{aspect_ratio}\n"
                f"本次局部修改要求：{clean_instr}"
                if orig_brief
                else f"目标画幅比例：{aspect_ratio}\n本次局部修改要求：{clean_instr}"
            )
            plan_kwargs: dict[str, Any] = {
                "system_prompt": planner_sys,
                "user_prompt": user_prompt,
                "images": planner_images,
                "temperature": 0.15,
            }
            if _supports_strict_json_object(self.client.generate_json):
                plan_kwargs["strict_json_object"] = True

            try:
                plan_res = await self.client.generate_json(**plan_kwargs)
            except Exception as exc:
                err_cat = str(getattr(exc, "error_category", "") or "").strip().lower()
                if not self._is_non_fallback_error(exc) and err_cat in {"invalid_json_structure", "plan_truncated"}:
                    diag_dump = {"_raw_invalid": True, "error_category": err_cat, "detail": str(exc)[:200]}
                    (new_dir / "plan.json").write_text(
                        json.dumps(diag_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                    )
                    wall_s = round(time.perf_counter() - job_t0, 2)
                    await self._emit_metrics({
                        "mode": "edit_selected",
                        "domain": domain,
                        "style_profile_id": str(manifest.get("style_profile_id") or ""),
                        "color_policy": activation.get("color_policy", ""),
                        "creative_single_shot": False,
                        "paid_image_calls": 0,
                        "wall_elapsed_sec": wall_s,
                        "step_timings": timings,
                        "status": "PLAN_INCOMPLETE",
                    })
                    return HarnessResult(
                        job_id=new_job_id, job_dir=new_dir, final_image_path=None, final_pptx_path=None,
                        status="PLAN_INCOMPLETE", category=domain, render_track="selected_edit_incomplete",
                        template_id="selected_edit", aspect_ratio=aspect_ratio, resolution=eff_res,
                        spec=diag_dump, total_elapsed_sec=wall_s,
                        step_timings=timings, user_notice=SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE,
                    )
                raise

            timings["plan"] = plan_res.elapsed_sec
            fin_attr = str(getattr(plan_res, "finish_reason", "") or "").strip().lower()
            if fin_attr in _STRICT_TRUNC_FINISH_REASONS:
                diag_dump = {"_raw_invalid": True, "error_category": "plan_truncated", "finish_reason": fin_attr}
                (new_dir / "plan.json").write_text(
                    json.dumps(diag_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                wall_s = round(time.perf_counter() - job_t0, 2)
                await self._emit_metrics({
                    "mode": "edit_selected",
                    "domain": domain,
                    "style_profile_id": str(manifest.get("style_profile_id") or ""),
                    "color_policy": activation.get("color_policy", ""),
                    "creative_single_shot": False,
                    "paid_image_calls": 0,
                    "wall_elapsed_sec": wall_s,
                    "step_timings": timings,
                    "status": "PLAN_INCOMPLETE",
                })
                return HarnessResult(
                    job_id=new_job_id, job_dir=new_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category=domain, render_track="selected_edit_incomplete",
                    template_id="selected_edit", aspect_ratio=aspect_ratio, resolution=eff_res,
                    spec=diag_dump, total_elapsed_sec=wall_s,
                    step_timings=timings, user_notice=SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE,
                )

            plan_state, plan_data, validated_prompt, validated_expected_texts = _validate_creative_single_shot_plan(plan_res.data)
            raw_plan_dump = plan_data if plan_data else {"_raw_invalid": True}
            (new_dir / "plan.json").write_text(
                json.dumps(raw_plan_dump, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            if plan_state == "safety_blocked":
                return HarnessResult(
                    job_id=new_job_id, job_dir=new_dir, final_image_path=None,
                    status="SAFETY_BLOCKED", category=domain, render_track="blocked",
                    template_id="selected_edit", aspect_ratio=aspect_ratio, resolution=eff_res,
                    spec=plan_data, total_elapsed_sec=round(time.perf_counter() - job_t0, 2),
                    step_timings=timings, user_notice=str(plan_data.get("safety_reason") or "修改内容未通过安全复核，已拦截未发送。"),
                )
            if plan_state != "ok":
                wall_s = round(time.perf_counter() - job_t0, 2)
                await self._emit_metrics({
                    "mode": "edit_selected",
                    "domain": domain,
                    "style_profile_id": str(manifest.get("style_profile_id") or ""),
                    "color_policy": activation.get("color_policy", ""),
                    "creative_single_shot": False,
                    "paid_image_calls": 0,
                    "wall_elapsed_sec": wall_s,
                    "step_timings": timings,
                    "status": "PLAN_INCOMPLETE",
                })
                return HarnessResult(
                    job_id=new_job_id, job_dir=new_dir, final_image_path=None, final_pptx_path=None,
                    status="PLAN_INCOMPLETE", category=domain, render_track="selected_edit_incomplete",
                    template_id="selected_edit", aspect_ratio=aspect_ratio, resolution=eff_res,
                    spec=raw_plan_dump, total_elapsed_sec=wall_s,
                    step_timings=timings, user_notice=SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE,
                )

            final_prompt = self._apply_handedness_precheck(
                activation=activation, plan_data=plan_data, base_prompt=validated_prompt, job_dir=new_dir, timings=timings
            )
            if budget_context is not None:
                await asyncio.to_thread(budget_context.reserve_initial, 1)

            single_min_to = self.client.min_image_timeout_sec() if hasattr(self.client, "min_image_timeout_sec") else 120.0
            single_budget = JobBudget(
                paid_retries_left=0,
                reserved_primary_retries=0,
                deadline_ts=deadline_ts,
                min_image_timeout_sec=single_min_to,
            )
            gen_meta: dict[str, Any] = {}
            img_path, sel_ver, verdict, cmp_report = await self._generate_and_single_check_image(
                job_dir=new_dir,
                tag="edit",
                prompt=final_prompt,
                user_prompt=clean_instr,
                aspect_ratio=aspect_ratio,
                resolution=eff_res,
                activation=activation,
                clean_refs=clean_refs,
                expected_texts=validated_expected_texts,
                text_free=False,
                enable_critic=enable_critic,
                shadow_taste=False,
                enable_compare=False,
                max_refinements=0,
                timings=timings,
                image_model=resolved_img_model,
                budget=single_budget,
                is_primary=True,
                budget_ctx=budget_context,
                creative_single_shot=True,
                preserve_lossless_refs={base_copy_path},
                edit_transport_mode=eff_mode,
                edit_state=eff_edit_state,
                markup_spec=eff_markup_spec,
                mask_path=mask_path,
                source_asset_meta=src_asset,
                enabled_advanced_modes=eff_enabled_adv,
                out_meta=gen_meta,
            )
            edit_notice = ""
            if (
                isinstance(verdict, dict)
                and not verdict.get("critic_degraded")
                and _should_retry_from_verdict(verdict)[0]
            ):
                edit_notice = SELECTED_EDIT_HARD_FAIL_NOTICE
            final_path = new_dir / "final.png"
            shutil.copy2(img_path, final_path)
            final_sha256 = await asyncio.to_thread(compute_file_sha256, final_path)

            src_asset_entry, sidecar_file = await asyncio.to_thread(
                _build_source_asset_manifest_entry,
                new_dir,
                final_path=final_path,
                final_sha256=final_sha256,
                gen_meta=gen_meta,
                default_model=effective_img_model,
            )
            def _copy_orig_ref_files() -> list[str]:
                old_files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
                raw_refs = old_files.get("ref_files")
                if not isinstance(raw_refs, list) or not raw_refs:
                    return []
                copied_names: list[str] = []
                for idx, raw_name in enumerate(raw_refs):
                    name_str = str(raw_name or "").strip()
                    if not name_str:
                        continue
                    src_p = _safe_resolve_under(old_dir, name_str)
                    if src_p is not None:
                        ext = src_p.suffix if src_p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else ".png"
                        dst_name = f"ref_{idx + 1}{ext}"
                        shutil.copy2(src_p, new_dir / dst_name)
                        copied_names.append(dst_name)
                    else:
                        # 保留缺失原文件名证据，防止后续「再来一张」静默退化为纯文生图
                        copied_names.append(name_str)
                return copied_names

            copied_orig_ref_names = await asyncio.to_thread(_copy_orig_ref_files)

            files_entry: dict[str, Any] = {
                "final_image_file": final_path.name,
                "ref_files": copied_orig_ref_names,
                "base_selected_file": base_copy_path.name,
                "extra_ref_files": [p.name for p in extra_clean_refs],
            }
            if markup_copy_path is not None:
                files_entry["markup_file"] = markup_copy_path.name
            if sidecar_file:
                files_entry["edit_state_file"] = sidecar_file
            new_manifest: dict[str, Any] = {
                "schema_version": 2,
                "job_id": new_job_id,
                "render_track": "image_only",
                "domain": domain,
                "aspect_ratio": aspect_ratio,
                "resolution": eff_res,
                "image_channel": eff_channel,
                "image_model_used": str(gen_meta.get("model") or effective_img_model),
                "style_profile_id": str(manifest.get("style_profile_id") or ""),
                "color_policy": str(manifest.get("color_policy") or ""),
                # 保留最初原题与 request，使后续「再来一张」仍按原需求同题重抽而非拿改图覆盖
                "original_prompt": str(manifest.get("original_prompt") or ""),
                "request": dict(req_block),
                "source_asset": src_asset_entry,
                "version_meta": {
                    "action_kind": "edit_selected",
                    "base_job_dir_name": old_dir.name,
                    "base_image_sha256": base_sha256,
                    "edit_instruction": clean_instr,
                    "edit_scope_summary": str(plan_data.get("edit_scope_summary") or "")[:120],
                    "edit_transport_mode": eff_mode,
                },
                "extension_meta": {},
                "files": files_entry,
            }
            write_resume_manifest(new_dir, new_manifest)
            wall_s = round(time.perf_counter() - job_t0, 2)
            await self._emit_metrics({
                "mode": "edit_selected",
                "domain": domain,
                "style_profile_id": str(manifest.get("style_profile_id") or ""),
                "color_policy": activation.get("color_policy", ""),
                "creative_single_shot": False,
                "paid_image_calls": 1,
                "wall_elapsed_sec": wall_s,
                "step_timings": timings,
                "status": "PASS",
            })
            return HarnessResult(
                job_id=new_job_id,
                job_dir=new_dir,
                final_image_path=final_path,
                status="PASS",
                category=domain,
                render_track="image_only",
                template_id="selected_edit",
                aspect_ratio=aspect_ratio,
                resolution=eff_res,
                spec=plan_data,
                v0_verdict=verdict,
                compare_verdict=cmp_report,
                selected_version=sel_ver,
                image_model_used=str(gen_meta.get("model") or effective_img_model),
                style_profile_id=str(manifest.get("style_profile_id") or ""),
                color_rule_mode=str(manifest.get("color_policy") or ""),
                total_elapsed_sec=wall_s,
                step_timings=timings,
                user_notice=edit_notice,
            )
        finally:
            if budget_context is not None:
                try:
                    await asyncio.to_thread(budget_context.release_unused)
                except Exception:
                    pass
