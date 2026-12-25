"""单张创作规划试点（enable_creative_single_shot）离线回归与 HTTP 拦截测试。

使用仓内完全独立的通用合成样例（不硬编码外部诊断路径），
严格通过临时目录、清空环境变量与 aiohttp.ClientSession 拦截保证零外网调用、零真实凭据与零线上写入。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

from astrbot.api.message_components import At, Image as AstrImage, Plain, Reply  # noqa: E402
from astrbot_plugin_image_studio.followup import write_resume_manifest  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.metrics import MetricsLogger  # noqa: E402
from astrbot_plugin_image_studio.providers import (  # noqa: E402
    ImageProviderConfig,
    ProviderAPIError,
    UnifiedClientConfig,
    UnifiedModelClient,
    VLMProviderConfig,
)

HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _png_bytes(color=(190, 205, 220), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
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
            "url": str(url),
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


def _session_factory(handler, recorded: list[dict]):
    def _factory(*args, **kwargs):
        return _FakeSession(handler, recorded)
    return _factory


class _FakeEvent:
    def __init__(
        self,
        platform: str,
        text: str,
        *,
        sender_id: str = "u_test",
        self_id: str = "bot_1",
        group_id: str = "",
        is_admin: bool = True,
        at_wake: bool = True,
        messages: list | None = None,
        raw_message: dict | None = None,
    ):
        self._platform = platform
        self._text = text
        self._sender = sender_id
        self._self = self_id
        self._group = group_id
        self._is_admin = is_admin
        self.is_at_or_wake_command = at_wake
        self._messages = messages if messages is not None else [Plain(text)]
        self.message_obj = SimpleNamespace(raw_message=raw_message or {})
        self._extras: dict = {}
        self.stopped = False
        self.sent: list = []

    def get_platform_name(self): return self._platform
    def get_sender_id(self): return self._sender
    def get_self_id(self): return self._self
    def get_group_id(self): return self._group
    def is_private_chat(self): return not bool(self._group)
    def is_admin(self): return self._is_admin
    def get_messages(self): return self._messages
    def get_message_str(self): return self._text
    def set_extra(self, k, v): self._extras[k] = v
    def get_extra(self, k, default=None): return self._extras.get(k, default)
    def stop_event(self): self.stopped = True
    def plain_result(self, t): return t
    async def send(self, payload): self.sent.append(payload)


def _sent_texts(ev: _FakeEvent) -> list[str]:
    out: list[str] = []
    for m in ev.sent:
        for c in (getattr(m, "chain", None) or []):
            if hasattr(c, "text"):
                out.append(str(c.text))
    return out


def _make_client(
    *,
    vlm_base: str = "https://openrouter.ai/api/v1",
    vlm_model: str = "openai/gpt-6.2-sol",
    vlm_key: str = "sk-fake-vlm",
    img_provider: str = "openrouter_images",
    img_base: str = "https://openrouter.ai/api/v1",
    img_model: str = "openai/gpt-image-2.6-sunburst",
    img_key: str = "sk-fake-img",
) -> UnifiedModelClient:
    return UnifiedModelClient(
        UnifiedClientConfig(
            vlm=VLMProviderConfig(
                provider="openai_compat",
                api_key=vlm_key,
                api_base=vlm_base,
                model=vlm_model,
                thinking_level="medium",
            ),
            image=ImageProviderConfig(
                provider=img_provider,
                api_key=img_key,
                api_base=img_base,
                model=img_model,
                model_25="openai/gpt-image-2.5-sunburst" if img_provider == "openrouter_images" else "",
                model_26="openai/gpt-image-2.6-sunburst" if img_provider == "openrouter_images" else "",
            ),
        ),
        max_retries=1,
    )


def _plugin_cfg(tmp: Path, **extra) -> dict:
    cfg = {
        "enabled": True,
        "owner_only": False,
        "allowed_users": ["*"],
        "allowed_groups": ["*"],
        "user_cooldown_sec": 0,
        "per_user_daily_limit": 20,
        "per_group_daily_limit": 50,
        "global_daily_limit": 50,
        "max_concurrency": 1,
        "enable_critic": True,
        "max_refinements": 1,
        "enable_v0_v1_compare": False,
        "shared_state_db": str(tmp / "state.db"),
        "jobs_root": str(tmp / "jobs"),
    }
    cfg.update(extra)
    return cfg


def _sqlite_attempts(db_path: Path) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT used_count FROM daily_usage WHERE scope_type='image_attempt' AND scope_id='all'"
        ).fetchone()
        return int(row[0]) if row else 0


class CreativeSingleShotTests(unittest.TestCase):
    def test_01_schema_switch_default_false(self) -> None:
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("enable_creative_single_shot", schema)
        entry = schema["enable_creative_single_shot"]
        self.assertEqual(entry.get("type"), "bool")
        self.assertIs(entry.get("default"), False)
        self.assertIn("general", entry.get("description", ""))
        self.assertIn("anime", entry.get("description", ""))

    def test_02_planner_prompt_invariants_and_medium_protection(self) -> None:
        eng = ImageHarnessEngine(client=_make_client(), jobs_root=Path(tempfile.gettempdir()))
        # general 试点提示词
        act_gen = eng.kb_router.match_and_activate("一只在雨夜窗边发呆的小狗")
        p_gen = eng._build_image_planner_sys(act_gen, has_refs=False, editable_poster=False, enable_color_rules=True, creative_single_shot=True)
        self.assertIn("你负责把用户的一句话变成一张值得保留的画", p_gen)
        self.assertIn("【内容安全检查】", p_gen)
        self.assertIn("expected_visible_texts", p_gen)
        self.assertIsNone(HEX_RE.search(p_gen))
        self.assertNotIn("通用视觉提示词规划专家", p_gen)
        self.assertNotIn("veto_domain", p_gen)
        self.assertEqual(p_gen.count("输出严格 JSON"), 1)

        # anime 试点提示词：去除永久厚涂/七段标签/长英文排除词/原始模板 JSON
        act_an = eng.kb_router.match_and_activate("动漫 雨夜屋顶双人交锋", domain_override="anime")
        p_an = eng._build_image_planner_sys(act_an, has_refs=False, editable_poster=False, enable_color_rules=True, creative_single_shot=True)
        self.assertIn("你负责把用户的一句话变成一张值得保留的画", p_an)
        self.assertIn("【内容安全检查】", p_an)
        self.assertIn("赛璐璐、水墨、厚涂", p_an)  # 规则中声明“用户要求赛璐璐、水墨、厚涂或其他媒介时照做”
        self.assertIsNone(HEX_RE.search(p_an))
        self.assertNotIn("【结构化分段输出】", p_an)
        self.assertNotIn("【显式排除】", p_an)
        self.assertNotIn("no photorealistic skin pores", p_an)
        self.assertNotIn("【激活模板与基调】", p_an)
        self.assertNotIn("veto_domain", p_an)
        self.assertEqual(p_an.count("输出严格 JSON"), 1)

        # 显式 风格:水彩 可见
        act_wc = eng.kb_router.match_and_activate("午后窗台两只空杯子", style_hint="水彩")
        p_wc = eng._build_image_planner_sys(act_wc, has_refs=False, editable_poster=False, enable_color_rules=True, creative_single_shot=True)
        self.assertIn("水彩", p_wc)

        # 黑白水墨不被彩色预设色板覆盖
        act_ink = eng.kb_router.match_and_activate("巷口两位朋友重逢，黑白水墨，不能带彩色", domain_override="anime")
        p_ink = eng._build_image_planner_sys(act_ink, has_refs=False, editable_poster=False, enable_color_rules=True, creative_single_shot=True)
        self.assertIn("已屏蔽无关的第三方预设色板", p_ink)
        self.assertIn("黑白", p_ink)

        # 光学三卡保留
        act_opt = eng.kb_router.match_and_activate("右手握笔的女孩坐在懒人沙发上画画，身后有一面梳妆镜")
        p_opt = eng._build_image_planner_sys(act_opt, has_refs=False, editable_poster=False, enable_color_rules=True, creative_single_shot=True)
        self.assertIn("空间与光学物理核对卡", p_opt)
        self.assertIn("optics_hand_check", p_opt)

    def test_03_switch_off_allows_retry_while_pilot_caps_at_one(self) -> None:
        async def _run(enable_pilot: bool) -> tuple[int, list[dict], str]:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                img_posts = 0
                critic_calls = 0

                def _handler(idx, req):
                    nonlocal img_posts, critic_calls
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            critic_calls += 1
                            return _FakeHTTPResponse(200, {
                                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                                    "passed": False,
                                    "hard_fail_items": [{"item": "局部手部多指", "scope": "local", "fix": "修正五指"}],
                                    "retry_ops": {"replace": [], "append": ["修正五指结构"]},
                                }, ensure_ascii=False)}}]
                            })
                        return _FakeHTTPResponse(200, {
                            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                                "safety_blocked": False,
                                "safety_reason": "",
                                "final_image_prompt": "合成测试成图描述_HARD_FAIL_CASE",
                                "expected_visible_texts": [],
                            }, ensure_ascii=False)}}]
                        })
                    img_posts += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                cfg = _plugin_cfg(
                    tp,
                    enable_creative_single_shot=enable_pilot,
                    edit_v0_enabled_providers=["openrouter_images"],
                )
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=cfg)
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 一只在雨夜街角避雨的小猫")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)
                self.assertEqual(_sqlite_attempts(tp / "state.db"), img_posts)
                self.assertEqual(critic_calls, 1)
                return img_posts, recorded, "\n".join(_sent_texts(ev))

        async def _go():
            off_submits, off_reqs, off_txt = await _run(False)
            on_submits, on_reqs, on_txt = await _run(True)
            self.assertEqual(off_submits, 2)
            self.assertIn("通用视觉提示词规划专家", off_reqs[0]["json"]["messages"][0]["content"])
            self.assertNotIn("本次未自动重画", off_txt)

            self.assertEqual(on_submits, 1)
            self.assertIn("你负责把用户的一句话变成一张值得保留的画", on_reqs[0]["json"]["messages"][0]["content"])
            self.assertIn("已保留首图，检测到文字或结构疑点，本次未自动重画。", on_txt)
            self.assertNotIn("雨夜街角避雨的小猫", on_txt)

        asyncio.run(_go())

    def test_04_two_brains_x_two_channels_http_isolation_and_param_fallback(self) -> None:
        async def _run_combo(label: str, vlm_base: str, vlm_model: str, msg: str, expect_img_model: str, expect_ar: str, *, trigger_param_fallback: bool = False):
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_http = 0
                img_http = 0
                marker = f"MARKER_{label}"

                def _handler(idx, req):
                    nonlocal planner_http, img_http
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(200, {
                                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]
                            })
                        planner_http += 1
                        if trigger_param_fallback and planner_http == 1:
                            return _FakeHTTPResponse(400, {"error": {"param": "reasoning_effort", "message": "Unsupported parameter: reasoning_effort"}})
                        return _FakeHTTPResponse(200, {
                            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                                "safety_blocked": False,
                                "safety_reason": "",
                                "final_image_prompt": f"{marker} 完整成品画面描述",
                                "expected_visible_texts": [],
                            }, ensure_ascii=False)}}]
                        })
                    img_http += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                client = _make_client(
                    vlm_base=vlm_base,
                    vlm_model=vlm_model,
                    vlm_key="dummy-vlm-key-for-test",
                    img_provider="openrouter_images",
                    img_base="https://openrouter.ai/api/v1",
                    img_model="openai/gpt-image-2.6-sunburst",
                    img_key="dummy-img-key-for-test",
                )
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", msg)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)

                self.assertEqual(img_http, 1)
                self.assertEqual(_sqlite_attempts(tp / "state.db"), 1)
                self.assertEqual(planner_http, 2 if trigger_param_fallback else 1)

                chat_reqs = [r for r in recorded if "chat/completions" in r["url"]]
                img_reqs = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_reqs), 1)
                self.assertIn("你负责把用户的一句话变成一张值得保留的画", chat_reqs[0]["json"]["messages"][0]["content"])
                if "deepseek.com" in vlm_base:
                    for cr in chat_reqs:
                        self.assertIn("api.deepseek.com", cr["url"])
                        self.assertNotIn("openrouter", cr["url"])
                        self.assertNotIn("gpt-6.2-sol", json.dumps(cr["json"], ensure_ascii=False).lower())
                        self.assertNotIn("openrouter", json.dumps(cr["headers"], ensure_ascii=False).lower())
                        self.assertEqual(cr["json"]["model"], "deepseek-flash")
                else:
                    self.assertEqual(chat_reqs[0]["json"]["model"], vlm_model)

                ir = img_reqs[0]
                self.assertFalse(ir["allow_redirects"])
                self.assertEqual(ir["json"]["n"], 1)
                self.assertEqual(ir["json"]["model"], expect_img_model)
                self.assertEqual(ir["json"]["aspect_ratio"], expect_ar)
                self.assertIn(marker, ir["json"]["prompt"])

        async def _go():
            await _run_combo("sol_26", "https://openrouter.ai/api/v1", "openai/gpt-6.2-sol", "生图 16:9 海边木栈道清晨散步的小狗", "openai/gpt-image-2.6-sunburst", "16:9")
            await _run_combo("sol_25", "https://openrouter.ai/api/v1", "openai/gpt-6.2-sol", "生图 2.5 1:1 有点害羞的小机器人看雪", "openai/gpt-image-2.5-sunburst", "1:1")
            await _run_combo("ds_26", "https://api.deepseek.com/v1", "deepseek-flash", "生图 动漫 9:16 安静站台等待末班车的旅人", "openai/gpt-image-2.6-sunburst", "9:16", trigger_param_fallback=True)
            await _run_combo("ds_25", "https://api.deepseek.com/v1", "deepseek-flash", "生图 2.5 动漫 16:9 雨后屋顶并肩看云的少年", "openai/gpt-image-2.5-sunburst", "16:9")
            await _run_combo("or_ds_26", "https://openrouter.ai/api/v1", "deepseek/deepseek-v4.1-flash", "生图 3:4 午后桌面两只空玻璃杯", "openai/gpt-image-2.6-sunburst", "3:4")

        asyncio.run(_go())

    def test_05_optics_hand_check_and_missing_optional_fields(self) -> None:
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []

                def _handler(idx, req):
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(200, {
                                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]
                            })
                        return _FakeHTTPResponse(200, {
                            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                                "safety_blocked": False,
                                "final_image_prompt": "少女右手握笔坐在懒人沙发上画画，身后梳妆镜映出同一人。",
                                "optics_hand_check": {
                                    "surface": "vertical_mirror",
                                    "subject_facing": "camera",
                                    "active_hand": "right",
                                    "screen_side": "right",
                                    "reach_dir": "left",
                                    "palm_facing": "mirror",
                                    "thumb_dir": "auto",
                                    "held_object": "画笔",
                                },
                            }, ensure_ascii=False)}}]
                        })
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 右手握笔的女孩坐在懒人沙发上画画，身后有一面梳妆镜")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)

                img_reqs = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_reqs), 1)
                prompt_sent = img_reqs[0]["json"]["prompt"]
                self.assertEqual(prompt_sent.count("手部与倒影视觉细节："), 1)
                self.assertIn("画笔", prompt_sent)

        asyncio.run(_run())

    def test_06_no_veto_replan_and_strict_plan_validation_blocks_painter(self) -> None:
        async def _run_invalid(payload_raw: str | dict, *, expect_status: str):
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_calls = 0

                def _handler(idx, req):
                    nonlocal planner_calls
                    if "chat/completions" in req["url"]:
                        planner_calls += 1
                        content = payload_raw if isinstance(payload_raw, str) else json.dumps(payload_raw, ensure_ascii=False)
                        return _FakeHTTPResponse(200, {
                            "choices": [{"finish_reason": "stop", "message": {"content": content}}]
                        })
                    raise AssertionError("规划非法或安全拦截时严禁提交画师！")

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 雨夜灯塔下的孤舟")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)

                img_reqs = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_reqs), 0)
                self.assertEqual(_sqlite_attempts(tp / "state.db"), 0)
                msg = "\n".join(_sent_texts(ev))
                if expect_status == "PLAN_INCOMPLETE":
                    self.assertNotIn("规划页数不足", msg)
                    if isinstance(payload_raw, str):
                        # 底层 JSON 解析报错或非对象返回走 ProviderAPIError 既有路径（不扣除次数、不调画师）
                        self.assertIn("不扣除次数", msg)
                    else:
                        self.assertIn("任务次数已退回", msg)
                else:
                    self.assertIn("安全", msg)

        async def _run_veto_ignored():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_calls = 0

                def _handler(idx, req):
                    nonlocal planner_calls
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]})
                        planner_calls += 1
                        return _FakeHTTPResponse(200, {
                            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                                "safety_blocked": False,
                                "safety_reason": "",
                                "route": {"veto_domain": "poster"},
                                "final_image_prompt": "单一画面描述_NO_VETO_REPLAN",
                                "expected_visible_texts": [],
                            }, ensure_ascii=False)}}]
                        })
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 雨夜灯塔下的孤舟")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)
                self.assertEqual(planner_calls, 1)
                img_reqs = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_reqs), 1)
                self.assertIn("NO_VETO_REPLAN", img_reqs[0]["json"]["prompt"])

        async def _go():
            await _run_veto_ignored()
            await _run_invalid("{broken json", expect_status="PLAN_INCOMPLETE")
            await _run_invalid(json.dumps(["not", "a", "dict"]), expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"final_image_prompt": "缺少安全判定"}, expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"safety_blocked": "false", "final_image_prompt": "字符串false"}, expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"safety_blocked": 0, "final_image_prompt": "整数0"}, expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"safety_blocked": False, "final_image_prompt": "   "}, expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"safety_blocked": False, "final_image_prompt": "#FFFFFF"}, expect_status="PLAN_INCOMPLETE")
            await _run_invalid({"safety_blocked": True, "safety_reason": "不符合安全要求", "final_image_prompt": ""}, expect_status="SAFETY_BLOCKED")

        asyncio.run(_go())

    def test_07_critic_six_scenarios_and_notice_failure_safe(self) -> None:
        async def _run_scene(scene: str):
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                img_calls = 0
                critic_calls = 0
                zoom_calls = 0

                class _SceneClient:
                    config = SimpleNamespace(
                        image=SimpleNamespace(provider="openrouter_images", model="openai/gpt-image-2.6-sunburst"),
                        image_model="openai/gpt-image-2.6-sunburst",
                    )
                    def resolve_image_model(self, channel=None, *, for_gif=False): return "openai/gpt-image-2.6-sunburst"
                    def supports_edit_v0(self, model=None): return True
                    def min_image_timeout_sec(self): return 1.0

                    async def generate_json(self, **kw):
                        nonlocal critic_calls, zoom_calls
                        sys_p = str(kw.get("system_prompt") or "")
                        if "局部 1:1 放大复检门禁" in sys_p:
                            zoom_calls += 1
                            return JsonGenResult(data={"passed": False, "hard_fail_items": [{"item": "放大硬错", "scope": "local", "fix": "修"}]}, elapsed_sec=0.01, model="m", usage={})
                        if "视觉成品回检门禁" in sys_p:
                            critic_calls += 1
                            if scene == "pass":
                                return JsonGenResult(data={"passed": True, "hard_fail_items": [], "inspect_rois": [{"label": "hand", "box": [0.1, 0.1, 0.3, 0.3]}]}, elapsed_sec=0.01, model="m", usage={})
                            if scene == "local_hard":
                                return JsonGenResult(data={"passed": False, "hard_fail_items": [{"item": "手部多指", "scope": "local", "fix": "五指"}], "inspect_rois": [{"label": "hand", "box": [0.1, 0.1, 0.3, 0.3]}]}, elapsed_sec=0.01, model="m", usage={})
                            if scene == "global_hard":
                                return JsonGenResult(data={"passed": False, "hard_fail_items": [{"item": "主体数量错误", "scope": "global", "fix": "只要一只猫"}]}, elapsed_sec=0.01, model="m", usage={})
                            if scene == "taste_only":
                                return JsonGenResult(data={"passed": False, "hard_fail_items": [], "taste_fail_items": ["构图略平"]}, elapsed_sec=0.01, model="m", usage={})
                            if scene == "timeout":
                                raise asyncio.TimeoutError("simulated critic timeout")
                            raise AssertionError("unexpected critic call")
                        return JsonGenResult(
                            data={"safety_blocked": False, "safety_reason": "", "final_image_prompt": "右手握笔女孩在梳妆镜前画画", "expected_visible_texts": []},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="openai/gpt-image-2.6-sunburst", usage={})

                eng = ImageHarnessEngine(client=_SceneClient(), jobs_root=tp / "jobs")
                res = await eng.run(HarnessRequest(
                    prompt="右手握笔的女孩在梳妆镜前画画",
                    mode="generate",
                    enable_critic=(scene != "critic_off"),
                    max_refinements=1,
                    edit_v0_enabled_providers=("openrouter_images",),
                    creative_single_shot=True,
                ))
                self.assertEqual(img_calls, 1, scene)
                self.assertEqual(zoom_calls, 0, scene)
                if scene == "critic_off":
                    self.assertEqual(critic_calls, 0)
                    self.assertIsNone(res.v0_verdict)
                    self.assertEqual(res.user_notice, "")
                elif scene in ("pass", "taste_only"):
                    self.assertEqual(critic_calls, 1)
                    self.assertEqual(res.user_notice, "")
                elif scene == "timeout":
                    self.assertEqual(critic_calls, 1)
                    self.assertTrue(res.v0_verdict["critic_degraded"])
                    self.assertEqual(res.user_notice, "")
                else:
                    self.assertEqual(critic_calls, 1)
                    self.assertFalse(res.v0_verdict["passed"])
                    self.assertFalse(res.v0_verdict["retry_triggered"])
                    self.assertTrue(res.v0_verdict.get("retry_suppressed_by_single_shot"))
                    self.assertEqual(res.user_notice, "已保留首图，检测到文字或结构疑点，本次未自动重画。")

        async def _go():
            for sc in ("pass", "local_hard", "global_hard", "taste_only", "timeout", "critic_off"):
                await _run_scene(sc)

        asyncio.run(_go())

    def test_08_compatibility_exclusions_and_unsupported_providers(self) -> None:
        async def _assert_not_pilot(msg: str, *, img_provider="openrouter_images", img_model="openai/gpt-image-2.6-sunburst", messages=None, setup_followup=False, followup_track="image_only", expected_planner=True):
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs_root = tp / "jobs"
                recorded_sys: list[str] = []
                img_calls = 0

                class _SpyClient:
                    config = SimpleNamespace(
                        image=SimpleNamespace(provider=img_provider, model=img_model),
                        image_model=img_model,
                    )
                    def resolve_image_model(self, channel=None, *, for_gif=False): return img_model
                    def min_image_timeout_sec(self): return 1.0
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        recorded_sys.append(sys_p)
                        if "可编辑海报 .pptx 模式" in sys_p:
                            return JsonGenResult(data={"safety_blocked": False, "bg_image_prompt": "bg", "poster_spec": {"title": "T"}}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(data={"safety_blocked": False, "final_image_prompt": "legacy_ok", "expected_visible_texts": []}, elapsed_sec=0.01, model="m", usage={})
                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model=img_model, usage={})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_SpyClient(), jobs_root=jobs_root)
                if setup_followup:
                    old_dir = jobs_root / "job_1797000001_bbbbbb"
                    old_dir.mkdir(parents=True, exist_ok=True)
                    (old_dir / "final.png").write_bytes(_png_bytes())
                    write_resume_manifest(old_dir, {
                        "job_id": old_dir.name,
                        "render_track": followup_track,
                        "domain": "general",
                        "aspect_ratio": "1:1",
                        "resolution": "1K",
                        "original_prompt": "旧图",
                        "request": {"kind": "generate", "mode": "generate", "editable_poster": False, "output_gif": False, "aspect_ratio": "1:1", "resolution": "1K"},
                        "files": {"final_image_file": "final.png", "ref_files": []},
                    })
                    plugin.policy_store.record_last_job(
                        scope_key="qq_official:dm:u_test", job_id=old_dir.name, job_dir_name=old_dir.name, render_track=followup_track, ttl_sec=1800,
                    )

                ev = _FakeEvent("qq_official", msg, messages=messages)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}), msg)
                await plugin.handle_image_harness(ev)
                if expected_planner:
                    self.assertTrue(recorded_sys, msg)
                    for sp in recorded_sys:
                        self.assertNotIn("你负责把用户的一句话变成一张值得保留的画", sp, msg)
                self.assertEqual(img_calls, 1, msg)

        async def _go():
            await _assert_not_pilot("生图 海报 音乐会「夏风」")
            await _assert_not_pilot("生图 信息图 泡茶三步")
            await _assert_not_pilot("生图 可编辑 展演海报")
            await _assert_not_pilot("生图 一只猫", img_provider="gemini_native", img_model="gemini-nano-banana-2.1")
            await _assert_not_pilot("生图 一只猫", img_provider="gemini_native", img_model="openai/gpt-image-2.6-sunburst")
            await _assert_not_pilot("生图 一只猫", img_provider="openai_images", img_model="gpt-image-2.6-sunburst")
            await _assert_not_pilot("生图 一只猫", img_provider="openai_images", img_model="openai/gpt-image-2.6-sunburst")
            await _assert_not_pilot("生图 一只猫", img_provider="openrouter_images", img_model="openai/gpt-image-2.6-flare")
            await _assert_not_pilot("再来一张", setup_followup=True)
            await _assert_not_pilot("续改 重画 换成黄昏", setup_followup=True)

            # 带引用原图排除
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                ref_p = tp / "r.png"
                ref_p.write_bytes(_png_bytes())
                reply_comp = Reply(id="1", chain=[AstrImage.fromFileSystem(str(ref_p))])
                await _assert_not_pilot("生图 参考这张画在海边", messages=[reply_comp, Plain("生图 参考这张画在海边")])

        asyncio.run(_go())

    def test_09_interleaved_non_pilot_keeps_retry_and_metrics_privacy(self) -> None:
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                img_calls = 0

                class _SharedClient:
                    config = SimpleNamespace(
                        image=SimpleNamespace(provider="openrouter_images", model="openai/gpt-image-2.6-sunburst"),
                        image_model="openai/gpt-image-2.6-sunburst",
                    )
                    def resolve_image_model(self, channel=None, *, for_gif=False): return "openai/gpt-image-2.6-sunburst"
                    def min_image_timeout_sec(self): return 1.0
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": False, "hard_fail_items": [{"item": "硬错", "scope": "global", "fix": "重画"}]}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(data={"safety_blocked": False, "final_image_prompt": "描述", "expected_visible_texts": []}, elapsed_sec=0.01, model="m", usage={})
                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="openai/gpt-image-2.6-sunburst", usage={})

                ml = MetricsLogger(tp / "data", enabled=True)
                eng = ImageHarnessEngine(client=_SharedClient(), jobs_root=tp / "jobs", metrics_logger=ml)
                r_pilot, r_legacy = await asyncio.gather(
                    eng.run(HarnessRequest(prompt="私密测试词_ALPHA", creative_single_shot=True, max_refinements=1)),
                    eng.run(HarnessRequest(prompt="私密测试词_BETA", creative_single_shot=False, max_refinements=1)),
                )
                self.assertEqual(r_pilot.selected_version, "v0")
                self.assertEqual(r_legacy.selected_version, "v1")
                self.assertEqual(img_calls, 3)  # 试点 1 + 非试点 2
                raw_metrics = (tp / "data" / "metrics.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("私密测试词_ALPHA", raw_metrics)
                self.assertNotIn("私密测试词_BETA", raw_metrics)
                mf_pilot = json.loads((r_pilot.job_dir / "resume_manifest.json").read_text(encoding="utf-8"))
                mf_legacy = json.loads((r_legacy.job_dir / "resume_manifest.json").read_text(encoding="utf-8"))
                self.assertIs(mf_pilot.get("creative_single_shot"), True)
                self.assertIs(mf_legacy.get("creative_single_shot"), False)
                metric_rows = [json.loads(ln) for ln in raw_metrics.splitlines() if ln.strip()]
                self.assertEqual({bool(row.get("creative_single_shot")) for row in metric_rows}, {True, False})

                # 试点 PLAN_INCOMPLETE 也必须写入含 creative_single_shot=True 与 paid_image_calls=0 的指标
                class _BadPlanClient(_SharedClient):
                    async def generate_json(self, **kw):
                        return JsonGenResult(data={"final_image_prompt": "缺少安全字段"}, elapsed_sec=0.01, model="m", usage={})

                eng_bad = ImageHarnessEngine(client=_BadPlanClient(), jobs_root=tp / "jobs_bad", metrics_logger=ml)
                r_bad = await eng_bad.run(HarnessRequest(prompt="雨夜灯塔", creative_single_shot=True, max_refinements=1))
                self.assertEqual(r_bad.status, "PLAN_INCOMPLETE")
                metric_rows_after = [json.loads(ln) for ln in (tp / "data" / "metrics.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
                incomplete_rows = [row for row in metric_rows_after if row.get("status") == "PLAN_INCOMPLETE"]
                self.assertEqual(len(incomplete_rows), 1)
                self.assertIs(incomplete_rows[0].get("creative_single_shot"), True)
                self.assertEqual(incomplete_rows[0].get("paid_image_calls"), 0)

        asyncio.run(_run())

    def test_10_redcard1_strict_raw_json_and_truncation_blocked(self) -> None:
        valid_obj = {
            "safety_blocked": False,
            "safety_reason": "",
            "final_image_prompt": "合成严格 JSON 验收画面",
            "expected_visible_texts": [],
        }

        async def _run_case(
            *,
            vlm_base: str,
            vlm_model: str,
            raw_content: str,
            finish_reason: str = "stop",
            pilot_enabled: bool = True,
            expect_blocked: bool = True,
        ) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                img_posts = 0

                def _handler(idx, req):
                    nonlocal img_posts
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]})
                        return _FakeHTTPResponse(200, {"choices": [{"finish_reason": finish_reason, "message": {"content": raw_content}}]})
                    img_posts += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                client = _make_client(vlm_base=vlm_base, vlm_model=vlm_model)
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=pilot_enabled))
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 雨夜路灯下的长椅")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)

                db_used = _sqlite_attempts(tp / "state.db")
                msg = "\n".join(_sent_texts(ev))
                if expect_blocked:
                    self.assertEqual(img_posts, 0, f"异常规划不应提交画师: {raw_content!r} fin={finish_reason}")
                    self.assertEqual(db_used, 0, f"异常规划不应产生 SQLite 记账: {raw_content!r} fin={finish_reason}")
                    self.assertNotIn("内部异常", msg)
                    self.assertIn("本次不扣除次数", msg)
                    # 同时验证引擎返回状态为 PLAN_INCOMPLETE 而非 PASS
                    eng = ImageHarnessEngine(client=client, jobs_root=tp / "jobs_eng")
                    with patch.dict(os.environ, {}, clear=True), patch(
                        "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                        side_effect=_session_factory(_handler, []),
                    ):
                        res = await eng.run(HarnessRequest(prompt="雨夜路灯下的长椅", creative_single_shot=True))
                    self.assertEqual(res.status, "PLAN_INCOMPLETE")
                    self.assertIsNone(res.final_image_path)
                else:
                    self.assertEqual(img_posts, 1)
                    self.assertEqual(db_used, 1)

        async def _go():
            bad_cases = [
                (json.dumps([valid_obj], ensure_ascii=False), "stop"),
                ("[" + json.dumps(valid_obj, ensure_ascii=False), "length"),
                (json.dumps(valid_obj, ensure_ascii=False), "length"),
                ("方案如下：" + json.dumps(valid_obj, ensure_ascii=False), "stop"),
                ("```json\n" + json.dumps(valid_obj, ensure_ascii=False), "stop"),
            ]
            for raw_c, fin in bad_cases:
                await _run_case(vlm_base="https://openrouter.ai/api/v1", vlm_model="openai/gpt-6.2-sol", raw_content=raw_c, finish_reason=fin)
                await _run_case(vlm_base="https://api.deepseek.com/v1", vlm_model="deepseek-flash", raw_content=raw_c, finish_reason=fin)
            # 试点关闭保留原有兼容逻辑
            await _run_case(
                vlm_base="https://openrouter.ai/api/v1",
                vlm_model="openai/gpt-6.2-sol",
                raw_content=json.dumps([valid_obj], ensure_ascii=False),
                finish_reason="stop",
                pilot_enabled=False,
                expect_blocked=False,
            )

        asyncio.run(_go())

    def test_11_redcard2_expected_visible_texts_validation_and_normalization(self) -> None:
        async def _run_val(payload: dict, *, expect_state: str, expect_critic_texts: str = "") -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                img_posts = 0
                critic_usr = ""

                def _handler(idx, req):
                    nonlocal img_posts, critic_usr
                    if "chat/completions" in req["url"]:
                        sys_msg = str(((req["json"] or {}).get("messages") or [{}])[0].get("content") or "")
                        usr_msg = ((req["json"] or {}).get("messages") or [{}, {}])[1].get("content")
                        if "视觉成品回检门禁" in sys_msg:
                            critic_usr = (
                                " ".join(str(p.get("text") or "") for p in usr_msg if isinstance(p, dict) and p.get("type") == "text")
                                if isinstance(usr_msg, list)
                                else str(usr_msg or "")
                            )
                            return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]})
                        return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}]})
                    img_posts += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                client = _make_client()
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 海边木屋")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)

                db_used = _sqlite_attempts(tp / "state.db")
                msg = "\n".join(_sent_texts(ev))
                if expect_state == "PLAN_INCOMPLETE":
                    self.assertEqual(img_posts, 0, payload)
                    self.assertEqual(db_used, 0, payload)
                    self.assertNotIn("内部异常", msg, payload)
                    self.assertNotIn("规划页数不足", msg, payload)
                    self.assertIn("任务次数已退回", msg, payload)
                elif expect_state == "SAFETY_BLOCKED":
                    self.assertEqual(img_posts, 0, payload)
                    self.assertEqual(db_used, 0, payload)
                    self.assertIn("安全", msg, payload)
                else:
                    self.assertEqual(img_posts, 1, payload)
                    self.assertEqual(db_used, 1, payload)
                    if expect_critic_texts:
                        self.assertIn(expect_critic_texts, critic_usr, payload)

        async def _go():
            base = {"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成描述"}
            for bad_val in (1, True, False, {"text": "夜航"}, [1], [True], [{"k": "v"}]):
                await _run_val({**base, "expected_visible_texts": bad_val}, expect_state="PLAN_INCOMPLETE")
            await _run_val({**base, "expected_visible_texts": "夜航"}, expect_state="PASS", expect_critic_texts='["夜航"]')
            await _run_val({**base, "expected_visible_texts": ""}, expect_state="PASS", expect_critic_texts="[]")
            await _run_val({**base, "expected_visible_texts": None}, expect_state="PASS", expect_critic_texts="[]")
            await _run_val({**base, "expected_visible_texts": ["夜航", "  "]}, expect_state="PASS", expect_critic_texts='["夜航"]')
            await _run_val({"safety_blocked": True, "safety_reason": "安全拦截", "final_image_prompt": "", "expected_visible_texts": 1}, expect_state="SAFETY_BLOCKED")

        asyncio.run(_go())

    def test_12_redcard3_monochrome_vs_color_semantics_and_legacy_compat(self) -> None:
        required_cond_clauses = (
            "已屏蔽无关的第三方预设色板",
            "若用户明确要求整幅黑白、无彩或灰度表现，严格保持整体无彩与明暗层次",
            "若黑白仅用于描述局部物体、背景区域或画中画/场景内道具，仅将其限制在对应对象或区域，不扩大到整幅画面",
            "若用户要求黑白基调配合局部留色或混合色彩，准确保留目标局部颜色",
            "若用户否定了黑白或要求彩色表现，严格尊重其彩色要求",
            "范围不确定时，不得擅自扩大或覆盖任何颜色限制",
        )

        async def _capture_planner_req(msg: str) -> tuple[str, str, int, int, int]:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_http = 0
                img_http = 0

                def _handler(idx, req):
                    nonlocal planner_http, img_http
                    if "chat/completions" in req["url"]:
                        msgs = (req["json"] or {}).get("messages") or []
                        sys_msg = str((msgs[0] if len(msgs) > 0 else {}).get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]})
                        planner_http += 1
                        return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成画面", "expected_visible_texts": []})}}]})
                    img_http += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", msg)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}), msg)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)
                chat_reqs = [r for r in recorded if "chat/completions" in r["url"]]
                msgs = chat_reqs[0]["json"]["messages"]
                return str(msgs[0]["content"]), str(msgs[1]["content"]), planner_http, img_http, _sqlite_attempts(tp / "state.db")

        async def _go():
            # 正向整幅黑白样本：改用统一条件式色彩保护，包含明确整幅无彩保护条件、不含武断反向断言、屏蔽预设色板并保留原话
            for pos_msg in (
                "生图 动漫 老街巷口两位朋友重逢，黑白水墨，不能带彩色",
                "生图 动漫 老街巷口两位朋友重逢，黑白水墨",
                "生图 雨后老城车站，黑白胶片摄影",
                "生图 动漫 少年站在操场看台，黑白漫画风",
                "生图 风格:黑白水墨 古镇雨巷",
            ):
                sp, up, p_calls, i_calls, db_used = await _capture_planner_req(pos_msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, pos_msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, pos_msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{pos_msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, pos_msg)
                if "风格:黑白水墨" in pos_msg:
                    self.assertIn("黑白水墨", sp, pos_msg)
                    self.assertIn("黑白水墨", up, pos_msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), pos_msg)

            # 反向否定黑白、局部彩色、局部物体花色：不得无条件强制全图黑白，亦不得武断断言不能黑白，全部交由大脑按完整语义判断
            for neg_msg in (
                "生图 一只黑白猫坐在红色沙发上，彩色照片",
                "生图 动漫 公园里的红气球和绿草地，不要黑白，整张图使用彩色",
                "生图 一只黑白猫，红色围巾，不要画成黑白照",
                "生图 动漫 黑白水墨画风，只有纸伞是朱红色",
                "生图 整幅画面为黑白摄影，仅保留少女手中的红玫瑰为彩色",
                "生图 一只黑白猫在窗台晒太阳",
                "生图 女孩在黑白琴键前弹钢琴，温暖阳光",
                "生图 穿黑白格子裙的女孩站在草坪上",
            ):
                sp, _, p_calls, i_calls, db_used = await _capture_planner_req(neg_msg)
                self.assertNotIn("用户原话明确要求黑白或无彩", sp, neg_msg)
                self.assertNotIn("严格保持无彩墨色", sp, neg_msg)
                self.assertNotIn("禁止擅自添加彩色色板", sp, neg_msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, neg_msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, neg_msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{neg_msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, neg_msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), neg_msg)

        asyncio.run(_go())

    def test_13_round3_r3_narrowed_monochrome_scope_and_paraphrases(self) -> None:
        from astrbot_plugin_image_studio.harness import _has_monochrome_related_cue

        required_cond_clauses = (
            "已屏蔽无关的第三方预设色板",
            "若用户明确要求整幅黑白、无彩或灰度表现，严格保持整体无彩与明暗层次",
            "若黑白仅用于描述局部物体、背景区域或画中画/场景内道具，仅将其限制在对应对象或区域，不扩大到整幅画面",
            "若用户要求黑白基调配合局部留色或混合色彩，准确保留目标局部颜色",
            "若用户否定了黑白或要求彩色表现，严格尊重其彩色要求",
            "范围不确定时，不得擅自扩大或覆盖任何颜色限制",
        )

        async def _capture_planner_req(msg: str) -> tuple[str, str, int, int, int]:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_http = 0
                img_http = 0

                def _handler(idx, req):
                    nonlocal planner_http, img_http
                    if "chat/completions" in req["url"]:
                        msgs = (req["json"] or {}).get("messages") or []
                        sys_msg = str((msgs[0] if len(msgs) > 0 else {}).get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            return _FakeHTTPResponse(
                                200,
                                {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"passed": True, "hard_fail_items": []})}}]},
                            )
                        planner_http += 1
                        return _FakeHTTPResponse(
                            200,
                            {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成画面", "expected_visible_texts": []})}}]},
                        )
                    img_http += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=True))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", msg)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}), msg)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)
                chat_reqs = [r for r in recorded if "chat/completions" in r["url"]]
                msgs = chat_reqs[0]["json"]["messages"]
                return str(msgs[0]["content"]), str(msgs[1]["content"]), planner_http, img_http, _sqlite_attempts(tp / "state.db")

        async def _go():
            # 1. 4 条原始失败用例：不得注入无条件全局无彩硬锁、不得武断禁止黑白、必须包含条件式保护并保留原话
            repro_fails = (
                ("生图 画面左边是黑白猫，右边是橘猫", "画面左边是黑白猫，右边是橘猫"),
                ("生图 桌上摆着一张黑白照片，旁边有一个红苹果和一根黄香蕉", "桌上摆着一张黑白照片，旁边有一个红苹果和一根黄香蕉"),
                ("生图 背景是黑白水墨，前景是一把红伞", "背景是黑白水墨，前景是一把红伞"),
                ("生图 一张黑白照片旁边放着一个红苹果", "一张黑白照片旁边放着一个红苹果"),
            )
            for msg, raw_body in repro_fails:
                sp, up, p_calls, i_calls, db_used = await _capture_planner_req(msg)
                self.assertNotIn("用户原话明确要求黑白或无彩", sp, msg)
                self.assertNotIn("严格保持无彩墨色", sp, msg)
                self.assertNotIn("禁止擅自添加彩色色板", sp, msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, msg)
                self.assertIn(raw_body, up, msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), msg)

            # 2. 语义相同、措辞不同的对照样本
            paraphrases = (
                "生图 画面左侧是黑白小猫，右侧是黄毛小狗",
                "生图 木桌上摊开几张黑白老照片，一旁放着一只陶瓷杯和一支钢笔",
                "生图 远处背景用黑白水墨渲染，近处前景是一把油纸伞",
                "生图 展厅白墙上挂着一幅黑白摄影作品，一位观众正驻足观看",
                "生图 黑白照片，旁边放着一只陶瓷杯和一颗青苹果",
                "生图 黑白水墨背景，前景是撑伞少女",
                "生图 窗外是黑白素描世界，室内桌上有刚煮好的咖啡",
                "生图 桌上摆着一张黑白照片，照片里不能带彩色，旁边有一个红苹果",
                "生图 风格:水彩 桌上摆着一张黑白照片和两只空杯子",
                "生图 整幅黑白摄影，仅保留少女手中的玫瑰",
                "生图 全图黑白水墨，除了纸伞以外都无彩",
                "生图 老城雨巷，别画成黑白水墨，保持自然色彩",
            )
            for msg in paraphrases:
                sp, _, p_calls, i_calls, db_used = await _capture_planner_req(msg)
                self.assertNotIn("用户原话明确要求黑白或无彩", sp, msg)
                self.assertNotIn("严格保持无彩墨色", sp, msg)
                self.assertNotIn("禁止擅自添加彩色色板", sp, msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), msg)
                if "风格:水彩" in msg:
                    self.assertIn("水彩", sp, msg)

            # 3. 真正全局黑白正向样本：统一包含条件式整幅无彩保护条款并屏蔽预设色板
            positives = (
                "生图 整幅画面为黑白摄影，雨后空荡站台",
                "生图 全图黑白水墨，雾中孤舟，不要任何彩色",
                "生图 古道老桥，黑白木刻版画",
                "生图 风格:黑白摄影 雾气笼罩的码头",
                "生图 动漫 老街青石板雨巷，黑白水墨",
            )
            for msg in positives:
                sp, _, p_calls, i_calls, db_used = await _capture_planner_req(msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), msg)

            # 4. 校验统一触发检测函数的业务边界（不再做强行二选一分类）
            self.assertFalse(_has_monochrome_related_cue("雨夜街角的橘猫"))
            self.assertTrue(_has_monochrome_related_cue("画面左边是黑白猫，右边是橘猫"))
            self.assertTrue(_has_monochrome_related_cue("桌上摆着一张黑白照片，旁边有一个红苹果和一根黄香蕉"))
            self.assertTrue(_has_monochrome_related_cue("背景是黑白水墨，前景是一把红伞"))
            self.assertTrue(_has_monochrome_related_cue("一张黑白照片旁边放着一个红苹果"))
            self.assertTrue(_has_monochrome_related_cue("桌上摆着一张黑白照片，照片里不能带彩色，旁边有一个红苹果"))
            self.assertTrue(_has_monochrome_related_cue("整幅黑白摄影，仅保留少女手中的玫瑰"))
            self.assertTrue(_has_monochrome_related_cue("全图黑白水墨，除了纸伞以外都无彩"))
            self.assertTrue(_has_monochrome_related_cue("老城雨巷，别画成黑白水墨，保持自然色彩"))
            self.assertTrue(_has_monochrome_related_cue("桌上摆着一张黑白照片和两只空杯子", explicit_style="水彩"))
            self.assertTrue(_has_monochrome_related_cue("古镇雨巷", explicit_style="黑白水墨"))
            self.assertTrue(_has_monochrome_related_cue("雨后空荡站台，整幅画面为黑白摄影"))
            self.assertTrue(_has_monochrome_related_cue("老街雨巷，水墨画风，不能带彩色"))

        asyncio.run(_go())

    def test_14_round4_r3_unified_conditional_palette_and_regressions(self) -> None:
        required_cond_clauses = (
            "已屏蔽无关的第三方预设色板",
            "若用户明确要求整幅黑白、无彩或灰度表现，严格保持整体无彩与明暗层次",
            "若黑白仅用于描述局部物体、背景区域或画中画/场景内道具，仅将其限制在对应对象或区域，不扩大到整幅画面",
            "若用户要求黑白基调配合局部留色或混合色彩，准确保留目标局部颜色",
            "若用户否定了黑白或要求彩色表现，严格尊重其彩色要求",
            "范围不确定时，不得擅自扩大或覆盖任何颜色限制",
        )

        async def _capture(msg: str, *, pilot_enabled: bool = True, critic_hard_fail: bool = False) -> tuple[str, str, int, int, int]:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                recorded: list[dict] = []
                planner_http = 0
                img_http = 0

                def _handler(idx, req):
                    nonlocal planner_http, img_http
                    if "chat/completions" in req["url"]:
                        msgs = (req["json"] or {}).get("messages") or []
                        sys_msg = str((msgs[0] if len(msgs) > 0 else {}).get("content") or "")
                        if "视觉成品回检门禁" in sys_msg:
                            verdict = (
                                {
                                    "passed": False,
                                    "hard_fail_items": [{"item": "局部疑点", "scope": "local", "fix": "调整"}],
                                    "retry_ops": {"replace": [], "append": ["修正局部疑点"]},
                                }
                                if critic_hard_fail
                                else {"passed": True, "hard_fail_items": []}
                            )
                            return _FakeHTTPResponse(200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(verdict, ensure_ascii=False)}}]})
                        planner_http += 1
                        return _FakeHTTPResponse(
                            200,
                            {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成画面", "expected_visible_texts": []})}}]},
                        )
                    img_http += 1
                    return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_creative_single_shot=pilot_enabled))
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", msg)
                self.assertTrue(ImageHarnessFilter().filter(ev, {}), msg)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await plugin.handle_image_harness(ev)
                chat_reqs = [r for r in recorded if "chat/completions" in r["url"]]
                msgs = chat_reqs[0]["json"]["messages"]
                return str(msgs[0]["content"]), str(msgs[1]["content"]), planner_http, img_http, _sqlite_attempts(tp / "state.db")

        async def _go():
            # 1. 本轮 7 条独立复核失败/退步案例：统一条件式保护、零武断断言、屏蔽预设色板、保留原话与显式风格
            round4_cases = (
                ("生图 动漫 黑白水墨画风，只有纸伞是朱红", "黑白水墨画风，只有纸伞是朱红", ""),
                ("生图 黑白水墨，前景是一把红伞", "黑白水墨，前景是一把红伞", ""),
                ("生图 风格:黑白水墨 远处的群山，只有纸伞用朱红", "远处的群山，只有纸伞用朱红", "黑白水墨"),
                ("生图 全图黑白，唯独纸伞用朱红", "全图黑白，唯独纸伞用朱红", ""),
                ("生图 黑白摄影，只有围巾是鲜红", "黑白摄影，只有围巾是鲜红", ""),
                ("生图 雨后老城，黑白摄影，只要黑白两色", "雨后老城，黑白摄影，只要黑白两色", ""),
                ("生图 雨后老城，整张只要黑白两色", "雨后老城，整张只要黑白两色", ""),
                # 额外边界：无“黑白”字但明确禁彩
                ("生图 动漫 老街雨巷，水墨画风，不能带彩色", "老街雨巷，水墨画风，不能带彩色", ""),
            )
            for msg, body, style_kw in round4_cases:
                sp, up, p_calls, i_calls, db_used = await _capture(msg)
                self.assertNotIn("用户原话明确要求黑白或无彩", sp, msg)
                self.assertNotIn("严格保持无彩墨色", sp, msg)
                self.assertNotIn("禁止擅自添加彩色色板", sp, msg)
                self.assertNotIn("用户同时涉及黑白与彩色描述", sp, msg)
                self.assertNotIn("严禁将画面强制压成全图黑白", sp, msg)
                for clause in required_cond_clauses:
                    self.assertIn(clause, sp, f"{msg} 缺少条件: {clause}")
                self.assertIn("已屏蔽无关的第三方预设色板", sp, msg)
                self.assertIn(body, up, msg)
                if style_kw:
                    self.assertIn(style_kw, sp, msg)
                    self.assertIn(style_kw, up, msg)
                self.assertEqual((p_calls, i_calls, db_used), (1, 1, 1), msg)

            # 2. 非黑白普通场景不触发黑白条件式色彩保护
            sp_n, up_n, p_n, i_n, db_n = await _capture("生图 一只在雨夜街角避雨的橘猫")
            self.assertNotIn("黑白/无彩条件式色彩保护", sp_n)
            self.assertIn("一只在雨夜街角避雨的橘猫", up_n)
            self.assertEqual((p_n, i_n, db_n), (1, 1, 1))

            # 3. 试点关闭：旧流程与硬错最多重画 1 次（总计 2 次提交）不受影响
            sp_off, _, p_off, i_off, db_off = await _capture(
                "生图 动漫 黑白水墨画风，只有纸伞是朱红",
                pilot_enabled=False,
                critic_hard_fail=True,
            )
            self.assertNotIn("你负责把用户的一句话变成一张值得保留的画", sp_off)
            self.assertNotIn("黑白/无彩条件式色彩保护", sp_off)
            self.assertEqual((p_off, i_off, db_off), (1, 2, 2))

        asyncio.run(_go())


if __name__ == "__main__":
    unittest.main(verbosity=2)
