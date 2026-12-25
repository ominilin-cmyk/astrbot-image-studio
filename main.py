"""AstrBot Image Studio（精画工坊 v3.1.0）插件主入口。

特点：
- 轻量免本地模型：不依赖本地显卡、Docker 或 ComfyUI，零侵入现有聊天、人格或其他生图插件；
- 内置 10 仓宽松协议视觉设计知识库（visual_kb，686 套原仓色板 + 7 套 MIT 风格档案 + 三档色彩优先级）与按需空间光学物理核对卡；
- 本机前后处理增强：命中镜面/水面/手部/纸艺等关键词时，自动启用反射矩阵手性硬算与 Critic 局部 1:1 放大复检（异常 fail-open）；
- 多厂商 API 通道解耦混搭：支持 OpenRouter（GPT Image 2.5/2.6 双通道与原生 GIF）、DeepSeek V4.1 Flash、Gemini、阿里云百炼、OpenAI 及兼容中转站，并保留 Codex CLI / Responses 订阅桥接（详见 README 风控提示）；
- 严格口令门禁：仅保留「生图 <描述>」「改图 <描述>」（支持前置 2.5 / 2.6 通道切换；含「可编辑」「能编辑」输出单页可编辑海报 .pptx，含独立词 gif 输出循环动图）、
  「生图帮助」（私聊免 @，群聊必须 @bot 生图帮助）以及「@bot 生成PPT <主题>」（大小写均可）；
- 闭环契约：局部激活 -> 强化提示词生图 -> 回检 1 次（按需局部放大复检） -> 合格放行 / 不合格仅修改 1 次后直接放行；
- 空白状态下即可直接加载并响应「生图帮助」，填好任意厂商 API Key 即可开箱使用。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, AtAll, Image as AstrImage, Plain, Reply
from astrbot.api.star import Context, Star, StarTools, register

from .delivery import (
    DeliveryUnconfirmedError,
    GIF_ACK_LINES,
    HELP_TEXT,
    PPT_HELP_TEXT,
    TransportUnavailableError,
    send_ack,
    send_final_file,
    send_final_image,
    send_text,
)
from .followup import (
    ACTION_KIND_LABELS,
    compute_file_sha256,
    format_version_list_text,
    load_resume_manifest,
    parse_deterministic_text_edits,
    parse_deterministic_text_edits_detailed,
    rebuild_parsed_intent_from_manifest,
    resolve_manifest_deliverable,
    resolve_manifest_ref_files,
    resolve_manifest_source_asset,
)
from .harness import (
    HarnessRequest,
    ImageHarnessEngine,
    _clamp_visual_ppt_deck_retries,
    _is_matching_rgba_markup,
)
from .intent import ParsedIntent, parse_followup_intent, parse_intent, parse_ppt_command_rest
from .metrics import MetricsLogger
from .policy import ImageBudgetContext, PolicyConfig, PolicyDenied, SharedPolicyStore
from .providers import (
    ProviderAPIError,
    ProviderConfigError,
    UnifiedModelClient,
    build_unified_config_from_plugin_cfg,
)
from .references import (
    ReferenceLoadError,
    extract_reference_images,
    extract_reference_images_detailed,
    has_empty_reply_without_images,
)

PLUGIN_NAME = "astrbot_plugin_image_studio"
PLUGIN_REPO = "https://github.com/ominilin-cmyk/astrbot-image-studio"

_AT_PPT_PREFIX_RE = re.compile(
    r"^(?:@[^\s\u2005\r\n]+[\u2005 \t]+)+(?P<rest>生成ppt(?=$|[\s:：,，]).*)$",
    re.IGNORECASE | re.DOTALL,
)
_PPT_HEAD_RE = re.compile(
    r"^(?P<rest>生成ppt(?=$|[\s:：,，]).*)$",
    re.IGNORECASE | re.DOTALL,
)
_AT_HELP_PREFIX_RE = re.compile(
    r"^(?:@[^\s\u2005\r\n]+[\u2005 \t]+)+/?生图帮助$",
)
_BARE_HELP_RE = re.compile(r"^/?生图帮助$")
_VIRTUAL_SELF_IDS = frozenset({"", "qq_official", "unknown_selfid"})


def _resolve_default_data_dir() -> Path:
    """优先使用 AstrBot 标准插件数据目录；离线单测无宿主时回退至本地 .runtime。"""
    try:
        data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        if data_dir:
            p = Path(data_dir)
            p.mkdir(parents=True, exist_ok=True)
            return p
    except Exception:
        pass
    fallback = Path(__file__).resolve().parent / ".runtime"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _will_use_codex_gif_backend(cfg: dict[str, Any]) -> bool:
    """轻量判断当前配置下的 GIF 任务是否会路由到 Codex 本地沙箱后端。"""
    gif_p = str(cfg.get("gif_provider") or "auto").strip().lower() or "auto"
    if gif_p == "codex_subscription":
        return True
    if gif_p in {"openrouter_images_26", "openai_images_26"}:
        return False
    gif_model = str(cfg.get("gif_model") or "").strip().lower()
    explicit_native = bool(
        str(cfg.get("gif_api_base") or "").strip()
        or str(cfg.get("gif_api_key") or "").strip()
        or str(cfg.get("gif_env_file_path") or "").strip()
        or gif_model.startswith(("gpt-image-2.6", "openai/gpt-image-2.6"))
    )
    if explicit_native:
        return False
    img_p = str(cfg.get("image_provider") or "gemini_native").strip().lower()
    return img_p == "codex_subscription"


def _extract_strict_ppt_body(event: AstrMessageEvent) -> str | None:
    """严格门禁：仅接受「@bot（空格）生成PPT」（大小写均可），其他一律返回 None。"""
    platform = str(event.get_platform_name() or "")
    is_group = bool(event.get_group_id())
    self_id = str(event.get_self_id() or "")
    chain = list(event.get_messages() or [])
    text = str(event.get_message_str() or "").strip()

    for part in chain:
        if isinstance(part, AtAll):
            return None
        if isinstance(part, At):
            qq_val = str(part.qq)
            if qq_val not in {self_id, "qq_official"}:
                return None

    if platform == "wechat_native" and is_group:
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return None
        mentions = raw.get("mentions") or {}
        if not mentions.get("self") or mentions.get("all") or mentions.get("state") not in (None, "known"):
            return None
        raw_body = raw.get("body")
        if isinstance(raw_body, str) and raw_body.strip():
            m = _AT_PPT_PREFIX_RE.match(raw_body.strip())
            return m.group("rest").strip() if m else None
        m = _PPT_HEAD_RE.match(text)
        return m.group("rest").strip() if m else None

    if platform == "qq_official" and is_group:
        has_real_bot_at = any(
            isinstance(part, At) and str(part.qq) in {self_id, "qq_official"}
            for part in chain
        )
        if has_real_bot_at:
            m_prefix = _AT_PPT_PREFIX_RE.match(text)
            if m_prefix:
                return m_prefix.group("rest").strip()
            m_head = _PPT_HEAD_RE.match(text)
            return m_head.group("rest").strip() if m_head else None
        if getattr(event, "is_at_or_wake_command", False):
            m_prefix = _AT_PPT_PREFIX_RE.match(text)
            return m_prefix.group("rest").strip() if m_prefix else None
        return None

    if is_group:
        has_real_bot_at = any(
            isinstance(part, At) and str(part.qq) == self_id and self_id not in _VIRTUAL_SELF_IDS
            for part in chain
        )
        if has_real_bot_at:
            m_prefix = _AT_PPT_PREFIX_RE.match(text)
            if m_prefix:
                return m_prefix.group("rest").strip()
            m_head = _PPT_HEAD_RE.match(text)
            return m_head.group("rest").strip() if m_head else None
        if getattr(event, "is_at_or_wake_command", False):
            m_prefix = _AT_PPT_PREFIX_RE.match(text)
            return m_prefix.group("rest").strip() if m_prefix else None
        return None

    # 私聊：必须显式手打「@bot 空格 生成PPT」
    m_dm = _AT_PPT_PREFIX_RE.match(text)
    return m_dm.group("rest").strip() if m_dm else None


def _extract_help_intent(event: AstrMessageEvent) -> ParsedIntent | None:
    """生图帮助门禁：群聊必须「@机器人 生图帮助」；私聊不需要 @（直接发「生图帮助」或带 @ 均可）。"""
    platform = str(event.get_platform_name() or "")
    is_group = bool(event.get_group_id())
    self_id = str(event.get_self_id() or "")
    chain = list(event.get_messages() or [])
    text = str(event.get_message_str() or "").strip()

    for part in chain:
        if isinstance(part, AtAll):
            return None
        if isinstance(part, At):
            qq_val = str(part.qq)
            if qq_val not in {self_id, "qq_official"}:
                return None
        elif not isinstance(part, (Plain, Reply)):
            return None

    if not is_group:
        if platform == "wechat_native":
            raw = getattr(event.message_obj, "raw_message", None)
            if isinstance(raw, dict):
                mentions = raw.get("mentions") or {}
                if mentions.get("all") or (not mentions.get("self") and mentions.get("userIds")):
                    return None
        if _BARE_HELP_RE.match(text) or _AT_HELP_PREFIX_RE.match(text):
            return ParsedIntent(kind="help")
        return None

    if platform == "wechat_native":
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return None
        mentions = raw.get("mentions") or {}
        if (
            mentions.get("self") is not True
            or mentions.get("all")
            or mentions.get("state") not in (None, "known")
        ):
            return None
        raw_body = raw.get("body")
        if isinstance(raw_body, str) and raw_body.strip():
            return ParsedIntent(kind="help") if _AT_HELP_PREFIX_RE.match(raw_body.strip()) else None
        return ParsedIntent(kind="help") if _BARE_HELP_RE.match(text) else None

    allowed_at_ids = {self_id, "qq_official"} if platform == "qq_official" else ({self_id} - _VIRTUAL_SELF_IDS)
    has_group_bot_at = any(
        isinstance(part, At) and str(part.qq) in allowed_at_ids
        for part in chain
    )
    if has_group_bot_at and (_BARE_HELP_RE.match(text) or _AT_HELP_PREFIX_RE.match(text)):
        return ParsedIntent(kind="help")
    if getattr(event, "is_at_or_wake_command", False) and _AT_HELP_PREFIX_RE.match(text):
        return ParsedIntent(kind="help")
    return None


class ImageHarnessFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: Any) -> bool:
        platform = str(event.get_platform_name() or "")
        if not platform:
            return False
        if event.get_sender_id() == event.get_self_id():
            return False

        # 1. 优先判定严格 PPT 口令：@bot (空格) 生成PPT
        ppt_rest = _extract_strict_ppt_body(event)
        if ppt_rest is not None:
            parsed_ppt = parse_ppt_command_rest(ppt_rest)
            if parsed_ppt is not None:
                event.set_extra("image_harness_intent", parsed_ppt)
                return True

        # 2. 判定 生图帮助（群聊必须 @bot 生图帮助；私聊无需 @）
        help_intent = _extract_help_intent(event)
        if help_intent is not None:
            event.set_extra("image_harness_intent", help_intent)
            return True

        # 3. 常规 生图 / 改图 判定
        self_mentions = {str(event.get_self_id())}
        if platform == "qq_official" and event.is_private_chat():
            self_mentions.add("qq_official")

        is_group = bool(event.get_group_id())
        if is_group and platform != "wechat_native" and not event.is_at_or_wake_command:
            return False

        for part in event.get_messages():
            if isinstance(part, AtAll):
                return False
            if isinstance(part, At) and str(part.qq) not in self_mentions:
                return False
            if not isinstance(part, (At, Plain, Reply, AstrImage)):
                return False

        if platform == "wechat_native":
            raw = getattr(event.message_obj, "raw_message", None)
            if not isinstance(raw, dict):
                if is_group:
                    return False
            else:
                mentions = raw.get("mentions") or {}
                if is_group and not mentions.get("self") and not event.is_at_or_wake_command:
                    return False
                if not mentions.get("self") and (mentions.get("userIds") or mentions.get("all")):
                    return False

        parsed = parse_intent(event.get_message_str())
        if parsed is None:
            parsed = parse_followup_intent(event.get_message_str())
        if parsed is None:
            return False

        event.set_extra("image_harness_intent", parsed)
        return True


@register(
    PLUGIN_NAME,
    "ominilin-cmyk",
    "面向不想部署本地模型用户的轻量 AstrBot 云端视觉插件（10 仓视觉知识库、按需空间光学核对与手性硬算、局部放大复检、可编辑海报/PPTX、单张创作规划试点、已选作品续改与版本回退、OpenRouter 2.5/2.6 双通道与双引擎 GIF）",
    "3.1.0",
    PLUGIN_REPO,
)
class ImageHarnessPlugin(Star):
    def __init__(self, context: Context, config: dict[str, Any] | None = None):
        super().__init__(context)
        self.cfg = dict(config or {})
        self._data_dir = _resolve_default_data_dir()
        db_path = str(self.cfg.get("shared_state_db") or "").strip()
        self.policy_store = SharedPolicyStore(
            Path(db_path).expanduser() if db_path else (self._data_dir / "state.db")
        )
        self._engine: ImageHarnessEngine | None = None
        self._engine_sig: tuple[Any, ...] | None = None

    def _allowed_platforms(self) -> set[str]:
        raw = self.cfg.get("allowed_platforms") or []
        return {str(x).strip() for x in raw if str(x).strip()}

    @staticmethod
    def _safe_int(val: Any, default: int) -> int:
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def _str_list(self, key: str) -> tuple[str, ...]:
        raw = self.cfg.get(key)
        if isinstance(raw, str):
            return tuple(line.strip() for line in raw.splitlines() if line.strip())
        if isinstance(raw, (list, tuple)):
            return tuple(str(x).strip() for x in raw if str(x).strip())
        return ()

    def _policy_config(self) -> PolicyConfig:
        return PolicyConfig(
            owner_only=bool(self.cfg.get("owner_only", True)),
            admin_user_ids=self._str_list("admin_user_ids"),
            allowed_groups=self._str_list("allowed_groups"),
            allowed_users=self._str_list("allowed_users"),
            max_concurrency=int(self.cfg.get("max_concurrency", 1)),
            user_cooldown_sec=int(self.cfg.get("user_cooldown_sec", 45)),
            per_user_daily_limit=int(self.cfg.get("per_user_daily_limit", 5)),
            per_group_daily_limit=int(self.cfg.get("per_group_daily_limit", 20)),
            global_daily_limit=int(self.cfg.get("global_daily_limit", 50)),
            lease_ttl_sec=600,
            busy_lines=self._str_list("busy_lines"),
            cooldown_lines=self._str_list("cooldown_lines"),
            quota_lines=self._str_list("quota_lines"),
        )

    def _resolve_jobs_root(self) -> Path:
        raw = str(self.cfg.get("jobs_root") or "").strip()
        return Path(raw).expanduser() if raw else (self._data_dir / "jobs")

    def _engine_config_signature(self) -> tuple[Any, ...]:
        keys = (
            "vlm_provider", "vlm_api_base", "vlm_api_key", "vlm_env_file_path",
            "vlm_model", "vlm_thinking_level", "vlm_proxy",
            "image_provider", "image_api_base", "image_api_key", "image_env_file_path",
            "image_model", "image_model_25", "image_model_26", "image_quality", "image_proxy", "codex_path", "codex_home",
            "gif_provider", "gif_api_base", "gif_api_key", "gif_env_file_path", "gif_model", "gif_proxy",
            "api_key", "api_base", "env_file_path", "proxy", "enable_metrics_log", "followup_ttl_sec",
        )
        return (*(str(self.cfg.get(k) or "").strip() for k in keys), str(self._resolve_jobs_root()))

    def _get_engine(self) -> ImageHarnessEngine:
        sig = self._engine_config_signature()
        if self._engine is None or (self._engine_sig is not None and self._engine_sig != sig):
            unified_cfg = build_unified_config_from_plugin_cfg(
                self.cfg,
                default_env_path=None,
            )
            client = UnifiedModelClient(unified_cfg)
            self._engine = ImageHarnessEngine(
                client=client,
                jobs_root=self._resolve_jobs_root(),
                metrics_logger=MetricsLogger(
                    self._data_dir,
                    enabled=bool(self.cfg.get("enable_metrics_log", True)),
                ),
                followup_ttl_sec=int(self.cfg.get("followup_ttl_sec", 1800)),
            )
            self._engine_sig = sig
        return self._engine

    async def _record_completed_work(
        self,
        *,
        selected_edit_enabled: bool,
        scope_key: str,
        result: Any,
        action_kind: str,
        new_chain: bool,
        parent_version_no: int | None = None,
        expected_chain_id: str | None = None,
        seed_legacy_base: dict[str, Any] | None = None,
        summary: str = "",
    ) -> None:
        ttl_sec = self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800)
        if not selected_edit_enabled:
            await asyncio.to_thread(
                self.policy_store.record_last_job,
                scope_key=scope_key,
                job_id=result.job_id,
                job_dir_name=result.job_dir.name,
                render_track=result.render_track,
                ttl_sec=ttl_sec,
            )
            return
        orig_sha = ""
        img_p = getattr(result, "final_image_path", None)
        pptx_p = getattr(result, "final_pptx_path", None)
        if (
            pptx_p is None
            and result.render_track not in {"editable_poster_pptx", "editable_pptx", "visual_slide_pptx", "gif"}
            and img_p is not None
            and Path(img_p).is_file()
        ):
            try:
                orig_sha = await asyncio.to_thread(compute_file_sha256, Path(img_p))
            except OSError:
                orig_sha = ""
        await asyncio.to_thread(
            self.policy_store.record_work_version,
            scope_key=scope_key,
            job_id=result.job_id,
            job_dir_name=result.job_dir.name,
            render_track=result.render_track,
            action_kind=action_kind,
            summary=summary,
            original_sha256=orig_sha,
            new_chain=new_chain,
            parent_version_no=parent_version_no,
            expected_chain_id=expected_chain_id,
            seed_legacy_base=seed_legacy_base,
            ttl_sec=ttl_sec,
        )

    @filter.custom_filter(ImageHarnessFilter, priority=245050)
    async def handle_image_harness(self, event: AstrMessageEvent):
        if not self.cfg.get("enabled", True):
            return
        platform = str(event.get_platform_name() or "")
        allowed_platforms = self._allowed_platforms()
        if allowed_platforms and platform not in allowed_platforms:
            return

        parsed: ParsedIntent | None = event.get_extra("image_harness_intent")
        if parsed is None:
            return
        selected_edit_enabled = bool(self.cfg.get("enable_selected_edit", False))
        is_fresh_generate_intent = parsed.kind == "generate"

        user_id = str(event.get_sender_id() or "")
        group_id = str(event.get_group_id() or "")
        is_admin = bool(getattr(event, "is_admin", lambda: False)())
        policy_cfg = self._policy_config()
        effective_admin = is_admin or bool(user_id and user_id in policy_cfg.admin_user_ids)
        scope_key = f"{platform}:{group_id or 'dm'}:{user_id}"

        # P1-A：对续改类口令在 stop_event() 之前先做无副作用开关/权限/上一单预检；未启用/无权限/无记录/已过期直接放行给日常聊天
        followup_last_job: dict[str, Any] | None = None
        if parsed.kind == "followup":
            if (
                parsed.followup_action in {"edit_selected", "revert_prev", "select_version", "list_versions"}
                and not selected_edit_enabled
            ):
                return
            try:
                self.policy_store.check_permission(
                    policy_cfg,
                    is_admin=effective_admin,
                    user_id=user_id,
                    group_id=group_id,
                )
            except PolicyDenied:
                return
            if selected_edit_enabled:
                followup_last_job = await asyncio.to_thread(self.policy_store.get_active_work_version, scope_key)
            else:
                followup_last_job = await asyncio.to_thread(self.policy_store.get_last_job, scope_key)
            if followup_last_job is None:
                return

        event.stop_event()

        try:
            self.policy_store.check_permission(
                policy_cfg,
                is_admin=effective_admin,
                user_id=user_id,
                group_id=group_id,
            )
        except PolicyDenied as exc:
            await send_text(event, str(exc))
            return

        # A1 续改与第 4 阶段（原地续改 / 版本回退 / 选版 / 查看版本）分支处理
        followup_staged_refs: list[Path] = []
        is_regen_followup = False
        is_selected_edit_followup = False
        selected_edit_instruction = ""
        selected_edit_base_job_dir = ""
        selected_edit_base_path: Path | None = None
        selected_edit_base_sha256 = ""
        selected_edit_base_version_no: int | None = None
        selected_edit_base_chain_id: str | None = None
        selected_edit_seed_legacy: dict[str, Any] | None = None
        selected_edit_resolution: str | None = None
        selected_edit_channel: str | None = None

        if parsed.kind == "followup":
            assert followup_last_job is not None
            action = parsed.followup_action or ""

            if action == "list_versions":
                chain_info = await asyncio.to_thread(self.policy_store.list_work_versions, scope_key)
                if chain_info is None:
                    await send_text(event, "当前没有可查看的历史版本。")
                    return
                await send_text(event, format_version_list_text(chain_info))
                return

            if action in ("revert_prev", "select_version"):
                lock_tok: str | None = None
                target_ver: dict[str, Any] | None = None
                try:
                    await asyncio.to_thread(
                        self.policy_store.check_and_touch_followup_cooldown,
                        platform=platform, user_id=user_id, is_admin=effective_admin,
                    )
                    lock_tok = self.policy_store.acquire_followup_lock(scope_key)
                    target_ver = await asyncio.to_thread(
                        self.policy_store.resolve_target_work_version,
                        scope_key,
                        version_no=parsed.version_target,
                        revert_prev=(action == "revert_prev"),
                    )
                    loaded_t = load_resume_manifest(self._resolve_jobs_root(), target_ver["job_dir_name"])
                    if loaded_t is None:
                        await send_text(event, f"第 {target_ver['version_no']} 版的原文件已过期清理，当前选中版本保持不变。")
                        return
                    t_dir, t_mf = loaded_t
                    deliv_path, deliv_kind, deliv_name = resolve_manifest_deliverable(t_dir, t_mf)
                    if deliv_path is None:
                        await send_text(event, f"第 {target_ver['version_no']} 版的成品文件已缺失，当前选中版本保持不变。")
                        return
                    if deliv_kind == "pptx":
                        await send_final_file(event, deliv_path, platform=platform, file_name=deliv_name)
                    else:
                        await send_final_image(event, deliv_path, platform=platform)
                    await asyncio.to_thread(
                        self.policy_store.commit_work_version_selection,
                        scope_key,
                        chain_id=target_ver["chain_id"],
                        target_version_no=int(target_ver["version_no"]),
                        ttl_sec=self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800),
                    )
                    v_label = ACTION_KIND_LABELS.get(str(target_ver.get("action_kind") or ""), "历史版本")
                    if target_ver.get("already_active"):
                        confirm_msg = f"当前已处于第 {target_ver['version_no']} 版（{v_label}），已重新发送原成品（未消耗生图次数）。"
                    else:
                        verb = "恢复至" if action == "revert_prev" else "切换至"
                        confirm_msg = f"已{verb}第 {target_ver['version_no']} 版（{v_label}），本次未消耗生图次数。"
                    try:
                        await send_text(event, confirm_msg)
                    except Exception as notify_exc:
                        logger.warning("[精画工坊] 版本切换提示发送失败：%s", type(notify_exc).__name__)
                except TransportUnavailableError as exc:
                    logger.warning("[精画工坊] 版本切换成品提交前通道不可用，不更新指针：%s", exc)
                    await send_text(event, "目标版本文件已找到，但当前文件发送通道暂不可用，当前版本保持不变，请稍后再试。")
                except DeliveryUnconfirmedError as exc:
                    logger.warning("[精画工坊] 版本切换成品投递未确认，推进指针且不重发：%s", exc)
                    if target_ver is not None:
                        try:
                            await asyncio.to_thread(
                                self.policy_store.commit_work_version_selection,
                                scope_key,
                                chain_id=target_ver["chain_id"],
                                target_version_no=int(target_ver["version_no"]),
                                ttl_sec=self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800),
                            )
                        except Exception:
                            pass
                except (PolicyDenied, FileNotFoundError, ValueError) as exc:
                    await send_text(event, str(exc))
                except Exception as exc:
                    logger.warning("[精画工坊] 版本切换异常：%s", type(exc).__name__, exc_info=True)
                    await send_text(event, "版本切换失败，当前版本保持不变，请稍后再试。")
                finally:
                    if lock_tok:
                        self.policy_store.release_followup_lock(scope_key, lock_tok)
                return

            if action in ("edit_text", "recolor"):
                lock_tok = None
                text_quota_day: str | None = None
                f_res = None
                try:
                    await asyncio.to_thread(
                        self.policy_store.check_and_touch_followup_cooldown,
                        platform=platform, user_id=user_id, is_admin=effective_admin,
                    )
                    lock_tok = self.policy_store.acquire_followup_lock(scope_key)
                    engine = self._get_engine()
                    if action == "edit_text":
                        det_info = parse_deterministic_text_edits_detailed(
                            parsed.prompt, followup_last_job.get("render_track", "")
                        )
                        needs_vlm = (not effective_admin) or (det_info is None)
                        if needs_vlm and not effective_admin:
                            text_quota_day = await asyncio.to_thread(
                                self.policy_store.reserve_followup_text_quota,
                                platform=platform, user_id=user_id, is_admin=effective_admin,
                            )
                        f_res = await engine.run_followup_edit_text(
                            job_dir_name=followup_last_job["job_dir_name"],
                            instruction=parsed.prompt,
                            is_admin=effective_admin,
                        )
                    else:
                        f_res = await engine.run_followup_recolor(
                            job_dir_name=followup_last_job["job_dir_name"],
                            color_query=parsed.prompt,
                        )
                    if f_res.status == "SAFETY_BLOCKED" or f_res.final_pptx_path is None:
                        await send_text(event, f_res.user_notice or "续改内容未通过安全复核，已拦截。")
                        return
                    await send_final_file(
                        event, f_res.final_pptx_path, platform=platform,
                        file_name=f_res.final_pptx_name or f_res.final_pptx_path.name,
                    )
                    await self._record_completed_work(
                        selected_edit_enabled=selected_edit_enabled,
                        scope_key=scope_key,
                        result=f_res,
                        action_kind=action,
                        new_chain=False,
                        summary=parsed.prompt[:32],
                    )
                    if f_res.user_notice:
                        try:
                            await send_text(event, f_res.user_notice)
                        except Exception as notify_exc:
                            logger.warning("[精画工坊] 续改提醒发送失败：%s", type(notify_exc).__name__)
                except TransportUnavailableError as exc:
                    logger.warning("[精画工坊] 续改成品提交前通道不可用，不推进指针：%s", exc)
                    await send_text(event, "续改成品已生成，但当前文件发送通道暂不可用，请稍后再试。")
                except DeliveryUnconfirmedError as exc:
                    logger.warning("[精画工坊] 续改成品投递未确认，禁止退费并推进指针：%s", exc)
                    if f_res is not None:
                        try:
                            await self._record_completed_work(
                                selected_edit_enabled=selected_edit_enabled,
                                scope_key=scope_key,
                                result=f_res,
                                action_kind=action,
                                new_chain=False,
                                summary=parsed.prompt[:32],
                            )
                        except Exception:
                            pass
                except (PolicyDenied, FileNotFoundError, ValueError) as exc:
                    if text_quota_day:
                        await asyncio.to_thread(
                            self.policy_store.refund_followup_text_quota,
                            platform=platform, user_id=user_id, day=text_quota_day,
                        )
                    await send_text(event, str(exc))
                except Exception as exc:
                    if text_quota_day:
                        await asyncio.to_thread(
                            self.policy_store.refund_followup_text_quota,
                            platform=platform, user_id=user_id, day=text_quota_day,
                        )
                    logger.warning("[精画工坊] 续改异常：%s", type(exc).__name__, exc_info=True)
                    await send_text(event, "续改处理失败，本次未扣除生图次数，请稍后再试。")
                finally:
                    if lock_tok:
                        self.policy_store.release_followup_lock(scope_key, lock_tok)
                return

            if action == "edit_selected":
                # 先只读校验目标轨道与原图存在，避免对海报/PPT/GIF 或过期原图浪费并发锁、冷却或接话
                try:
                    engine = self._get_engine()
                    base_old_dir, base_manifest = engine.inspect_selected_edit_target(followup_last_job["job_dir_name"])
                except (FileNotFoundError, ValueError) as exc:
                    await send_text(event, str(exc))
                    return
                base_src_info = resolve_manifest_source_asset(base_old_dir, base_manifest)
                is_selected_edit_followup = True
                selected_edit_instruction = parsed.prompt
                selected_edit_base_job_dir = str(followup_last_job["job_dir_name"])
                selected_edit_base_path = base_src_info["path"] if base_src_info else None
                selected_edit_base_sha256 = str((base_src_info or {}).get("sha256") or "")
                if followup_last_job.get("is_legacy"):
                    selected_edit_base_version_no = None
                    selected_edit_base_chain_id = None
                    selected_edit_seed_legacy = {
                        "job_id": str(followup_last_job.get("job_id") or ""),
                        "job_dir_name": str(followup_last_job.get("job_dir_name") or ""),
                        "render_track": str(followup_last_job.get("render_track") or "image_only"),
                        "summary": str(base_manifest.get("original_prompt") or "")[:32],
                        "original_sha256": selected_edit_base_sha256,
                        "created_at": float(followup_last_job.get("created_at") or time.time()),
                    }
                else:
                    raw_vno = int(followup_last_job.get("version_no") or 0)
                    selected_edit_base_version_no = raw_vno if raw_vno > 0 else None
                    selected_edit_base_chain_id = str(followup_last_job.get("chain_id") or "") or None
                    selected_edit_seed_legacy = None
                selected_edit_resolution = parsed.resolution
                selected_edit_channel = parsed.image_channel
            else:
                # regen（再来一张 / 续改 重画）：从 manifest 重建 ParsedIntent 走同一主路径
                loaded_mf = load_resume_manifest(self._resolve_jobs_root(), followup_last_job["job_dir_name"])
                if loaded_mf is None:
                    await send_text(event, "上一作品已过期清理，无法直接再来一张，请重新发送完整生图指令。")
                    return
                old_jdir, manifest = loaded_mf
                old_refs, missing_refs = resolve_manifest_ref_files(old_jdir, manifest)
                if missing_refs:
                    await send_text(event, "上一作品的原参考图已过期缺失，为避免退化为纯文生图已取消重画，请重新发图改图。")
                    return
                followup_staged_refs = old_refs
                is_regen_followup = True
                parsed = rebuild_parsed_intent_from_manifest(manifest, tweak=parsed.prompt)

        if parsed.kind == "help":
            custom_help = str(self.cfg.get("help_text") or "").strip()
            await send_text(event, custom_help or HELP_TEXT)
            return

        if parsed.kind == "ppt_help":
            await send_text(event, PPT_HELP_TEXT)
            return

        is_codex_gif = parsed.output_gif and not parsed.editable_poster and _will_use_codex_gif_backend(self.cfg)
        if parsed.output_gif and not parsed.editable_poster and not effective_admin:
            if is_codex_gif:
                await send_text(event, "当前 GIF 后端为本地 Codex 沙箱，出于安全考虑强制仅限管理员使用；去掉 gif 可正常生成静态图。")
                return
            if bool(self.cfg.get("gif_admin_only", True)):
                await send_text(event, "GIF 动图模式当前仅对管理员开放。")
                return

        staging_dir = Path(tempfile.mkdtemp(prefix="image_studio_stage_"))
        lease_id: str | None = None
        last_result: Any = None
        record_action_kind = "generate"
        record_new_chain = True
        record_parent_no: int | None = None
        record_expected_chain_id: str | None = None
        record_seed_legacy_base: dict[str, Any] | None = None
        record_summary = ""
        try:
            chain = event.get_messages()
            is_wechat = platform in {"wechat_native", "weixin_oc"}
            if parsed.kind == "edit" and has_empty_reply_without_images(chain):
                notice = (
                    "没拿到你引用的原图：请先发出图片，再长按/右键「引用」那张图片并输入「改图 ...」（群聊记得 @机器人）。"
                    if is_wechat
                    else "没拿到你引用的原图：请把原图和「改图 ...」放在同一条消息里一起发（图片放文字前后均可），再试一次。"
                )
                await send_text(event, notice)
                return

            if parsed.kind in {"generate", "edit"}:
                try:
                    await asyncio.to_thread(
                        self.policy_store.preflight_check,
                        policy_cfg,
                        platform=platform,
                        user_id=user_id,
                        group_id=group_id,
                        is_admin=effective_admin,
                    )
                except PolicyDenied as exc:
                    await send_text(event, str(exc))
                    return

            if is_selected_edit_followup:
                try:
                    await asyncio.to_thread(
                        self.policy_store.preflight_check,
                        policy_cfg,
                        platform=platform,
                        user_id=user_id,
                        group_id=group_id,
                        is_admin=effective_admin,
                    )
                except PolicyDenied as exc:
                    await send_text(event, str(exc))
                    return
                ref_items = await extract_reference_images_detailed(chain, work_dir=staging_dir)
                direct_refs = [it["path"] for it in ref_items if not it["from_reply"]]
                reply_items = [it for it in ref_items if it["from_reply"]]
                accepted_reply_refs: list[Path] = []
                if reply_items:
                    chain_info = await asyncio.to_thread(self.policy_store.list_work_versions, scope_key)
                    sha_to_ver_no: dict[str, int] = {}
                    for ver in ((chain_info or {}).get("versions") or []):
                        v_sha = str(ver.get("original_sha256") or "").strip()
                        if v_sha and v_sha not in sha_to_ver_no:
                            sha_to_ver_no[v_sha] = int(ver.get("version_no") or 0)
                    active_no = int((followup_last_job or {}).get("version_no") or 1)
                    markup_enabled = bool(self.cfg.get("enable_markup_edit", False))
                    for it in reply_items:
                        if (
                            markup_enabled
                            and len(ref_items) == 1
                            and selected_edit_base_path is not None
                            and await asyncio.to_thread(_is_matching_rgba_markup, it["path"], selected_edit_base_path)
                        ):
                            accepted_reply_refs.append(it["path"])
                            continue
                        r_sha = str(it.get("raw_sha256") or "")
                        if selected_edit_base_sha256 and r_sha == selected_edit_base_sha256:
                            # 引用图即当前选中版原图，自动去重不重复送画
                            continue
                        matched_no = sha_to_ver_no.get(r_sha, 0)
                        if matched_no > 0 and matched_no != active_no:
                            await send_text(
                                event,
                                f"检测到你引用的是第 {matched_no} 版，但当前选中的是第 {active_no} 版。"
                                f"为避免改错底图，本次未扣费；请先发送「选第{matched_no}版」（或「查看版本」）后再发「改这张 ...」。",
                            )
                            return
                        await send_text(
                            event,
                            f"「改这张」默认修改当前已选中的第 {active_no} 版，不支持通过引用其他图片来切换底图（本次未扣费）。"
                            "如需修改历史版本，请先发「查看版本」再发「选第N版」；如需基于任意图片改图，请使用「改图 ...」；"
                            "如需附带参考图，请把参考图与「改这张 ...」放在同一条消息里发送。",
                        )
                        return
                refs = [*direct_refs, *accepted_reply_refs]
            elif followup_staged_refs:
                refs = []
                for idx_r, src_r in enumerate(followup_staged_refs):
                    dst_r = staging_dir / f"followup_ref_{idx_r + 1}{src_r.suffix or '.png'}"
                    shutil.copy2(src_r, dst_r)
                    refs.append(dst_r)
            else:
                refs = await extract_reference_images(chain, work_dir=staging_dir) if parsed.kind in {"generate", "edit"} else []
            if parsed.kind == "edit" and not refs:
                notice = (
                    "改图需要参考原图：微信请先发出图片（或找到聊天里已有的图），再长按/右键「引用」那张图片并回复「改图 ...」（群聊记得 @机器人）。"
                    if is_wechat
                    else "改图需要参考原图：请把原图和「改图 ...」放在同一条消息里一起发（图片插在文字前、中、后均可），或直接「回复/引用」聊天里的原图后再发指令。"
                )
                await send_text(event, notice)
                return

            dynamic_ttl = (
                1500
                if parsed.kind == "ppt" and parsed.ppt_mode == "visual_slide_pptx"
                else (
                    1080
                    if is_codex_gif
                    else (900 if (parsed.kind == "ppt" or (parsed.output_gif and not parsed.editable_poster)) else 600)
                )
            )
            run_timeout = max(dynamic_ttl - 30, 60)
            try:
                lease_id = await asyncio.to_thread(
                    self.policy_store.reserve,
                    policy_cfg,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    is_admin=effective_admin,
                    lease_ttl_sec=run_timeout + 180,
                )
            except PolicyDenied as exc:
                await send_text(event, str(exc))
                return

            engine = self._get_engine()
            if parsed.kind == "ppt" and parsed.ppt_mode == "visual_slide_pptx":
                await send_text(event, "收到，开始逐页绘制整图版 PPTX（上限 6 页），约需 4 到 8 分钟，请稍候。")
            elif parsed.kind == "ppt":
                await send_text(event, "收到，开始规划并制作可编辑 PPTX，生成底图与排版约需 2 到 3 分钟，请稍候。")
            elif parsed.output_gif and not parsed.editable_poster:
                await send_ack(event, self._str_list("gif_ack_lines") or GIF_ACK_LINES)
            else:
                await send_ack(event, self._str_list("ack_lines"))
            budget_ctx = ImageBudgetContext(
                store=self.policy_store,
                lease_id=lease_id,
                global_daily_limit=policy_cfg.global_daily_limit,
                expires_at=time.time() + run_timeout + 180,
            )
            protected_dirs = tuple(await asyncio.to_thread(self.policy_store.get_protected_job_dir_names))

            if is_selected_edit_followup:
                result = await asyncio.wait_for(
                    engine.run_followup_edit_selected(
                        job_dir_name=selected_edit_base_job_dir,
                        instruction=selected_edit_instruction,
                        extra_reference_images=refs or None,
                        resolution=selected_edit_resolution,
                        image_channel=selected_edit_channel,
                        enable_critic=bool(self.cfg.get("enable_critic", True)),
                        enable_color_rules=bool(self.cfg.get("enable_color_rules", True)),
                        deadline_ts=time.monotonic() + run_timeout,
                        budget_context=budget_ctx,
                        enable_markup_edit=bool(self.cfg.get("enable_markup_edit", False)),
                        protected_job_dirs=protected_dirs,
                    ),
                    timeout=run_timeout,
                )
            else:
                creative_single_shot_eligible = bool(
                    self.cfg.get("enable_creative_single_shot", False)
                    and is_fresh_generate_intent
                    and parsed.kind == "generate"
                    and not parsed.editable_poster
                    and not parsed.output_gif
                    and not refs
                )
                req = HarnessRequest(
                    prompt=parsed.prompt,
                    mode="ppt" if parsed.kind == "ppt" else ("edit" if parsed.kind == "edit" else "generate"),
                    category_hint=parsed.category_hint,
                    editable_poster=parsed.editable_poster,
                    output_gif=parsed.output_gif and not parsed.editable_poster,
                    ppt_mode=parsed.ppt_mode,
                    ppt_pages=parsed.ppt_pages,
                    aspect_ratio=parsed.aspect_ratio,
                    resolution=parsed.resolution or str(self.cfg.get("default_resolution") or "1K"),
                    reference_images=refs,
                    enable_critic=bool(self.cfg.get("enable_critic", True)),
                    enable_color_rules=bool(self.cfg.get("enable_color_rules", True)),
                    enable_v0_v1_compare=bool(self.cfg.get("enable_v0_v1_compare", False)),
                    max_refinements=int(self.cfg.get("max_refinements", 1)),
                    style_hint=parsed.style_hint,
                    style_command=parsed.style_command,
                    image_channel=parsed.image_channel,
                    deadline_ts=time.monotonic() + run_timeout,
                    edit_v0_enabled_providers=self._str_list("edit_v0_enabled_providers"),
                    visual_ppt_max_deck_retries=_clamp_visual_ppt_deck_retries(
                        self.cfg.get("visual_ppt_max_deck_retries", 2)
                    ),
                    budget_context=budget_ctx,
                    creative_single_shot=creative_single_shot_eligible,
                    protected_job_dirs=protected_dirs,
                )
                result = await asyncio.wait_for(engine.run(req), timeout=run_timeout)
            last_result = result

            if is_selected_edit_followup:
                record_action_kind = "edit_selected"
                record_new_chain = False
                record_parent_no = selected_edit_base_version_no
                record_expected_chain_id = selected_edit_base_chain_id
                record_seed_legacy_base = selected_edit_seed_legacy
                record_summary = selected_edit_instruction[:32]
            elif is_regen_followup:
                record_action_kind = "regen"
                record_new_chain = False
                record_parent_no = 0
                record_summary = parsed.prompt[:32]
            elif parsed.kind == "ppt":
                record_action_kind = "ppt"
                record_new_chain = True
                record_parent_no = None
                record_summary = parsed.prompt[:32]
            elif parsed.output_gif and not parsed.editable_poster:
                record_action_kind = "gif"
                record_new_chain = True
                record_parent_no = None
                record_summary = parsed.prompt[:32]
            elif parsed.kind == "edit":
                record_action_kind = "edit"
                record_new_chain = True
                record_parent_no = None
                record_summary = parsed.prompt[:32]
            else:
                record_action_kind = "generate"
                record_new_chain = True
                record_parent_no = None
                record_summary = parsed.prompt[:32]

            if result.status == "PLAN_INCOMPLETE":
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
                await send_text(
                    event,
                    result.user_notice or "规划页数不足，已停止生成且未发起生图请求，任务次数已退回。",
                )
                return

            if result.status == "SAFETY_BLOCKED" or (result.final_image_path is None and result.final_pptx_path is None):
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=False,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
                await send_text(
                    event,
                    result.user_notice or "本次成图未通过内容安全复核，已拦截未发送。",
                )
                return

            if result.final_pptx_path is not None:
                await send_final_file(
                    event,
                    result.final_pptx_path,
                    platform=platform,
                    file_name=result.final_pptx_name or result.final_pptx_path.name,
                )
            else:
                assert result.final_image_path is not None
                await send_final_image(event, result.final_image_path, platform=platform)

            await asyncio.to_thread(
                self.policy_store.release,
                lease_id,
                refund=False,
                platform=platform,
                user_id=user_id,
                group_id=group_id,
                api_failed=False,
                cfg=policy_cfg,
            )
            lease_id = None
            await self._record_completed_work(
                selected_edit_enabled=selected_edit_enabled,
                scope_key=scope_key,
                result=result,
                action_kind=record_action_kind,
                new_chain=record_new_chain,
                parent_version_no=record_parent_no,
                expected_chain_id=record_expected_chain_id,
                seed_legacy_base=record_seed_legacy_base,
                summary=record_summary,
            )
            if result.user_notice:
                try:
                    await send_text(event, result.user_notice)
                except Exception as notify_exc:
                    logger.warning("[精画工坊] 部分完成/降级提醒发送失败（成品已交付不重发）：%s", type(notify_exc).__name__)
            logger.info(
                "[精画工坊] 完成 job=%s platform=%s status=%s selected=%s model=%s profile=%s color=%s(%s) elapsed=%.2fs",
                result.job_id,
                platform,
                result.status,
                result.selected_version,
                result.image_model_used or "-",
                result.style_profile_id or "-",
                result.color_rule_mode,
                result.color_palette_id or "-",
                result.total_elapsed_sec,
            )
        except TransportUnavailableError as exc:
            logger.warning("[精画工坊] 成品提交前文件通道不可用，不推进指针：%s", exc)
            if lease_id:
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=False,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            await send_text(
                event,
                "PPTX 成品已生成，但当前文件发送通道暂不可用，请稍后再试。",
            )
        except DeliveryUnconfirmedError as exc:
            logger.warning("[精画工坊] 成品投递未确认，禁止自动重发或退费：%s", exc)
            if lease_id:
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=False,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            if last_result is not None and getattr(last_result, "job_dir", None) is not None:
                await self._record_completed_work(
                    selected_edit_enabled=selected_edit_enabled,
                    scope_key=scope_key,
                    result=last_result,
                    action_kind=record_action_kind,
                    new_chain=record_new_chain,
                    parent_version_no=record_parent_no,
                    expected_chain_id=record_expected_chain_id,
                    seed_legacy_base=record_seed_legacy_base,
                    summary=record_summary,
                )
        except PolicyDenied as exc:
            consumed = 0
            if lease_id:
                try:
                    consumed = await asyncio.to_thread(self.policy_store.get_lease_image_attempts, lease_id)
                except Exception:
                    consumed = 0
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            msg = str(exc)
            if consumed > 0:
                msg = f"{msg}（个人/群任务次数已退回，但已有 {consumed} 次生图请求已提交，可能产生服务商费用，该部分全局日配额不退回。）"
            await send_text(event, msg)
        except asyncio.TimeoutError:
            logger.warning("[精画工坊] 任务执行超过总时限，已中断并释放并发锁")
            consumed = 0
            if lease_id:
                try:
                    consumed = await asyncio.to_thread(self.policy_store.get_lease_image_attempts, lease_id)
                except Exception:
                    consumed = 0
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            if consumed > 0:
                await send_text(
                    event,
                    f"本次生成耗时超过上限已自动取消：个人任务次数已退回，但已有 {consumed} 次生图请求已提交至生成服务（可能产生服务商费用，全局生图日配额保留该部分）。",
                )
            else:
                await send_text(event, "本次生成耗时超过上限已自动取消，本次不扣除次数，请稍后再试。")
        except ReferenceLoadError as exc:
            await send_text(event, str(exc))
        except ProviderConfigError as exc:
            logger.warning("[精画工坊] 配置异常：%s", getattr(exc, "log_detail", None) or exc)
            consumed = 0
            if lease_id:
                try:
                    consumed = await asyncio.to_thread(self.policy_store.get_lease_image_attempts, lease_id)
                except Exception:
                    consumed = 0
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            suffix = (
                f"（个人任务次数已退回，但已有 {consumed} 次生图请求已提交，可能产生服务商费用。）"
                if consumed > 0
                else ""
            )
            if effective_admin and not group_id:
                await send_text(event, str(exc) + suffix)
            else:
                await send_text(
                    event,
                    (
                        f"生图服务当前配置异常：个人任务次数已退回，但已有 {consumed} 次生图请求已提交（可能产生费用），请联系管理员检查插件设置与后台日志。"
                        if consumed > 0
                        else "生图服务当前配置异常，本次不扣除次数，请联系管理员检查插件设置与后台日志。"
                    ),
                )
        except ProviderAPIError as exc:
            if getattr(exc, "safety_blocked", False):
                logger.info("[精画工坊] 上游内容安全拦截：%s", exc)
                if lease_id:
                    await asyncio.to_thread(
                        self.policy_store.release,
                        lease_id,
                        refund=False,
                        platform=platform,
                        user_id=user_id,
                        group_id=group_id,
                        api_failed=False,
                        cfg=policy_cfg,
                    )
                    lease_id = None
                await send_text(event, "本次请求或成图未通过上游内容安全审核，已拦截未发送。")
            else:
                logger.warning("[精画工坊] 上游接口失败：%s", exc)
                counts_circuit = bool(getattr(exc, "counts_for_circuit", True))
                consumed = 0
                if lease_id:
                    try:
                        consumed = await asyncio.to_thread(self.policy_store.get_lease_image_attempts, lease_id)
                    except Exception:
                        consumed = 0
                    await asyncio.to_thread(
                        self.policy_store.release,
                        lease_id,
                        refund=True,
                        platform=platform,
                        user_id=user_id,
                        group_id=group_id,
                        api_failed=counts_circuit,
                        cfg=policy_cfg,
                    )
                    lease_id = None
                if consumed > 0:
                    await send_text(
                        event,
                        f"上游生图接口暂时不可用：个人任务次数已退回，但已有 {consumed} 次生图请求已提交至生成服务（可能产生服务商费用，全局生图日配额保留该部分）。",
                    )
                else:
                    await send_text(event, "上游生图接口暂时不可用，本次不扣除次数，请稍后再试。")
        except Exception as exc:
            logger.warning("[精画工坊] 内部异常：%s", type(exc).__name__, exc_info=True)
            consumed = 0
            if lease_id:
                try:
                    consumed = await asyncio.to_thread(self.policy_store.get_lease_image_attempts, lease_id)
                except Exception:
                    consumed = 0
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            if consumed > 0:
                await send_text(
                    event,
                    f"生图流程发生内部异常：个人任务次数已退回，但已有 {consumed} 次生图请求已提交至生成服务（可能产生服务商费用，全局生图日配额保留该部分）。",
                )
            else:
                await send_text(event, "生图流程发生内部异常，本次不扣除次数，请稍后再试。")
        finally:
            if lease_id:
                await asyncio.to_thread(
                    self.policy_store.release,
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    cfg=policy_cfg,
                )
            shutil.rmtree(staging_dir, ignore_errors=True)
