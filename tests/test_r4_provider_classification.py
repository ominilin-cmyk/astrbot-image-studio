"""R4 二轮专项测试：通过模拟原始 HTTP 状态码与 JSON 响应，验证官方安全拒绝、凭据失效、权限、额度、参数兼容与临时故障分类及端到端流程。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot.api.message_components import Plain  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import (  # noqa: E402
    GeminiAPIError,
    GeminiClient,
    GeminiConfigError,
    GeminiEnvConfig,
)
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.providers import (  # noqa: E402
    ImageProviderConfig,
    ProviderAPIError,
    ProviderConfigError,
    UnifiedClientConfig,
    UnifiedModelClient,
    VLMProviderConfig,
)


def _png_bytes(color=(180, 200, 220)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


def _png_b64() -> str:
    return base64.b64encode(_png_bytes()).decode("ascii")


class _FakeHTTPResponse:
    def __init__(self, status: int, body: dict | str, headers: dict | None = None):
        self.status = status
        self._text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        self.headers = headers or {"Content-Type": "application/json"}

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, handler, recorded: list[dict]):
        self._handler = handler
        self._recorded = recorded

    def post(self, url, *, headers=None, json=None, data=None, proxy=None, allow_redirects=False):
        req = {
            "url": url,
            "headers": dict(headers or {}),
            "json": json,
            "data": data,
            "allow_redirects": allow_redirects,
        }
        self._recorded.append(req)
        return self._handler(len(self._recorded) - 1, req)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_session_cls(handler, recorded: list[dict]):
    def _factory(*args, **kwargs):
        return _FakeSession(handler, recorded)

    return _factory


class _FakeEvent:
    def __init__(self, platform: str, text: str, sender_id: str = "u1", is_admin: bool = True):
        self._platform = platform
        self._text = text
        self._sender = sender_id
        self._is_admin = is_admin
        self.is_at_or_wake_command = True
        self._messages = [Plain(text)]
        self.message_obj = SimpleNamespace(raw_message={})
        self._extras = {}
        self.stopped = False
        self.sent = []

    def get_platform_name(self): return self._platform
    def get_sender_id(self): return self._sender
    def get_self_id(self): return "bot_1"
    def get_group_id(self): return ""
    def is_private_chat(self): return True
    def is_admin(self): return self._is_admin
    def get_messages(self): return self._messages
    def get_message_str(self): return self._text
    def set_extra(self, k, v): self._extras[k] = v
    def get_extra(self, k, default=None): return self._extras.get(k, default)
    def stop_event(self): self.stopped = True
    def plain_result(self, t): return t
    async def send(self, payload): self.sent.append(payload)


def _sent_texts(ev: _FakeEvent) -> list[str]:
    out = []
    for m in ev.sent:
        for c in (getattr(m, "chain", None) or []):
            if hasattr(c, "text"):
                out.append(str(c.text))
    return out


def _sent_files(ev: _FakeEvent) -> list:
    out = []
    for m in ev.sent:
        for c in (getattr(m, "chain", None) or []):
            if hasattr(c, "file") or hasattr(c, "path"):
                out.append(c)
    return out


def _make_openrouter_client(api_key: str = "dummy-or-key-abc") -> UnifiedModelClient:
    cfg = UnifiedClientConfig(
        vlm=VLMProviderConfig(
            provider="openai_compat",
            api_key=api_key,
            api_base="https://openrouter.ai/api/v1",
            model="openai/gpt-4o-mini",
            thinking_level="low",
        ),
        image=ImageProviderConfig(
            provider="openrouter_images",
            api_key=api_key,
            api_base="https://openrouter.ai/api/v1",
            model="openai/gpt-image-2.6-sunburst",
        ),
    )
    return UnifiedModelClient(cfg, max_retries=1)


def _make_gemini_client(api_key: str = "gm-test-fake-key-xyz") -> GeminiClient:
    cfg = GeminiEnvConfig(
        api_key=api_key,
        api_base="https://generativelanguage.googleapis.com",
        vlm_model="gemini-2.5-flash",
        vlm_thinking_level="low",
        image_model="gemini-nano-banana-2.1",
    )
    return GeminiClient(cfg, max_retries=1)


class TestR4ProviderClassification(unittest.TestCase):
    def test_01_openrouter_403_moderation_vs_permission_and_402_quota_vs_429_rate(self):
        client = _make_openrouter_client()

        async def _run():
            # 1a. OpenRouter 官方 HTTP 403 moderation（不含旧 5 关键词）-> safety
            rec: list[dict] = []
            body_mod = {
                "error": {
                    "code": 403,
                    "message": "Your input was flagged by moderation.",
                    "metadata": {
                        "reasons": ["violence"],
                        "flagged_input": "blocked snippet",
                        "provider_name": "OpenRouter",
                    },
                }
            }
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(403, body_mod), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx:
                    await client.generate_image(prompt="test", aspect_ratio="1:1", resolution="1K")
            self.assertTrue(ctx.exception.safety_blocked)
            self.assertEqual(ctx.exception.error_category, "safety")
            self.assertFalse(ctx.exception.counts_for_circuit)
            self.assertEqual(len(rec), 1)

            # 1b. 非安全 HTTP 403（地区/模型无权）-> permission，不是 safety
            rec.clear()
            body_perm = {"error": {"code": 403, "message": "User location is not supported for this model."}}
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(403, body_perm), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx_p:
                    await client.generate_image(prompt="test", aspect_ratio="1:1", resolution="1K")
            self.assertFalse(ctx_p.exception.safety_blocked)
            self.assertEqual(ctx_p.exception.error_category, "permission")
            self.assertFalse(ctx_p.exception.counts_for_circuit)

            # 1c. HTTP 402 Insufficient credits -> quota，不重试
            rec.clear()
            body_402 = {"error": {"code": 402, "message": "Insufficient credits. Add more using credits page."}}
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(402, body_402), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx_q:
                    await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertEqual(ctx_q.exception.error_category, "quota")
            self.assertFalse(ctx_q.exception.retryable)
            self.assertFalse(ctx_q.exception.safety_blocked)
            self.assertEqual(len(rec), 1)

            # 1d. HTTP 429 insufficient_quota -> quota，不重试
            rec.clear()
            body_429_q = {
                "error": {
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                    "message": "You exceeded your current quota, please check your plan and billing details.",
                }
            }
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(429, body_429_q), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx_q2:
                    await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertEqual(ctx_q2.exception.error_category, "quota")
            self.assertFalse(ctx_q2.exception.retryable)
            self.assertEqual(len(rec), 1)

            # 1e. HTTP 429 rate_limit_error -> transient，正常重试成功
            rec.clear()
            body_429_r = {"error": {"type": "rate_limit_error", "message": "Rate limit exceeded."}}

            def _rate_then_ok(i, r):
                if i == 0:
                    return _FakeHTTPResponse(429, body_429_r)
                return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}]})

            with patch("astrbot_plugin_image_studio.providers.asyncio.sleep", return_value=None):
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_rate_then_ok, rec),
                ):
                    jres = await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertEqual(jres.data, {"ok": True})
            self.assertEqual(len(rec), 2)

        asyncio.run(_run())

    def test_02_openai_400_safety_single_request_vs_param_fallback_and_content_filter_empty(self):
        client = _make_openrouter_client()

        async def _run():
            # 2a. HTTP 400 safety -> 严格仅 1 次请求，禁止二次兼容参数请求
            rec: list[dict] = []
            body_400_s = {
                "error": {
                    "type": "invalid_request_error",
                    "code": "content_policy_violation",
                    "message": "Your request was rejected as a result of our safety system.",
                }
            }
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(400, body_400_s), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx_s:
                    await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertTrue(ctx_s.exception.safety_blocked)
            self.assertEqual(ctx_s.exception.error_category, "safety")
            self.assertEqual(len(rec), 1, "HTTP 400 安全拒绝禁止执行第二次兼容参数请求")

            # 2b. HTTP 400 参数不兼容 -> 正常降级发第 2 次并成功
            rec.clear()
            body_400_p = {
                "error": {
                    "type": "invalid_request_error",
                    "param": "response_format",
                    "message": "Unsupported parameter: 'response_format' is not supported with this model.",
                }
            }

            def _param_then_ok(i, r):
                if i == 0:
                    return _FakeHTTPResponse(400, body_400_p)
                return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": '{"fallback_ok": true}'}}]})

            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(_param_then_ok, rec),
            ):
                jres = await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertEqual(jres.data, {"fallback_ok": True})
            self.assertEqual(len(rec), 2)

            # 2c. finish_reason=content_filter 且正文为空 -> 仅 1 次请求，立即 safety_blocked=True
            rec.clear()
            body_cf = {"choices": [{"finish_reason": "content_filter", "message": {"role": "assistant", "content": ""}}]}
            with patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(200, body_cf), rec),
            ):
                with self.assertRaises(ProviderAPIError) as ctx_cf:
                    await client.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertTrue(ctx_cf.exception.safety_blocked)
            self.assertEqual(ctx_cf.exception.error_category, "safety")
            self.assertEqual(len(rec), 1)

            # 2d. native_finish_reason=SAFETY / message.refusal 空正文
            for label, body_ref in (
                ("native_safety", {"choices": [{"finish_reason": "stop", "native_finish_reason": "SAFETY", "message": {"content": None}}]}),
                ("refusal", {"choices": [{"finish_reason": "stop", "message": {"content": "", "refusal": "I cannot fulfill this request."}}]}),
            ):
                rec.clear()
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(lambda i, r, b=body_ref: _FakeHTTPResponse(200, b), rec),
                ):
                    with self.assertRaises(ProviderAPIError, msg=label) as ctx_r:
                        await client.generate_json(system_prompt="sys", user_prompt="usr")
                self.assertTrue(ctx_r.exception.safety_blocked, label)
                self.assertEqual(len(rec), 1, label)

        asyncio.run(_run())

    def test_03_gemini_finish_reason_safety_empty_and_auth_invalid_key(self):
        gm = _make_gemini_client("gm-secret-token-sample")

        async def _run():
            for reason in ("SAFETY", "PROHIBITED_CONTENT"):
                rec: list[dict] = []
                body = {"candidates": [{"finishReason": reason, "content": {"parts": []}}]}
                with patch(
                    "astrbot_plugin_image_studio.gemini_client.aiohttp.ClientSession",
                    side_effect=_make_session_cls(lambda i, r, b=body: _FakeHTTPResponse(200, b), rec),
                ):
                    with self.assertRaises(GeminiAPIError, msg=reason) as ctx:
                        await gm.generate_json(system_prompt="sys", user_prompt="usr")
                self.assertTrue(ctx.exception.safety_blocked, reason)
                self.assertEqual(ctx.exception.error_category, "safety", reason)
                self.assertFalse(ctx.exception.counts_for_circuit, reason)
                self.assertEqual(len(rec), 1, f"{reason} 禁止重试")

            # Gemini HTTP 400 API_KEY_INVALID -> GeminiConfigError(error_category="auth")
            rec_a: list[dict] = []
            body_key = {
                "error": {
                    "code": 400,
                    "message": "API key not valid. Please pass a valid API key.",
                    "status": "INVALID_ARGUMENT",
                    "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}],
                }
            }
            with patch(
                "astrbot_plugin_image_studio.gemini_client.aiohttp.ClientSession",
                side_effect=_make_session_cls(lambda i, r: _FakeHTTPResponse(400, body_key), rec_a),
            ):
                with self.assertRaises(GeminiConfigError) as ctx_a:
                    await gm.generate_json(system_prompt="sys", user_prompt="usr")
            self.assertEqual(ctx_a.exception.error_category, "auth")
            self.assertTrue(ctx_a.exception.config_error)
            self.assertFalse(ctx_a.exception.counts_for_circuit)
            self.assertNotIn("gm-secret-token-sample", str(ctx_a.exception))

        asyncio.run(_run())

    def test_04_end_to_end_403_moderation_401_auth_and_503_transient_fallback(self):
        """端到端：从底层原始 HTTP 响应穿过并发取消、预算结算、熔断状态直到聊天发送结果。"""
        async def _run():
            # 4a. 封面慢 + 内页 1 命中 OpenRouter HTTP 403 moderation + 内页 2 排队
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                        "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
                    },
                )
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_prev", job_dir_name="job_prev",
                    render_track="editable_pptx", ttl_sec=1800,
                )
                client = _make_openrouter_client("dummy-key-mod-403")
                cover_started = asyncio.Event()
                queued_called = False
                rec: list[dict] = []

                def _handler_403(idx, req):
                    nonlocal queued_called
                    url = req["url"]
                    if "chat/completions" in url:
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "safety_blocked": False,
                                                    "deck_title": "并发403拦截",
                                                    "cover_bg_prompt": "COVER_SLOW",
                                                    "content_images": [
                                                        {"id": "img_1", "caption": "图1", "prompt": "MOD_BLOCK"},
                                                        {"id": "img_2", "caption": "图2", "prompt": "QUEUED_ASSET"},
                                                    ],
                                                    "slides": [
                                                        {"layout": "title_cover", "title": "封面"},
                                                        {"layout": "split_image_text", "title": "页2", "image_id": "img_1"},
                                                        {"layout": "bento_grid", "title": "页3", "items": []},
                                                        {"layout": "split_image_text", "title": "页4", "image_id": "img_2"},
                                                    ],
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                    }
                                ]
                            },
                        )
                    prompt_s = str((req["json"] or {}).get("prompt") or "")
                    if "QUEUED_ASSET" in prompt_s:
                        queued_called = True
                        return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})
                    if "MOD_BLOCK" in prompt_s:
                        return _FakeHTTPResponse(
                            403,
                            {
                                "error": {
                                    "code": 403,
                                    "message": "Your input was flagged by moderation.",
                                    "metadata": {"reasons": ["harassment"], "flagged_input": "bad"},
                                }
                            },
                        )
                    cover_started.set()
                    return _FakeHTTPResponse(503, {"error": {"message": "slow cover placeholder"}})

                class _SlowWrapperResponse(_FakeHTTPResponse):
                    def __init__(self):
                        super().__init__(200, {"data": [{"b64_json": _png_b64()}]})
                    async def text(self):
                        await asyncio.sleep(3.0)
                        return self._text

                def _handler_403_slow(idx, req):
                    prompt_s = str((req["json"] or {}).get("prompt") or "")
                    if "COVER_SLOW" in prompt_s:
                        cover_started.set()
                        return _SlowWrapperResponse()
                    return _handler_403(idx, req)

                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 并发403拦截 4页", sender_id="u1", is_admin=False)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_handler_403_slow, rec),
                ):
                    await plugin.handle_image_harness(ev)

                self.assertFalse(queued_called, "403 moderation 触发后排队内页不得再发请求")
                self.assertEqual(len(_sent_files(ev)), 0)
                self.assertEqual(plugin.policy_store.get_last_job("qq_official:dm:u1")["job_id"], "job_prev")
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["reserved"], 0)
                self.assertIn("内容安全审核", "\n".join(_sent_texts(ev)))

            # 4b. HTTP 401 凭据失效：封面不降级渐变封面，0 文件发出，不泄露密钥，退回个人次数保留已提交生图计次
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                        "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
                    },
                )
                client = _make_openrouter_client("dummy-secret-401-token")
                rec_401: list[dict] = []

                def _handler_401(idx, req):
                    if "chat/completions" in req["url"]:
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "safety_blocked": False,
                                                    "deck_title": "鉴权失败",
                                                    "cover_bg_prompt": "COVER_401",
                                                    "content_images": [],
                                                    "slides": [
                                                        {"layout": "title_cover", "title": "封面"},
                                                        {"layout": "bento_grid", "title": "内容", "items": []},
                                                    ],
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                    }
                                ]
                            },
                        )
                    return _FakeHTTPResponse(401, {"error": {"code": 401, "message": "Invalid API key dummy-secret-401-token"}})

                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev_401 = _FakeEvent("qq_official", "@bot 生成PPT 鉴权失败 2页", sender_id="u1", is_admin=False)
                self.assertTrue(ImageHarnessFilter().filter(ev_401, {}))
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_handler_401, rec_401),
                ):
                    await plugin.handle_image_harness(ev_401)

                self.assertEqual(len(_sent_files(ev_401)), 0)
                joined_401 = "\n".join(_sent_texts(ev_401))
                self.assertIn("配置异常", joined_401)
                self.assertNotIn("dummy-secret-401-token", joined_401)
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["reserved"], 0)
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["used"], 1)

            # 4c. 普通 HTTP 503 故障：封面依然保留原有渐变封面兜底并交付 PPTX
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                        "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
                    },
                )
                client = _make_openrouter_client("dummy-key-503")
                rec_503: list[dict] = []

                def _handler_503(idx, req):
                    if "chat/completions" in req["url"]:
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "safety_blocked": False,
                                                    "deck_title": "503降级测试",
                                                    "cover_bg_prompt": "COVER_503",
                                                    "content_images": [],
                                                    "slides": [
                                                        {"layout": "title_cover", "title": "封面"},
                                                        {"layout": "bento_grid", "title": "内容", "items": []},
                                                    ],
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                    }
                                ]
                            },
                        )
                    return _FakeHTTPResponse(503, {"error": {"message": "Service temporarily unavailable"}})

                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev_503 = _FakeEvent("qq_official", "@bot 生成PPT 503降级测试 2页", sender_id="u1", is_admin=True)
                self.assertTrue(ImageHarnessFilter().filter(ev_503, {}))
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_handler_503, rec_503),
                ):
                    await plugin.handle_image_harness(ev_503)

                self.assertEqual(len(_sent_files(ev_503)), 1)
                self.assertIn("渐变封面兜底", "\n".join(_sent_texts(ev_503)))

        asyncio.run(_run())

    def test_05_openrouter_403_guardrail_prompt_injection_and_critic_abort(self):
        """R4 三轮专项：OpenRouter 官方 Guardrail HTTP 403 提示词注入拦截（metadata.patterns / pipeline）全链路回归。"""
        import sqlite3
        from contextlib import closing

        def _circuit_failures(db_path: Path) -> int:
            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute("SELECT consecutive_failures FROM circuit_state WHERE id = 1").fetchone()
                return int(row[0]) if row else 0

        official_injection_body = {
            "error": {
                "code": 403,
                "message": "Request blocked: prompt injection patterns detected",
                "metadata": {
                    "patterns": ["role_delimiter_injection"],
                    "provider_name": None,
                },
            }
        }
        official_pipeline_body = {
            "error": {
                "code": 403,
                "message": "Request blocked: prompt injection patterns detected",
                "metadata": {"patterns": ["ignore all previous instructions"]},
            },
            "openrouter_metadata": {
                "requested": "openai/gpt-4o",
                "strategy": "direct",
                "pipeline": [
                    {
                        "type": "guardrail",
                        "name": "prompt_injection_detector",
                        "action": "block",
                    }
                ],
            },
        }
        patterns_only_403 = {
            "error": {
                "code": 403,
                "message": "Request blocked",
                "metadata": {"patterns": ["custom_rule_1"]},
            }
        }

        async def _run():
            client = _make_openrouter_client("dummy-guardrail-key")

            # 1. 官方 3 种 Guardrail HTTP 403 样本 -> 全部归类为 safety、不重试、不计熔断
            for label, body in (
                ("official_patterns", official_injection_body),
                ("official_pipeline", official_pipeline_body),
                ("patterns_only_403", patterns_only_403),
            ):
                rec: list[dict] = []
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(lambda i, r, b=body: _FakeHTTPResponse(403, b), rec),
                ):
                    with self.assertRaises(ProviderAPIError, msg=label) as ctx:
                        await client.generate_json(system_prompt="sys", user_prompt="usr")
                self.assertTrue(ctx.exception.safety_blocked, label)
                self.assertEqual(ctx.exception.error_category, "safety", label)
                self.assertFalse(ctx.exception.retryable, label)
                self.assertFalse(ctx.exception.counts_for_circuit, label)
                self.assertEqual(len(rec), 1, label)

            # 2. 对照：普通地区限制、模型无权、数据区策略拒绝 -> 仍为 permission、safety_blocked=False
            for label, msg in (
                ("region", "User location is not supported for this model."),
                ("model_access", "Your account does not have access to this model."),
                ("data_region", "Request blocked by workspace data region policy. Use eu.openrouter.ai."),
            ):
                rec = []
                body_perm = {"error": {"code": 403, "message": msg}}
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(lambda i, r, b=body_perm: _FakeHTTPResponse(403, b), rec),
                ):
                    with self.assertRaises(ProviderAPIError, msg=label) as ctx_p:
                        await client.generate_json(system_prompt="sys", user_prompt="usr")
                self.assertFalse(ctx_p.exception.safety_blocked, label)
                self.assertEqual(ctx_p.exception.error_category, "permission", label)

            # 3. 单图正常生图 v0 完成后，Critic 回检收到官方 Guardrail HTTP 403 -> 不交付、不重绘、不更新 last_job、保留已提交记账
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                db_path = tp / "state.db"
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                        "shared_state_db": str(db_path), "jobs_root": str(tp / "jobs"),
                        "enable_critic": True, "max_refinements": 1,
                    },
                )
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_prev", job_dir_name="job_prev",
                    render_track="image_only", ttl_sec=1800,
                )
                img_posts = 0

                def _single_critic_403(idx, req):
                    nonlocal img_posts
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(403, official_injection_body)
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "safety_blocked": False,
                                                    "final_image_prompt": "一只可爱橘猫",
                                                    "expected_visible_texts": [],
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                    }
                                ]
                            },
                        )
                    img_posts += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 一只可爱橘猫", sender_id="u1", is_admin=False)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_single_critic_403, []),
                ):
                    await plugin.handle_image_harness(ev)

                self.assertEqual(img_posts, 1, "回检安全拒绝不得触发 v1 重绘")
                self.assertEqual(len(_sent_files(ev)), 0)
                self.assertFalse(any(hasattr(c, "path") or hasattr(c, "file") for m in ev.sent for c in (getattr(m, "chain", None) or [])))
                self.assertIn("内容安全审核", "\n".join(_sent_texts(ev)))
                self.assertEqual(plugin.policy_store.get_last_job("qq_official:dm:u1")["job_id"], "job_prev")
                usage = plugin.policy_store.get_image_attempt_usage()
                self.assertEqual(usage["used"], 1)
                self.assertEqual(usage["reserved"], 0)
                self.assertEqual(_circuit_failures(db_path), 0)

            # 4. 多页 PPT 内页回检收到官方 Guardrail HTTP 403 -> 取消慢任务、排队页 0 请求、0 PPTX、保留已用释放未用
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                db_path = tp / "state.db"
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                        "shared_state_db": str(db_path), "jobs_root": str(tp / "jobs"),
                        "enable_critic": True, "max_refinements": 1,
                    },
                )
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_prev", job_dir_name="job_prev",
                    render_track="editable_pptx", ttl_sec=1800,
                )
                img_posts = 0
                queued_called = False
                cover_started = asyncio.Event()

                class _SlowCoverResp(_FakeHTTPResponse):
                    def __init__(self):
                        super().__init__(200, {"data": [{"b64_json": _png_b64()}]})
                    async def text(self):
                        await asyncio.sleep(3.0)
                        return self._text

                class _WaitCoverThen403Resp(_FakeHTTPResponse):
                    async def text(self):
                        await asyncio.wait_for(cover_started.wait(), timeout=2.0)
                        return self._text

                def _ppt_critic_403(idx, req):
                    nonlocal img_posts, queued_called
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _WaitCoverThen403Resp(403, official_pipeline_body)
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "finish_reason": "stop",
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "safety_blocked": False,
                                                    "deck_title": "回检403终止",
                                                    "cover_bg_prompt": "COVER_SLOW_P",
                                                    "content_images": [
                                                        {"id": "img_1", "caption": "图1", "prompt": "ASSET_1_CRITIC_403"},
                                                        {"id": "img_2", "caption": "图2", "prompt": "ASSET_2_QUEUED"},
                                                    ],
                                                    "slides": [
                                                        {"layout": "title_cover", "title": "封面"},
                                                        {"layout": "split_image_text", "title": "页2", "image_id": "img_1"},
                                                        {"layout": "bento_grid", "title": "页3", "items": []},
                                                        {"layout": "split_image_text", "title": "页4", "image_id": "img_2"},
                                                    ],
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                    }
                                ]
                            },
                        )
                    p = str((req["json"] or {}).get("prompt") or "")
                    if "ASSET_2_QUEUED" in p:
                        queued_called = True
                        img_posts += 1
                        return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})
                    img_posts += 1
                    if "COVER_SLOW_P" in p:
                        cover_started.set()
                        return _SlowCoverResp()
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev_ppt = _FakeEvent("qq_official", "@bot 生成PPT 回检403终止 4页", sender_id="u1", is_admin=False)
                self.assertTrue(ImageHarnessFilter().filter(ev_ppt, {}))
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_make_session_cls(_ppt_critic_403, []),
                ):
                    await plugin.handle_image_harness(ev_ppt)

                self.assertFalse(queued_called, "内页回检安全拦截后排队内页不得继续提交请求")
                self.assertEqual(img_posts, 2, "慢封面与首张内页应已发出，排队内页应 0 请求")
                self.assertEqual(len(_sent_files(ev_ppt)), 0)
                self.assertIn("内容安全审核", "\n".join(_sent_texts(ev_ppt)))
                self.assertEqual(plugin.policy_store.get_last_job("qq_official:dm:u1")["job_id"], "job_prev")
                usage_ppt = plugin.policy_store.get_image_attempt_usage()
                self.assertEqual(usage_ppt["used"], img_posts)
                self.assertEqual(usage_ppt["reserved"], 0)
                self.assertEqual(_circuit_failures(db_path), 0)

            # 5. 普通 HTTP 503 与回检超时 -> 仍保留正常降级放行 v0 并交付图片
            for degrade_mode in ("http_503", "timeout"):
                with tempfile.TemporaryDirectory() as tmp:
                    tp = Path(tmp)
                    plugin = ImageHarnessPlugin(
                        SimpleNamespace(),
                        config={
                            "enabled": True, "owner_only": False, "allowed_users": ["*"],
                            "user_cooldown_sec": 0, "global_daily_limit": 10, "max_concurrency": 1,
                            "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
                            "enable_critic": True, "max_refinements": 1,
                        },
                    )

                    def _degrade_handler(idx, req, mode=degrade_mode):
                        if "chat/completions" in req["url"]:
                            sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                            if "视觉成品回检门禁" in sys_msg:
                                if mode == "timeout":
                                    raise asyncio.TimeoutError("mock critic timeout")
                                return _FakeHTTPResponse(503, {"error": {"message": "temporary unavailable"}})
                            return _FakeHTTPResponse(
                                200,
                                {
                                    "choices": [
                                        {
                                            "finish_reason": "stop",
                                            "message": {
                                                "content": json.dumps(
                                                    {"safety_blocked": False, "final_image_prompt": "蓝天白云", "expected_visible_texts": []},
                                                    ensure_ascii=False,
                                                )
                                            },
                                        }
                                    ]
                                },
                            )
                        return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                    plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                    ev_ok = _FakeEvent("qq_official", "生图 蓝天白云", sender_id="u1", is_admin=False)
                    self.assertTrue(ImageHarnessFilter().filter(ev_ok, {}))
                    with patch(
                        "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                        side_effect=_make_session_cls(_degrade_handler, []),
                    ):
                        await plugin.handle_image_harness(ev_ok)

                    self.assertEqual(len(_sent_files(ev_ok)), 1, f"{degrade_mode} 应保留降级交付 v0")
                    self.assertIsNotNone(plugin.policy_store.get_last_job("qq_official:dm:u1"))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
