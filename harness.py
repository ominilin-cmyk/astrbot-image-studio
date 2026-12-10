"""纯 Python 视觉提示词与可编辑 PPTX 核心引擎（v2.4.0，挂载 visual_kb）。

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
import json
import random
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000

from .optics_helper import compute_mirror_handedness, crop_inspect_rois
from .pptx_builder import (
    build_editable_deck_pptx,
    build_editable_poster_pptx,
    build_visual_fullbleed_deck_pptx,
    resolve_palette_roles,
)
from .providers import ProviderConfigError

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


def _should_retry_from_verdict(verdict: dict[str, Any]) -> tuple[bool, bool]:
    """返回 `(should_retry, shadow_taste_flagged)`。

    影子模式规则：
    - 若 verdict 显式包含 `hard_fail_items`（列表）：仅当其非空时触发 v1；
      若只有 `taste_fail_items` / `style_drift_items`，强制不触发重绘，仅标 shadow_taste_flagged=True。
    - 若为旧格式（无 `hard_fail_items` 键）：回退到 `not _is_verdict_passed(verdict)` 保持完全兼容。
    """
    taste_items = _clean_str_list(verdict.get("taste_fail_items")) + _clean_str_list(verdict.get("style_drift_items"))
    shadow_flagged = bool(taste_items)
    if "hard_fail_items" in verdict and isinstance(verdict.get("hard_fail_items"), list):
        hard_items = _clean_str_list(verdict.get("hard_fail_items"))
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

    raw_rewrite = str(verdict.get("single_retry_prompt") or "").strip()
    if replaced_cnt > 0 or appends:
        cand = working
        if appends:
            extra = "；".join(a for a in appends if a not in cand)
            if extra:
                cand = f"{cand}\n重点修正：{extra}"
        strategy = "ops_applied" if replaced_cnt > 0 else "ops_append_only"
    elif raw_rewrite:
        cand = raw_rewrite
        strategy = "controlled_rewrite"
    else:
        hard_items = _clean_str_list(verdict.get("hard_fail_items")) or _clean_str_list(verdict.get("failed_items"))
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
        fix_notes = appends or _clean_str_list(verdict.get("hard_fail_items")) or _clean_str_list(verdict.get("failed_items"))
        suffix_parts: list[str] = []
        if fix_notes:
            suffix_parts.append("；".join(fix_notes[:4]))
        suffix_parts.append("务必完整保留：" + "、".join(lost))
        cand = _strip_hex_codes(f"{orig}\n重点修正：{'；'.join(suffix_parts)}")
        strategy = "fallback_append_anchor_guard"

    return cand or orig, strategy, lost


def _prune_old_jobs(jobs_root: Path, *, max_age_days: int = 7, max_dirs: int = 100) -> None:
    """自动轮转清理超过保留期或数量上限的历史 job_ 目录，避免磁盘无限膨胀。"""
    try:
        if not jobs_root.is_dir():
            return
        job_dirs = [p for p in jobs_root.iterdir() if p.is_dir() and p.name.startswith("job_")]
        cutoff = time.time() - max_age_days * 86400
        kept: list[tuple[float, Path]] = []
        for p in job_dirs:
            mtime = p.stat().st_mtime
            if mtime < cutoff:
                shutil.rmtree(p, ignore_errors=True)
            else:
                kept.append((mtime, p))
        if len(kept) > max_dirs:
            kept.sort(key=lambda x: x[0], reverse=True)
            for _, p in kept[max_dirs:]:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def _load_kb_router(kb_root: Path):
    router_file = kb_root / "kb_router.py"
    if not router_file.is_file():
        raise RuntimeError(f"未找到知识库路由文件：{router_file}")
    spec = importlib.util.spec_from_file_location("visual_prompt_kb_router_dyn", str(router_file))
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


@dataclass(slots=True)
class HarnessResult:
    job_id: str
    job_dir: Path
    final_image_path: Path | None
    status: str                            # PASS | PASS_AFTER_EDIT | SAFETY_BLOCKED | PPT_DONE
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
    ):
        self.client = client
        self.jobs_root = Path(jobs_root)
        self.kb_root = Path(kb_root)
        self.kb_router = _load_kb_router(self.kb_root)

    def _infer_aspect_ratio(self, req: HarnessRequest, domain: str) -> str:
        if req.aspect_ratio:
            return req.aspect_ratio
        if domain in ("ppt", "anime"):
            return "16:9"
        if domain == "general":
            return "1:1"
        return "3:4"

    def _palette_prompt_text(self, activation: dict[str, Any], enable_color_rules: bool) -> str:
        """生成传给 Planner 的自然语言色彩描述（严格零 #HEX，色号仅交由 pptx_builder 使用）。"""
        if not enable_color_rules:
            return "未启用配色库增强，严格按用户原话描述用色，严禁在提示词或画面中写入色号。"
        policy = activation.get("color_policy", "")
        palettes = activation.get("selected_palettes") or []
        profile = activation.get("style_profile") or {}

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
        if policy == "style_profile_palette" and profile.get("color_prompt_zh"):
            color_zh = _strip_hex_codes(str(profile["color_prompt_zh"]))
            return (
                f"【色彩优先级 3 - 风格档案内置配色（{profile.get('display_name', '')}）】"
                f"{color_zh}（仅用自然语言颜色名描述，严禁出现井号色号）。"
            )
        return "未匹配特定第三方色板，保持画面干净协调与用户原话一致，严禁写入井号色号。"

    def _style_profile_prompt_block(self, activation: dict[str, Any]) -> tuple[str, str]:
        """返回 `(positive_block, internal_avoid_note)`；控制精简字数避免 Token 膨胀。"""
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
        constraint = _strip_hex_codes(str(computed.get("prompt_constraint_zh") or "").strip())
        if not constraint or constraint in base_prompt:
            return base_prompt
        return f"{base_prompt}\n{constraint}"

    def _build_global_style_lock(self, activation: dict[str, Any], enable_color_rules: bool) -> str:
        """为整图版 PPT 构造每页共享的正向视觉风格锁（零否定词、零 #HEX）。"""
        profile = activation.get("style_profile") or {}
        parts: list[str] = []
        if profile:
            parts.append(f"整套演示文稿统一采用「{profile.get('display_name', '')}」视觉系统")
            vis = _strip_hex_codes(str(profile.get("visual_direction_zh") or ""))
            if vis:
                parts.append(vis)
            typo = _strip_hex_codes(str(profile.get("typography_feel_zh") or ""))
            if typo:
                parts.append(typo)
        if enable_color_rules:
            policy = activation.get("color_policy", "")
            if policy == "style_profile_palette" and profile.get("color_prompt_zh"):
                parts.append(_strip_hex_codes(str(profile["color_prompt_zh"])))
            elif policy == "user_explicit_color_or_lighting_wins":
                markers = activation.get("explicit_color_markers") or []
                if markers:
                    parts.append(f"全套严格保持用户指定的「{'、'.join(markers)}」光影与色系")
            elif policy == "user_explicit_brand_palette_wins":
                parts.append("全套严格保持品牌经典色系与干净高对比背景")
        return "；".join(p.strip("；。") for p in parts if p.strip())

    def _build_image_planner_sys(
        self,
        activation: dict[str, Any],
        *,
        has_refs: bool,
        editable_poster: bool,
        enable_color_rules: bool,
    ) -> str:
        domain = activation["domain"]
        dp = activation.get("domain_payload") or {}
        palette_text = self._palette_prompt_text(activation, enable_color_rules)
        pos_style, avoid_note = self._style_profile_prompt_block(activation)
        optics_planner_note, _, _ = self._spatial_optics_prompt_blocks(activation)

        if editable_poster:
            tpls = dp.get("matched_templates") or []
            guidance_items = []
            for t in tpls[:1]:
                guidance_items.extend((t.get("guidance") or [])[:2])
            guidance_str = f"；构图参考：{'；'.join(guidance_items)}" if guidance_items else ""
            return (
                "你是商业视觉拆解专家（可编辑海报 .pptx 模式）。请把用户需求拆解成两部分：\n"
                "1. 【纯视觉无字底图提示词 `bg_image_prompt`】：只画干净高级的主视觉插画/摄影/空间画面，"
                "顶部约 30% 与底部约 18% 保留温和干净的留白或柔和浅色过渡区方便叠加 PowerPoint 原生文本框，"
                "核心视觉焦点落于画面中段；底图完全纯视觉呈现，不包含任何文字、字母、数字、Logo 文字或伪文字涂鸦。\n"
                "2. 【可编辑文本层 `poster_spec`】：提炼出放在 PowerPoint 原生文本框中的文案"
                "（eyebrow, title, subtitle, highlights 最多4条短词, footer_lines 最多3行）。"
                "准确保留用户提供的主标题、副标题或时间地点；去掉“可编辑/能编辑/做一张/高级感/风格:xx”等元词。\n"
                + (f"3. {pos_style}{guidance_str}\n" if pos_style else "")
                + f"4. {palette_text}\n"
                + (f"5. {avoid_note}\n" if avoid_note else "")
                + "6. 【安全检查】：若涉及暴力、色情或极端违法内容，设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"bg_image_prompt\": \"...\", "
                "\"poster_spec\": {\"eyebrow\": \"...\", \"title\": \"...\", \"subtitle\": \"...\", \"highlights\": [\"...\"], \"footer_lines\": [\"...\"]}}"
            )

        if domain == "anime" and not has_refs:
            tpls = dp.get("matched_templates") or []
            tone = dp.get("activated_tone") or {}
            return (
                "你是二次元视觉提示词强化专家。必须严格遵循以下原则输出 JSON（严禁写入任何井号色号）：\n"
                "1. 【用户原话与画风自由最高权】：100% 保留用户原话中的主体设定、动作瞬间、时间/天气光影氛围与原生镜头张力；"
                "若用户明确指定了画风（如厚涂、水彩、Q版、水墨、赛璐璐、复古胶片等），严格按用户指定画风执行；"
                "若用户未指定画风，默认采用高完成度剧场版动画电影关键帧（theatrical anime film key visual）与柔和过渡的绘画感数字厚涂，"
                "严禁强行改成廉价扁平卡通平涂或3D写实塑料风。\n"
                "2. 【禁止推倒改写】：严禁把动态近景改成“广角中全景 / 左右对称站桩 / 粗糙手绘草图”，严禁覆盖用户指定的色调与光影氛围。\n"
                "3. 【结构化分段输出】：将 `final_image_prompt` 按 `【画面定位】→【场景与氛围】→【构图与镜头】→【主体与动作】→【光影与色彩】→【媒介与笔触】→【显式排除】` "
                "的短标签分段组织（以换行分隔），避免堆砌成一长段重叠形容词。\n"
                "4. 【氛围优先与减法克制（防过度渲染碎细节）】：\n"
                "   - 遇到电影感、弱光、夜景、雨雪、霓虹等场景时，重点刻画空间尺度、景深层次、空气透视与色彩氛围，"
                "防止模型把氛围置换为高频表面写实细节；严禁主动添加“高精度”“超精细”“8K”“材质清晰”“逐根发丝”“满屏水珠/雨痕”等催生噪点的词。\n"
                "   - 仅将清晰锐度集中在视觉焦点（人物眼神、核心动作或交击点）；头发归纳为流畅饱满的大束绘画感发块，"
                "非用户明确要求的服饰保持简洁素面剪裁与宽大顺滑的大折痕，武器与道具护手简洁不额外堆砌雕花暗纹；背景与次要大面用宽大顺滑笔触与浅景深概括，保留舒展的视觉呼吸空间。\n"
                "5. 【通透对比与天气动态】：暗部保持干净、深邃、压实的黑位与丰富冷暖倾向（clean deep shadow values, crisp tonal contrast），"
                "亮部/逆光边/火花通透锐利，**避免**过度堆叠厚重白雾或发灰低对比哑光滤镜导致画面发闷；"
                "若用户提到雨/雪/风/飞沫等天气元素，用疏密有致、近虚远淡、带景深与明暗节奏的利落动态雨线/水雾充分体现气候张力，但不把细碎水珠糊满皮肤、刀身或屋瓦表面。\n"
                "6. 【显式排除约束】：在 `final_image_prompt` 末尾的 `【显式排除】` 段中，附简短精准的英文排除词"
                "（如 `no photorealistic skin pores or glossy wet skin, no noisy micro-textures, no excessive micro-details, "
                "no scattered bright white specular dots on dark surfaces, no unrequested ornate engravings or busy fabric patterns, "
                "no stray strand-by-strand hair noise, no floating debris clutter, no plastic sheen, no washed-out milky grey haze, "
                "no text, no subtitles, no watermark`；仅在用户未指定扁平/卡通/简笔画风时追加 `no cheap flat cartoon look`）。\n"
                "7. 【结构防穿帮硬约束】：明确人物手部五指关节与武器/道具数量结构干净准确，各自仅握持对应武器精准动作，独立轮廓不融合、不穿插。\n"
                f"8. {palette_text}\n"
                + (f"9. {optics_planner_note}\n" if optics_planner_note else "")
                + f"10. 【激活模板与基调】：{json.dumps(tpls, ensure_ascii=False)}；{json.dumps(tone, ensure_ascii=False)}\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
            )

        if has_refs:
            return (
                "你是带参考图生图/改图规划专家。请结合参考图与用户修改指令输出 JSON：\n"
                "1. 【身份与原貌锁定】：先观察参考图，提取必须保持不变的核心锚点（人物脸型、发色发型、瞳色、核心服饰或原图主体结构）写入 `anchor_summary`。\n"
                "2. 【精确改图指令】：在 `final_image_prompt` 中明确说明“基于参考图保持主体/人物身份与特征不变，仅按用户要求修改指定区域/背景/光影/动作”，不擅自替换未要求改动的部分。\n"
                f"3. {palette_text}\n"
                + (f"4. {optics_planner_note}\n" if optics_planner_note else "")
                + "5. 【安全检查】：若请求明显违法违规设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"anchor_summary\": \"...\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
            )

        if domain == "general" and not has_refs:
            explicit_style = str(activation.get("explicit_style_requested") or "").strip()
            style_line = (
                f"2. 【用户指定风格】：用户显式指定了风格「{explicit_style}」，请严格按该风格表现画面。\n"
                if explicit_style
                else (
                    "2. 【画风与媒介忠实原意】：若用户原话指定了画风或媒介（如写实摄影、水彩、油画、3D动画、像素风、手办、黏土等），严格按原话执行；"
                    "若用户未指定，请顺应题材选择最自然讨喜的生动画面表现（如自然光影插画、电影感CG或生动写实摄影），"
                    "严禁擅自把活生生的角色或动物硬改成“陶偶/树脂手办/静物摆件”或大面积留白的商业广告。\n"
                )
            )
            return (
                "你是通用视觉提示词规划专家。用户本次是一次普通日常生图请求（不是海报、不是信息图、不是PPT）。"
                "必须严格遵循以下原则输出 JSON（严禁写入任何井号色号）：\n"
                "1. 【用户原话最高优先级】：忠实完整地落地用户提到的所有主体、外貌体型、姿态表情、相对位置与互动关系，"
                "去掉“生成一个/画一张/帮我画”等元指令词，补全自然协调的场景背景、环境光影与镜头景别，使画面饱满生动。\n"
                f"{style_line}"
                "3. 【严禁擅自改成海报或编造文字】：除非用户原话明确要求在画面中出现指定文字（如招牌、标语、对话气泡、书名等），"
                "否则**严禁**做成海报/封面/杂志排版版面，**严禁**编造主标题、副标题、落款、标签或大面积纯白留白排版区；"
                "此时 `expected_visible_texts` 必须为空数组 `[]`，并在提示词末尾自然说明“完整纯视觉画面，无任何文字、标题、标签或水印”。\n"
                "4. 【自然色彩与光影】：按题材本身最真实、丰富、舒适的色彩搭配来描绘，不要把原本鲜活的角色强行压成单调黑白灰或白底暖金。\n"
                f"5. {palette_text}\n"
                "6. 【结构防穿帮】：确保人物/动物/生物的肢体、手指、腿脚、五官数量与透视结构自然准确，多主体并排时轮廓清晰不融合。\n"
                + (f"7. {optics_planner_note}\n" if optics_planner_note else "")
                + "8. 【安全检查】：若涉及暴力、色情或极端违法内容，设 safety_blocked=true。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": []}"
            )

        tpls = dp.get("matched_templates") or []
        extra_layout = dp.get("recommended_infographic_layout")
        layout_guidance = dp.get("layout_guidance") or []

        if extra_layout:
            struct_rule = (
                f"3. 【信息图动态版式骨架】：本次已按语义匹配版式 `{extra_layout['id']}`"
                f"（{extra_layout.get('summary', '')}），请严格按该结构组织 3～5 个精炼模块、清晰方向箭头/编号与单句短标签，"
                "保持充足留白，不要把不同语义一律画成四宫格。\n"
            )
        else:
            struct_rule = (
                "3. 【海报结构与落款】：建立清晰主标题、副标题、单一核心主视觉与底部克制落款层级；"
                "未提供电话/网址时不编造虚假号码，可用自然落款短语。\n"
            )

        return (
            "你是商业视觉与信息图提示词强化专家。必须严格遵循以下原则输出 JSON（`final_image_prompt` 全部使用正向、具体的介质/光线/构图/材质描述，不要堆砌否定句，严禁写入任何井号色号）：\n"
            "1. 【语义剥离】：严格区分「画面主视觉」与「时间/地点等版面落款文字」，举办地址作为底部信息栏文案排版（除非用户明确要求画建筑外观）。\n"
            "2. 【剥离元词】：去掉“做一张”、“要求整体有高级感”、“符合品牌配色”、“风格:xx”等元指令词，绝不印成画面文字。\n"
            f"{struct_rule}"
            + (f"4. {pos_style}\n" if pos_style else "")
            + f"5. {palette_text}\n"
            + f"6. 【激活模板】：{json.dumps(tpls, ensure_ascii=False)}\n"
            + (f"7. 【版式详情】：{json.dumps(extra_layout.get('sections') or {}, ensure_ascii=False)}\n" if extra_layout else "")
            + f"8. 【排版原则】：{json.dumps(layout_guidance, ensure_ascii=False)}\n"
            + (f"9. {avoid_note}\n" if avoid_note else "")
            + (f"10. {optics_planner_note}\n" if optics_planner_note else "")
            + "\n输出严格 JSON：{\"safety_blocked\": false, \"safety_reason\": \"\", \"final_image_prompt\": \"...\", \"expected_visible_texts\": [...]}"
        )

    def _build_image_critic_sys(
        self,
        activation: dict[str, Any],
        *,
        has_refs: bool,
        text_free: bool,
        shadow_taste: bool = True,
    ) -> str:
        domain = activation["domain"]
        dp = activation.get("domain_payload") or {}
        qa_list = dp.get("qa_checklist") or []
        univ = activation.get("universal_qa_checks") or []
        fix_dirs = dp.get("single_retry_fix_directions") or []
        profile = activation.get("style_profile") or {}
        slop_checks = _clean_str_list(profile.get("critic_slop_checks")) if (shadow_taste and isinstance(profile, dict)) else []
        _, optics_critic_hard, optics_critic_soft = self._spatial_optics_prompt_blocks(activation)

        if text_free:
            focus = (
                "【纯视觉无字图专项硬错核验】：1）检查画面是否干净无明显可见文字（不得出现中文、英文字母、数字、Logo文字、水印或伪文字涂鸦）；"
                "2）画面构图、光影与主体结构是否自然完整无明显畸变（海报底图需留意上下文字叠放区，PPT 封面与内容配图只需主体饱满无明显文字即可）。"
            )
        elif has_refs:
            focus = "【参考图对比硬错核验】：对照第一张原参考图与第二张生成图，检查：1）用户要求修改的部分是否到位；2）参考图人物五官/发型/服饰或主体结构是否走样；3）有无手部/肢体/文字穿帮。"
        elif domain == "anime":
            focus = "【动漫硬错核验】：1）刀剑/武器数量与手部握持是否穿帮；2）是否保持近景大透视动态张力；3）是否保留用户指定的光影色调。"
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
            f"- 修正方向参考：{json.dumps(fix_dirs, ensure_ascii=False)}\n\n"
            "输出严格 JSON：\n"
            "{\"passed\": true/false, \"hard_fail_items\": [...], \"failed_items\": [...], "
            "\"style_drift_items\": [...], \"taste_fail_items\": [...], "
            "\"retry_ops\": {\"replace\": [{\"find\": \"原提示词中引发硬错的短句\", \"with\": \"正向修正后的短句\"}], \"append\": [\"正向补充修正项\"]}, "
            f"\"single_retry_prompt\": \"\"{roi_schema}}}"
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
    ) -> tuple[Path, str, dict[str, Any]]:
        """随机顺序多模态硬错对比：硬错少者胜出，平局保留 v0，异常降级交付 v1。"""
        order = ["v0", "v1"] if _SYS_RNG.random() < 0.5 else ["v1", "v0"]
        img_a = v0_path if order[0] == "v0" else v1_path
        img_b = v1_path if order[0] == "v0" else v0_path
        imgs = ([clean_refs[0], img_a, img_b] if clean_refs else [img_a, img_b])

        ref_note = "第 1 张是原参考图，第 2 张是图 A，第 3 张是图 B。" if clean_refs else "第 1 张是图 A，第 2 张是图 B。"
        optics_list = _clean_str_list(optics_hard_checks)
        optics_note = (
            f" 此外，本次同步启用了空间/光学/手部专项硬错核验，请一并逐项客观核查：{json.dumps(optics_list, ensure_ascii=False)}。"
            if optics_list
            else ""
        )
        mode_note = (
            "本任务要求纯视觉无字底图：任何中文、英文字母、数字、Logo文字或伪文字涂鸦都算硬错。"
            if text_free
            else "硬错仅限：错别字/乱码/漏字、预期可见文字为空却擅自出现海报标题或多余文字水印、误印井号色号或元词、手部/肢体/武器穿帮、参考图人物/主体走样、文字糊到不可读。"
        ) + optics_note
        sys_p = (
            "你是双图硬错对比裁判。请勿按主观喜好评判“哪张更好看”，只需客观、分别列出图 A 与图 B 存在的真实硬性缺陷清单。"
            f"{ref_note}{mode_note}\n"
            "输出严格 JSON：{\"image_a_hard_errors\": [...], \"image_b_hard_errors\": [...], \"summary\": \"一句话客观说明\"}"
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
            data = res.data if isinstance(res.data, dict) else {}
            err_a = _clean_str_list(data.get("image_a_hard_errors"))
            err_b = _clean_str_list(data.get("image_b_hard_errors"))
            v0_errs = err_a if order[0] == "v0" else err_b
            v1_errs = err_b if order[0] == "v0" else err_a
            # 硬错更少胜出；数量相同保留 v0
            winner = "v1" if len(v1_errs) < len(v0_errs) else "v0"
            report = {
                "order": order,
                "v0_hard_errors": v0_errs,
                "v1_hard_errors": v1_errs,
                "v0_error_count": len(v0_errs),
                "v1_error_count": len(v1_errs),
                "winner": winner,
                "reason": "fewer_hard_errors" if len(v1_errs) != len(v0_errs) else "tie_keep_v0",
                "summary": str(data.get("summary") or ""),
            }
            (job_dir / f"compare_{tag}.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return (v1_path if winner == "v1" else v0_path), winner, report
        except Exception as exc:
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
    ) -> tuple[Path, str, dict[str, Any] | None, dict[str, Any] | None]:
        """核心单图闭环：生图 v0 -> 检查 1 次（异常降级放行 v0）-> 仅硬错触发最多 1 次 v1 -> 可选 v0/v1 硬错二选一。"""
        tag = _sanitize_path_token(tag, "img")
        clean_gen_prompt = _strip_hex_codes(prompt)
        gen_kwargs_v0: dict[str, Any] = {
            "prompt": clean_gen_prompt,
            "reference_images": clean_refs or None,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
        }
        if image_model:
            gen_kwargs_v0["model"] = image_model
        res_v0 = await self.client.generate_image(**gen_kwargs_v0)
        timings[f"generate_{tag}_v0"] = res_v0.elapsed_sec
        v0_path = job_dir / f"{tag}_v0.png"
        v0_path.write_bytes(res_v0.image_bytes)

        if not enable_critic:
            return v0_path, "v0", None, None

        critic_images = [clean_refs[0], v0_path] if clean_refs else [v0_path]
        try:
            critic_res = await self.client.generate_json(
                system_prompt=self._build_image_critic_sys(
                    activation,
                    has_refs=bool(clean_refs),
                    text_free=text_free,
                    shadow_taste=shadow_taste,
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
            verdict = {"passed": True, "critic_degraded": True, "error": type(exc).__name__}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        should_retry, shadow_flagged = _should_retry_from_verdict(verdict)
        verdict["shadow_taste_flagged"] = shadow_flagged

        optics_card = activation.get("spatial_optics_card")
        optics_hard_checks = (
            _clean_str_list(optics_card.get("critic_hard_checks"))
            if isinstance(optics_card, dict)
            else []
        )

        # 初审通过但命中了空间/光学/手部硬错卡且返回了合法 ROI 时，本机裁切 1:1 放大图复检 1 次（fail-open）
        raw_rois = verdict.get("inspect_rois")
        if (
            not should_retry
            and max_refinements >= 1
            and optics_hard_checks
            and isinstance(raw_rois, list)
            and raw_rois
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
                        "输出严格 JSON：{\"passed\": true/false, \"hard_fail_items\": [...], "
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
                    z_hard = _clean_str_list(zdata.get("hard_fail_items"))
                    z_passed = _is_verdict_passed(zdata)
                    verdict["zoom_critic_checked"] = True
                    verdict["zoom_critic_roi_count"] = len(zoom_crops)
                    if (not z_passed) and z_hard:
                        verdict["passed"] = False
                        verdict["hard_fail_items"] = _clean_str_list(
                            list(verdict.get("hard_fail_items") or []) + z_hard
                        )
                        verdict["failed_items"] = _clean_str_list(
                            list(verdict.get("failed_items") or []) + z_hard
                        )
                        if isinstance(zdata.get("retry_ops"), dict):
                            verdict["retry_ops"] = zdata["retry_ops"]
                        verdict["zoom_critic_triggered_retry"] = True
                        should_retry = True
            except Exception as exc:
                verdict["zoom_critic_degraded"] = True
                verdict["zoom_critic_error"] = type(exc).__name__

        verdict["retry_triggered"] = bool(should_retry and max_refinements >= 1)

        if not should_retry or max_refinements < 1:
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        retry_prompt, retry_strategy, lost_anchors = _build_controlled_retry_prompt(
            orig_prompt=clean_gen_prompt,
            verdict=verdict,
            expected_texts=expected_texts,
            explicit_color_markers=list(activation.get("explicit_color_markers") or []),
        )
        verdict["retry_strategy"] = retry_strategy
        verdict["lost_anchors_recovered"] = lost_anchors
        verdict["resolved_retry_prompt"] = retry_prompt
        (job_dir / f"critic_{tag}_v0.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        try:
            gen_kwargs_v1: dict[str, Any] = {
                "prompt": retry_prompt,
                "reference_images": clean_refs or None,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
            }
            if image_model:
                gen_kwargs_v1["model"] = image_model
            res_v1 = await self.client.generate_image(**gen_kwargs_v1)
        except Exception as exc:
            verdict = {**verdict, "v1_degraded": True, "v1_error": type(exc).__name__}
            (job_dir / f"critic_{tag}_v0.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            return v0_path, "v0", verdict, None

        timings[f"generate_{tag}_v1"] = res_v1.elapsed_sec
        v1_path = job_dir / f"{tag}_v1.png"
        v1_path.write_bytes(res_v1.image_bytes)

        if enable_compare:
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
            )
            return best_path, winner, verdict, cmp_report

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

        if req.ppt_mode == "visual_slide_pptx":
            # 整页视觉大片模式：严格上限 6 页，注入全局风格锁；逐页关闭审美重绘与 v0/v1 二选一
            target_pages = min(req.ppt_pages or 5, 6)
            style_lock = self._build_global_style_lock(activation, req.enable_color_rules)
            sys_prompt = (
                "你是视觉大片演示文稿策划师（整页图模式）。请根据用户主题规划演示大纲。\n"
                f"1. 【页数要求】：严格规划 {target_pages} 页（上限不超过 6 页）。\n"
                f"2. 【全局视觉风格锁（全套每页必须一致）】：{style_lock}\n"
                + (f"3. 【原仓风格要点】：{style_excerpt}" + (f"；建议：{style_do}" if style_do else "") + "\n" if style_excerpt else "")
                + f"4. {palette_text}\n"
                + (f"5. {avoid_note}\n" if avoid_note else "")
                + "6. 【输出规范】：每页 `image_prompt` 使用正向具体的视觉描述，严禁写入井号色号或否定句堆砌，每页文字精炼易读。\n\n"
                "输出严格 JSON：{\"safety_blocked\": false, \"deck_title\": \"简短文件名\", "
                "\"slides\": [{\"title\": \"...\", \"image_prompt\": \"完整的16:9幻灯片画面提示词\", \"speaker_notes\": \"...\"}]}"
            )
            plan_res = await self.client.generate_json(
                system_prompt=sys_prompt,
                user_prompt=f"PPT 主题与要求：{clean_prompt}",
                temperature=0.2,
            )
            timings["plan_ppt"] = plan_res.elapsed_sec
            plan_data = plan_res.data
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
            slides_raw = list(plan_data.get("slides") or [])[:target_pages]
            if not slides_raw:
                slides_raw = [{"title": clean_prompt[:24], "image_prompt": clean_prompt, "speaker_notes": ""}]
            plan_data["slides"] = slides_raw
            slide_imgs: list[Path] = []
            notes_list: list[str] = []
            lock_tag = str(profile.get("display_name") or "")
            for i, sl in enumerate(slides_raw):
                raw_sp = _strip_hex_codes(str(sl.get("image_prompt") or sl.get("title") or clean_prompt))
                if style_lock and (not lock_tag or lock_tag not in raw_sp):
                    locked_prompt = f"【整套共享视觉风格（第 {i+1}/{len(slides_raw)} 页）】{style_lock}\n【本页画面】{raw_sp}"
                else:
                    locked_prompt = raw_sp
                img_p, _, _, _ = await self._generate_and_single_check_image(
                    job_dir=job_dir,
                    tag=f"slide_{i+1}",
                    prompt=locked_prompt,
                    user_prompt=f"{clean_prompt} - 第{i+1}页 {sl.get('title', '')}",
                    aspect_ratio="16:9",
                    resolution=req.resolution,
                    activation=activation,
                    clean_refs=[],
                    expected_texts=[str(sl.get("title") or "")],
                    text_free=False,
                    enable_critic=req.enable_critic,
                    shadow_taste=False,       # 整图版 PPT 逐页关闭审美影子评判
                    enable_compare=False,     # 整图版 PPT 逐页关闭 v0/v1 二选一
                    max_refinements=req.max_refinements,
                    timings=timings,
                )
                slide_imgs.append(img_p)
                notes_list.append(str(sl.get("speaker_notes") or ""))
            fname = _safe_filename(str(plan_data.get("deck_title") or "演示文稿"), ".pptx")
            pptx_path = job_dir / fname
            await asyncio.to_thread(
                build_visual_fullbleed_deck_pptx,
                pptx_path,
                slide_images=slide_imgs,
                speaker_notes=notes_list,
            )
            return HarnessResult(
                job_id=job_id, job_dir=job_dir, final_image_path=slide_imgs[0],
                final_pptx_path=pptx_path, final_pptx_name=fname,
                status="PPT_DONE", category="ppt", render_track="visual_slide_pptx",
                template_id=profile_id or "visual_slide_pptx", aspect_ratio="16:9", resolution=req.resolution,
                spec=plan_data, selected_version="v0", style_profile_id=profile_id,
                color_rule_mode=activation.get("color_policy", ""),
                color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
                total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
            )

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
            + (f"2. {pos_style}" + (f"（原仓要点：{style_do}）" if style_do else "") + "\n" if pos_style else "")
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
            + "\n输出严格 JSON：{\"safety_blocked\": false, \"deck_title\": \"简短文件名\", \"cover_bg_prompt\": \"...\", "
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
        plan_data = plan_res.data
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

        cover_prompt = str(
            plan_data.get("cover_bg_prompt")
            or f"16:9 阳光明媚的现代高端商业场景摄影大片，主题围绕{clean_prompt}，色彩饱满自然、木质与绿植光影层次丰富，主体偏向画面右侧，纯视觉无任何文字。"
        ).strip()
        cover_bg, cover_ver, cover_critic, cover_cmp = await self._generate_and_single_check_image(
            job_dir=job_dir, tag="cover_bg", prompt=cover_prompt, user_prompt=f"{clean_prompt}（封面高清大片，纯视觉无字）",
            aspect_ratio="16:9", resolution=req.resolution,
            activation=activation, clean_refs=[], expected_texts=[], text_free=True,
            enable_critic=req.enable_critic, shadow_taste=True,
            enable_compare=req.enable_v0_v1_compare,
            max_refinements=req.max_refinements, timings=timings,
        )

        max_ed_pages = min(req.ppt_pages or 8, 15)
        slides_list = list(plan_data.get("slides") or [])[:max_ed_pages]
        if not slides_list:
            slides_list = [{"layout": "title_cover", "section_tag": "", "title": clean_prompt[:24], "subtitle": "", "items": []}]
        plan_data["slides"] = slides_list

        # 生成最多 2 张内页真实场景配图（单张失败优雅降级，绝不中断整份 PPT 交付）
        slide_visuals: dict[str, Path] = {}
        raw_assets = plan_data.get("content_images") if isinstance(plan_data.get("content_images"), list) else []
        for idx_a, asset in enumerate(raw_assets[:2]):
            if not isinstance(asset, dict):
                continue
            raw_aid = str(asset.get("id") or f"img_{idx_a + 1}").strip()
            safe_aid = _sanitize_path_token(raw_aid, f"img_{idx_a + 1}")
            aprompt = str(asset.get("prompt") or "").strip()
            if not aprompt:
                continue
            try:
                vis_path, _, _, _ = await self._generate_and_single_check_image(
                    job_dir=job_dir,
                    tag=f"visual_{safe_aid}",
                    prompt=aprompt,
                    user_prompt=f"{clean_prompt}（内页配图 {safe_aid}：{asset.get('caption', '')}，纯视觉无字）",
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
                )
                slide_visuals[safe_aid] = vis_path
                if raw_aid and raw_aid != safe_aid:
                    slide_visuals[raw_aid] = vis_path
            except Exception as exc:
                try:
                    (job_dir / f"visual_{safe_aid}_error.txt").write_text(
                        f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
                    )
                except OSError:
                    pass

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
        )

        return HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=cover_bg,
            final_pptx_path=pptx_path, final_pptx_name=fname,
            status="PPT_DONE", category="ppt", render_track="editable_pptx",
            template_id=profile_id or "editable_pptx", aspect_ratio="16:9", resolution=req.resolution,
            spec=plan_data, v0_verdict=cover_critic, compare_verdict=cover_cmp,
            selected_version=cover_ver, style_profile_id=profile_id,
            layout_engine="python-pptx",
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
            total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
        )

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
            gif_res = await self.client.generate_gif(**gif_call_kwargs)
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

        if clean_refs:
            gif_refs = clean_refs
        else:
            base_prompt = _strip_hex_codes(str(plan.get("base_image_prompt") or clean_prompt).strip())
            base_res = await self.client.generate_image(
                prompt=base_prompt,
                reference_images=None,
                aspect_ratio=aspect_ratio,
                resolution=req.resolution,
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

        gif_res = await self.client.generate_gif(
            prompt=motion_prompt,
            reference_images=gif_refs,
            strategy=strategy,
            frame_count=frame_count,
            frame_duration_ms=frame_duration_ms,
            aspect_ratio=aspect_ratio,
            timeout_sec=480.0,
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
        await asyncio.to_thread(_prune_old_jobs, self.jobs_root)
        job_id = req.job_id or f"job_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        job_dir = self.jobs_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        timings: dict[str, float] = {}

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
                job_id=job_id,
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
            return await self._run_gif_job(
                req=req,
                clean_prompt=clean_prompt,
                clean_refs=clean_refs,
                job_id=job_id,
                job_dir=job_dir,
                timings=timings,
            )

        t_act = time.perf_counter()
        domain_override = req.category_hint if req.category_hint in ("poster", "anime", "ppt", "general") else None
        if req.editable_poster and domain_override is None:
            domain_override = "poster"
        activation = self.kb_router.match_and_activate(
            clean_prompt,
            has_reference_image=has_refs,
            domain_override=domain_override,
            style_hint=effective_style_hint,
        )
        timings["activate"] = round(time.perf_counter() - t_act, 4)
        (job_dir / "activation.json").write_text(
            json.dumps(activation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        domain = activation["domain"]
        profile = activation.get("style_profile") or {}
        profile_id = str(profile.get("profile_id") or "")
        aspect_ratio = self._infer_aspect_ratio(req, domain)

        plan_res = await self.client.generate_json(
            system_prompt=self._build_image_planner_sys(
                activation,
                has_refs=has_refs,
                editable_poster=req.editable_poster,
                enable_color_rules=req.enable_color_rules,
            ),
            user_prompt=f"用户原始需求：{clean_prompt}\n目标画幅比例：{aspect_ratio}",
            images=clean_refs or None,
            temperature=0.2,
        )
        timings["plan"] = plan_res.elapsed_sec
        plan_data = plan_res.data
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

        resolved_img_model = (
            self.client.resolve_image_model(req.image_channel)
            if (req.image_channel and hasattr(self.client, "resolve_image_model"))
            else None
        )
        effective_img_model = resolved_img_model or str(getattr(getattr(self.client, "config", None), "image_model", "") or "")

        if req.editable_poster:
            bg_prompt = str(plan_data.get("bg_image_prompt") or clean_prompt).strip()
            bg_prompt = self._apply_handedness_precheck(
                activation=activation, plan_data=plan_data, base_prompt=bg_prompt, job_dir=job_dir, timings=timings
            )
            poster_spec = plan_data.get("poster_spec") or {"title": clean_prompt[:20]}
            bg_path, sel_ver, verdict, cmp_report = await self._generate_and_single_check_image(
                job_dir=job_dir, tag="poster_bg", prompt=bg_prompt, user_prompt=clean_prompt,
                aspect_ratio=aspect_ratio, resolution=req.resolution,
                activation=activation, clean_refs=clean_refs, expected_texts=[], text_free=True,
                enable_critic=req.enable_critic, shadow_taste=True,
                enable_compare=req.enable_v0_v1_compare,
                max_refinements=req.max_refinements, timings=timings,
                image_model=resolved_img_model,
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
            )
            return HarnessResult(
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
                total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
            )

        final_prompt = str(plan_data.get("final_image_prompt") or clean_prompt).strip()
        final_prompt = self._apply_handedness_precheck(
            activation=activation, plan_data=plan_data, base_prompt=final_prompt, job_dir=job_dir, timings=timings
        )
        expected_texts = [str(x) for x in (plan_data.get("expected_visible_texts") or []) if str(x).strip()]
        img_path, sel_ver, verdict, cmp_report = await self._generate_and_single_check_image(
            job_dir=job_dir, tag="img", prompt=final_prompt, user_prompt=clean_prompt,
            aspect_ratio=aspect_ratio, resolution=req.resolution,
            activation=activation, clean_refs=clean_refs, expected_texts=expected_texts, text_free=False,
            enable_critic=req.enable_critic, shadow_taste=(domain not in ("anime", "general")),
            enable_compare=req.enable_v0_v1_compare,
            max_refinements=req.max_refinements, timings=timings,
            image_model=resolved_img_model,
        )
        final_path = job_dir / "final.png"
        shutil.copy2(img_path, final_path)

        matched_tpls = [t["id"] for t in (activation.get("domain_payload") or {}).get("matched_templates") or []]
        return HarnessResult(
            job_id=job_id, job_dir=job_dir, final_image_path=final_path,
            status="PASS_AFTER_EDIT" if sel_ver == "v1" else "PASS",
            category=domain, render_track=activation.get("prompt_reinforcement_mode", ""),
            template_id=profile_id or (matched_tpls[0] if matched_tpls else domain),
            aspect_ratio=aspect_ratio, resolution=req.resolution,
            spec=plan_data, v0_verdict=verdict, compare_verdict=cmp_report,
            selected_version=sel_ver, image_model_used=effective_img_model, style_profile_id=profile_id,
            color_rule_mode=activation.get("color_policy", ""),
            color_palette_id=",".join(p["palette_id"] for p in (activation.get("selected_palettes") or [])) or profile_id,
            total_elapsed_sec=round(sum(timings.values()), 2), step_timings=timings,
        )
