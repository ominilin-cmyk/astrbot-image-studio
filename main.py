"""AstrBot Image Studio（精画工坊 v3.0.1）插件主入口。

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
    send_ack,
    send_final_file,
    send_final_image,
    send_text,
)
from .followup import (
    load_resume_manifest,
    parse_deterministic_text_edits,
    parse_deterministic_text_edits_detailed,
    rebuild_parsed_intent_from_manifest,
    resolve_manifest_ref_files,
)
from .harness import HarnessRequest, ImageHarnessEngine, _clamp_visual_ppt_deck_retries
from .intent import ParsedIntent, parse_followup_intent, parse_intent, parse_ppt_command_rest
from .metrics import MetricsLogger
from .policy import ImageBudgetContext, PolicyConfig, PolicyDenied, SharedPolicyStore
from .providers import (
    ProviderAPIError,
    ProviderConfigError,
    UnifiedModelClient,
    build_unified_config_from_plugin_cfg,
)
from .references import ReferenceLoadError, extract_reference_images, has_empty_reply_without_images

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
    "面向不想部署本地模型用户的轻量 AstrBot 云端视觉插件（10 仓视觉知识库、按需空间光学核对与手性硬算、局部放大复检、可编辑海报/PPTX、OpenRouter 2.5/2.6 双通道与双引擎 GIF、多厂商 API 自由混搭）",
    "3.0.1",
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

        user_id = str(event.get_sender_id() or "")
        group_id = str(event.get_group_id() or "")
        is_admin = bool(getattr(event, "is_admin", lambda: False)())
        policy_cfg = self._policy_config()
        effective_admin = is_admin or bool(user_id and user_id in policy_cfg.admin_user_ids)
        scope_key = f"{platform}:{group_id or 'dm'}:{user_id}"

        # P1-A：对续改类口令在 stop_event() 之前先做无副作用权限与上一单预检；无权限/无记录/已过期直接放行给日常聊天
        followup_last_job: dict[str, Any] | None = None
        if parsed.kind == "followup":
            try:
                self.policy_store.check_permission(
                    policy_cfg,
                    is_admin=effective_admin,
                    user_id=user_id,
                    group_id=group_id,
                )
            except PolicyDenied:
                return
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

        # A1 续改分支处理
        followup_staged_refs: list[Path] = []
        if parsed.kind == "followup":
            assert followup_last_job is not None
            action = parsed.followup_action or ""
            if action in ("edit_text", "recolor"):
                lock_tok: str | None = None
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
                    await asyncio.to_thread(
                        self.policy_store.record_last_job,
                        scope_key=scope_key, job_id=f_res.job_id, job_dir_name=f_res.job_dir.name,
                        render_track=f_res.render_track,
                        ttl_sec=self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800),
                    )
                    if f_res.user_notice:
                        try:
                            await send_text(event, f_res.user_notice)
                        except Exception as notify_exc:
                            logger.warning("[精画工坊] 续改提醒发送失败：%s", type(notify_exc).__name__)
                except DeliveryUnconfirmedError as exc:
                    logger.warning("[精画工坊] 续改成品投递未确认，禁止退费并推进指针：%s", exc)
                    if f_res is not None:
                        try:
                            await asyncio.to_thread(
                                self.policy_store.record_last_job,
                                scope_key=scope_key, job_id=f_res.job_id, job_dir_name=f_res.job_dir.name,
                                render_track=f_res.render_track,
                                ttl_sec=self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800),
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

            if followup_staged_refs:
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
            try:
                lease_id = await asyncio.to_thread(
                    self.policy_store.reserve,
                    policy_cfg,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    is_admin=effective_admin,
                    lease_ttl_sec=dynamic_ttl,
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

            run_timeout = max(dynamic_ttl - 30, 60)
            budget_ctx = ImageBudgetContext(
                store=self.policy_store,
                lease_id=lease_id,
                global_daily_limit=policy_cfg.global_daily_limit,
                expires_at=time.time() + dynamic_ttl,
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
                image_channel=parsed.image_channel,
                deadline_ts=time.monotonic() + run_timeout,
                edit_v0_enabled_providers=self._str_list("edit_v0_enabled_providers"),
                visual_ppt_max_deck_retries=_clamp_visual_ppt_deck_retries(
                    self.cfg.get("visual_ppt_max_deck_retries", 2)
                ),
                budget_context=budget_ctx,
            )
            result = await asyncio.wait_for(engine.run(req), timeout=run_timeout)
            last_result = result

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
            await asyncio.to_thread(
                self.policy_store.record_last_job,
                scope_key=scope_key,
                job_id=result.job_id,
                job_dir_name=result.job_dir.name,
                render_track=result.render_track,
                ttl_sec=int(self.cfg.get("followup_ttl_sec", 1800)),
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
                await asyncio.to_thread(
                    self.policy_store.record_last_job,
                    scope_key=scope_key,
                    job_id=last_result.job_id,
                    job_dir_name=last_result.job_dir.name,
                    render_track=last_result.render_track,
                    ttl_sec=self._safe_int(self.cfg.get("followup_ttl_sec", 1800), 1800),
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
