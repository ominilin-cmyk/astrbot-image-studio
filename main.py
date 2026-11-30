"""AstrBot Image Studio（精画工坊）插件主入口。

特点：
- 完全独立，零侵入现有聊天、人格或其他生图插件；
- 仅拦截 `精画` / `精改` / `精画帮助` 指令，普通聊天不受影响；
- 同进程运行纯 Python 固定状态机（零本地显卡与零 Docker；仅显式选择 `codex_subscription` 时才在只读沙箱调用本机官方 Codex CLI）；
- 大脑端（规划/质检）与画师端（生图/改图）协议解耦，支持 Gemini、OpenAI（GPT / GPT Image 2.5）、
  DeepSeek（deepseek-flash 多模态）、阿里百炼（Qwen-VL / Qwen-Image）以及 ChatGPT 订阅额度（Codex CLI 生图 + SIWC Responses 桥接）自由混搭；
- 内置 SQLite 并发租约、单用户冷却、三层日预算、连续故障熔断、群/私聊双白名单与自定义网关密钥严格隔离防线；
- 空白状态下即可直接加载并响应 `精画帮助`，填好任意厂商 API Key 或登录 Codex CLI 即可开箱使用。
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, AtAll, Image as AstrImage, Plain, Reply
from astrbot.api.star import Context, Star, StarTools, register

from .delivery import HELP_TEXT, send_ack, send_final_image, send_text
from .harness import HarnessRequest, ImageHarnessEngine
from .intent import ParsedIntent, parse_intent
from .policy import PolicyConfig, PolicyDenied, SharedPolicyStore
from .providers import (
    ProviderAPIError,
    ProviderConfigError,
    UnifiedModelClient,
    build_unified_config_from_plugin_cfg,
)
from .references import ReferenceLoadError, extract_reference_images, has_empty_reply_without_images

PLUGIN_NAME = "astrbot_plugin_image_studio"
PLUGIN_REPO = "https://github.com/ominilin-cmyk/astrbot-image-studio"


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


class ImageHarnessFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: Any) -> bool:
        platform = str(event.get_platform_name() or "")
        if not platform:
            return False
        if event.get_sender_id() == event.get_self_id():
            return False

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
            if isinstance(raw, dict):
                mentions = raw.get("mentions") or {}
                if is_group and not mentions.get("self") and not event.is_at_or_wake_command:
                    return False
                if not mentions.get("self") and (mentions.get("userIds") or mentions.get("all")):
                    return False

        parsed = parse_intent(event.get_message_str())
        if parsed is None:
            return False

        event.set_extra("image_harness_intent", parsed)
        return True


@register(
    PLUGIN_NAME,
    "ominilin-cmyk",
    "多厂商纯 Python 精画生图工作流插件（Gemini / GPT / DeepSeek / Qwen / ChatGPT 订阅生图与桥接 + 海报盲校/HTML排版 + 二次元特征锁定 + 双白名单）",
    "1.2.0",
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

    def _policy_config(self) -> PolicyConfig:
        return PolicyConfig(
            owner_only=bool(self.cfg.get("owner_only", True)),
            admin_user_ids=tuple(str(x).strip() for x in (self.cfg.get("admin_user_ids") or []) if str(x).strip()),
            allowed_groups=tuple(str(x).strip() for x in (self.cfg.get("allowed_groups") or []) if str(x).strip()),
            allowed_users=tuple(str(x).strip() for x in (self.cfg.get("allowed_users") or []) if str(x).strip()),
            max_concurrency=int(self.cfg.get("max_concurrency", 2)),
            user_cooldown_sec=int(self.cfg.get("user_cooldown_sec", 45)),
            per_user_daily_limit=int(self.cfg.get("per_user_daily_limit", 5)),
            per_group_daily_limit=int(self.cfg.get("per_group_daily_limit", 20)),
            global_daily_limit=int(self.cfg.get("global_daily_limit", 50)),
        )

    def _resolve_jobs_root(self) -> Path:
        raw = str(self.cfg.get("jobs_root") or "").strip()
        return Path(raw).expanduser() if raw else (self._data_dir / "jobs")

    def _engine_config_signature(self) -> tuple[Any, ...]:
        keys = (
            "vlm_provider", "vlm_api_base", "vlm_api_key", "vlm_env_file_path",
            "vlm_model", "vlm_thinking_level", "vlm_proxy",
            "image_provider", "image_api_base", "image_api_key", "image_env_file_path",
            "image_model", "image_quality", "image_proxy", "codex_path", "codex_home",
            "api_key", "api_base", "env_file_path", "proxy",
        )
        return (*(str(self.cfg.get(k) or "").strip() for k in keys), str(self._resolve_jobs_root()))

    def _get_engine(self) -> ImageHarnessEngine:
        sig = self._engine_config_signature()
        if self._engine is None or (self._engine_sig is not None and self._engine_sig != sig):
            unified_cfg = build_unified_config_from_plugin_cfg(self.cfg)
            client = UnifiedModelClient(unified_cfg)
            self._engine = ImageHarnessEngine(
                client=client,
                jobs_root=self._resolve_jobs_root(),
            )
            self._engine_sig = sig
        return self._engine

    @filter.custom_filter(ImageHarnessFilter, priority=245050)
    async def handle_image_harness(self, event: AstrMessageEvent):
        if not self.cfg.get("enabled", True):
            return
        allowed_platforms = self._allowed_platforms()
        platform = str(event.get_platform_name() or "")
        if allowed_platforms and platform not in allowed_platforms:
            return

        parsed: ParsedIntent | None = event.get_extra("image_harness_intent")
        if parsed is None:
            return

        event.stop_event()
        if parsed.kind == "help":
            await send_text(event, HELP_TEXT)
            return

        user_id = str(event.get_sender_id() or "")
        group_id = str(event.get_group_id() or "")
        is_admin = bool(getattr(event, "is_admin", lambda: False)())
        policy_cfg = self._policy_config()

        staging_dir = Path(tempfile.mkdtemp(prefix="harness_stage_"))
        lease_id: str | None = None
        try:
            chain = event.get_messages()
            if parsed.kind == "edit" and has_empty_reply_without_images(chain):
                await send_text(event, "未获取到你引用的原图，请将原图和「精改 ...」一起发送后再试。")
                return
            refs = await extract_reference_images(chain, work_dir=staging_dir)
            if parsed.kind == "edit" and not refs:
                await send_text(event, "精改模式需要提供参考原图，请附带图片或引用原图后发送。")
                return

            try:
                lease_id = self.policy_store.reserve(
                    policy_cfg,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    is_admin=is_admin,
                )
            except PolicyDenied as exc:
                await send_text(event, str(exc))
                return

            engine = self._get_engine()
            await send_ack(event)

            req = HarnessRequest(
                prompt=parsed.prompt,
                mode="edit" if parsed.kind == "edit" else "generate",
                category_hint=parsed.category_hint,
                force_layout=parsed.force_layout,
                aspect_ratio=parsed.aspect_ratio,
                resolution=parsed.resolution or str(self.cfg.get("default_resolution") or "1K"),
                reference_images=refs,
                enable_critic=bool(self.cfg.get("enable_critic", True)),
                max_refinements=int(self.cfg.get("max_refinements", 1)),
            )
            result = await engine.run(req)

            if result.status == "SAFETY_BLOCKED" or result.final_image_path is None:
                self.policy_store.release(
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

            await send_final_image(event, result.final_image_path, platform=platform)
            self.policy_store.release(
                lease_id,
                refund=False,
                platform=platform,
                user_id=user_id,
                group_id=group_id,
                api_failed=False,
                cfg=policy_cfg,
            )
            lease_id = None
            logger.info(
                "[精画工坊] 完成 job=%s platform=%s status=%s selected=%s elapsed=%.2fs",
                result.job_id,
                platform,
                result.status,
                result.selected_version,
                result.total_elapsed_sec,
            )
        except ReferenceLoadError as exc:
            await send_text(event, str(exc))
        except ProviderConfigError as exc:
            if lease_id:
                self.policy_store.release(
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            await send_text(event, str(exc))
        except ProviderAPIError as exc:
            logger.warning("[精画工坊] 上游接口失败：%s", exc)
            if lease_id:
                self.policy_store.release(
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=True,
                    cfg=policy_cfg,
                )
                lease_id = None
            await send_text(event, "生图接口暂时不可用，本次不扣除次数，请稍后再试。")
        except Exception as exc:
            logger.warning("[精画工坊] 内部异常：%s", type(exc).__name__, exc_info=True)
            if lease_id:
                self.policy_store.release(
                    lease_id,
                    refund=True,
                    platform=platform,
                    user_id=user_id,
                    group_id=group_id,
                    api_failed=False,
                    cfg=policy_cfg,
                )
                lease_id = None
            await send_text(event, "精画流程遇到异常，本次不扣除次数，请调整描述或稍后再试。")
        finally:
            if lease_id:
                self.policy_store.release(lease_id, refund=True, platform=platform, user_id=user_id, group_id=group_id)
            shutil.rmtree(staging_dir, ignore_errors=True)
