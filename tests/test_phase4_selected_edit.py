"""第 4 阶段（4-A：已选作品续改与版本回退）专项离线验收测试。

严守零外网、零真实凭据、零线上目录污染：
所有测试均在临时目录中使用合成图像、假事件与 aiohttp.ClientSession HTTP 拦截完成。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PILImage
from pptx import Presentation

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

from astrbot.api.message_components import At, Image as AstrImage, Plain, Reply  # noqa: E402
from astrbot_plugin_image_studio.delivery import (  # noqa: E402
    DeliveryUnconfirmedError,
    TransportUnavailableError,
)
from astrbot_plugin_image_studio.followup import (  # noqa: E402
    EDIT_STATE_SIDECAR_FILE,
    MAX_EDIT_STATE_SIDECAR_BYTES,
    compute_file_sha256,
    format_version_list_text,
    load_edit_state_sidecar,
    load_resume_manifest,
    resolve_manifest_deliverable,
    resolve_manifest_source_asset,
    write_edit_state_sidecar,
    write_resume_manifest,
)
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import (  # noqa: E402
    HarnessRequest,
    ImageHarnessEngine,
    SELECTED_EDIT_HARD_FAIL_NOTICE,
    SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE,
    _prune_old_jobs,
)
from astrbot_plugin_image_studio.intent import parse_followup_intent  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.metrics import MetricsLogger  # noqa: E402
from astrbot_plugin_image_studio.planner_rules import compose_selected_edit_planner_prompt  # noqa: E402
from astrbot_plugin_image_studio.policy import PolicyConfig, SharedPolicyStore  # noqa: E402
from astrbot_plugin_image_studio.providers import (  # noqa: E402
    ImageProviderConfig,
    ProviderConfigError,
    UnifiedClientConfig,
    UnifiedModelClient,
    VLMProviderConfig,
    validate_edit_transport_request,
)

HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _png_bytes(color: tuple[int, int, int] = (40, 80, 140), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _rgba_markup_png_bytes(
    size: tuple[int, int] = (96, 64),
    *,
    opaque_fill: bool = False,
    all_empty: bool = False,
) -> bytes:
    if opaque_fill:
        im = PILImage.new("RGBA", size, (255, 0, 0, 255))
    elif all_empty:
        im = PILImage.new("RGBA", size, (0, 0, 0, 0))
    else:
        im = PILImage.new("RGBA", size, (0, 0, 0, 0))
        w, h = size
        cx, cy = w // 2, h // 2
        for x in range(max(0, cx - 4), min(w, cx + 4)):
            for y in range(max(0, cy - 2), min(h, cy + 2)):
                im.putpixel((x, y), (255, 0, 0, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
        sender_id: str = "u_owner",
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
        chain = getattr(m, "chain", None)
        if chain:
            for c in chain:
                if hasattr(c, "text"):
                    out.append(str(c.text))
        elif isinstance(m, str):
            out.append(m)
    return out


def _sent_media_paths(ev: _FakeEvent) -> list[Path]:
    from urllib.parse import unquote, urlparse
    out: list[Path] = []
    for m in ev.sent:
        for c in (getattr(m, "chain", None) or []):
            fp = getattr(c, "file", None) or getattr(c, "path", None)
            if isinstance(fp, str) and fp:
                if fp.startswith("file://"):
                    raw = unquote(urlparse(fp).path or "")
                    if os.name == "nt" and raw.startswith("/") and len(raw) >= 3 and raw[2] == ":":
                        raw = raw[1:]
                    out.append(Path(raw))
                else:
                    out.append(Path(fp))
    return out


def _plugin_cfg(tp: Path, **overrides) -> dict:
    cfg = {
        "enabled": True,
        "owner_only": False,
        "allowed_users": ["*"],
        "allowed_groups": ["*"],
        "user_cooldown_sec": 0,
        "enable_critic": True,
        "enable_v0_v1_compare": False,
        "enable_creative_single_shot": False,
        "enable_selected_edit": True,
        "shared_state_db": str(tp / "state.db"),
        "jobs_root": str(tp / "jobs"),
        "followup_ttl_sec": 1800,
    }
    cfg.update(overrides)
    return cfg


def _make_or_client(
    *,
    img_provider: str = "openrouter_images",
    img_model: str = "openai/gpt-image-2.6-sunburst",
) -> UnifiedModelClient:
    return UnifiedModelClient(
        UnifiedClientConfig(
            vlm=VLMProviderConfig(
                provider="openai_compat",
                api_key="sk-fake-vlm",
                api_base="https://openrouter.ai/api/v1",
                model="openai/gpt-6.2-sol",
                thinking_level="medium",
            ),
            image=ImageProviderConfig(
                provider=img_provider,
                api_key="sk-fake-img",
                api_base="https://openrouter.ai/api/v1" if img_provider == "openrouter_images" else "https://api.openai.com/v1",
                model=img_model,
                model_25="openai/gpt-image-2.5-sunburst" if img_provider == "openrouter_images" else "gpt-image-2.5-sunburst",
                model_26="openai/gpt-image-2.6-sunburst" if img_provider == "openrouter_images" else "gpt-image-2.6-sunburst",
            ),
        )
    )


def _write_marker(d: Path) -> None:
    (d / ".image_studio_job_owner.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin_id": "astrbot_image_studio",
                "job_id": d.name,
                "created_at": time.time(),
            }
        ),
        encoding="utf-8",
    )


def _daily_image_attempts(db_path: Path) -> int:
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT used_count FROM daily_usage WHERE scope_type='image_attempt' AND scope_id='all'"
        ).fetchone()
        return int(row[0]) if row else 0


class Phase4SelectedEditTests(unittest.TestCase):
    def test_01_switch_off_passthrough_and_legacy_unchanged(self) -> None:
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("enable_selected_edit", schema)
        self.assertIs(schema["enable_selected_edit"]["default"], False)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(), config=_plugin_cfg(tp, enable_selected_edit=False)
                )
                # 即使存在历史记录，开关关闭时新增口令也必须在 stop_event() 前放行
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u_owner",
                    job_id="job_1797000001_aa0001",
                    job_dir_name="job_1797000001_aa0001",
                    render_track="image_only",
                    ttl_sec=1800,
                )
                flt = ImageHarnessFilter()
                for msg in ("改这张 只修剑刃", "恢复上一版", "回退上一版", "选第1版", "切回第1版", "查看版本", "版本列表"):
                    ev = _FakeEvent("qq_official", msg)
                    self.assertTrue(flt.filter(ev, {}), msg)
                    await plugin.handle_image_harness(ev)
                    self.assertFalse(ev.stopped, f"开关关闭时不应拦截: {msg}")
                    self.assertEqual(ev.sent, [], f"开关关闭时不应回复: {msg}")

        asyncio.run(_run())

    def test_02_intent_parsing_and_false_positive_guards(self) -> None:
        # 正例
        p_es = parse_followup_intent("改这张 只修多余的剑刃，保留人物和机位")
        assert p_es is not None
        self.assertEqual(p_es.followup_action, "edit_selected")
        self.assertIsNone(p_es.image_channel)
        self.assertEqual(p_es.prompt, "只修多余的剑刃，保留人物和机位")

        p_es_ch = parse_followup_intent("改这张 2.5 2K 把剑尖分开")
        assert p_es_ch is not None
        self.assertEqual(p_es_ch.followup_action, "edit_selected")
        self.assertEqual(p_es_ch.image_channel, "2.5")
        self.assertEqual(p_es_ch.resolution, "2K")
        self.assertEqual(p_es_ch.prompt, "把剑尖分开")

        self.assertEqual(parse_followup_intent("恢复上一版").followup_action, "revert_prev")
        self.assertEqual(parse_followup_intent("回退上一版").followup_action, "revert_prev")
        self.assertEqual(parse_followup_intent("查看版本").followup_action, "list_versions")
        self.assertEqual(parse_followup_intent("版本列表").followup_action, "list_versions")

        for txt, expected_n in (("选第1版", 1), ("切回第2版", 2), ("恢复第 12 版", 12), ("选v3", 3), ("切回V4", 4)):
            p = parse_followup_intent(txt)
            assert p is not None, txt
            self.assertEqual(p.followup_action, "select_version", txt)
            self.assertEqual(p.version_target, expected_n, txt)

        # 既有口令保持不变
        self.assertEqual(parse_followup_intent("再来一张").followup_action, "regen")
        self.assertEqual(parse_followup_intent("续改 重画 更亮一点").followup_action, "regen")
        self.assertEqual(parse_followup_intent("换色 暖金").followup_action, "recolor")
        self.assertEqual(parse_followup_intent("改字 标题=新标题").followup_action, "edit_text")

        # 反例：裸发或自然聊天不误拦截
        for rejected in (
            "改这张",
            "改这张   ",
            "改这张 2.6",
            "改这张 2K",
            "今天选第1版还是第2版",
            "我觉得可以恢复上一版试试",
            "选第0版",
            "选第-1版",
            "切回第00版",
            "帮我查看版本一下",
            "改这张照片真的好看",
        ):
            self.assertIsNone(parse_followup_intent(rejected), f"不应误拦截: {rejected}")

        # 规划器 L2 不变量
        prompt_sys = compose_selected_edit_planner_prompt(
            has_extra_refs=True, palette_text="", optics_planner_note="", explicit_style_clause=""
        )
        self.assertIn("【内容安全检查】", prompt_sys)
        self.assertIn("第 2 张", prompt_sys)
        self.assertIsNone(HEX_RE.search(prompt_sys))

    def test_03_scope_isolation_and_ttl_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SharedPolicyStore(Path(tmp) / "state.db")
            v1 = store.record_work_version(
                scope_key="qq_official:g1:uA",
                job_id="j1",
                job_dir_name="job_1797000001_aa0001",
                render_track="image_only",
                action_kind="generate",
                new_chain=True,
                ttl_sec=1800,
                now=1000.0,
            )
            self.assertEqual(v1["version_no"], 1)
            self.assertIsNotNone(store.get_active_work_version("qq_official:g1:uA", now=1500.0))
            # 跨用户、跨群、跨平台全隔离
            self.assertIsNone(store.get_active_work_version("qq_official:g1:uB", now=1500.0))
            self.assertIsNone(store.get_active_work_version("qq_official:g2:uA", now=1500.0))
            self.assertIsNone(store.get_active_work_version("qq_official:dm:uA", now=1500.0))
            self.assertIsNone(store.get_active_work_version("weixin_oc:g1:uA", now=1500.0))
            # TTL 过期
            self.assertIsNone(store.get_active_work_version("qq_official:g1:uA", now=2801.0))

    def test_04_regen_vs_edit_selected_lossless_png_and_single_shot_cap(self) -> None:
        v1_raw_png = _png_bytes(color=(12, 34, 56), size=(96, 64))
        v2_raw_png = _png_bytes(color=(90, 120, 150), size=(96, 64))
        v3_regen_png = _png_bytes(color=(200, 100, 40), size=(96, 64))
        v4_extra_edit_png = _png_bytes(color=(40, 200, 110), size=(96, 64))
        ext_mark_png = _png_bytes(color=(255, 0, 0), size=(32, 32))

        recorded: list[dict] = []
        state = {"img_idx": 0, "critic_fail": False}
        outs = [v1_raw_png, v2_raw_png, v3_regen_png, v4_extra_edit_png]

        def _handler(idx: int, req: dict):
            url = req["url"]
            body = req["json"] or {}
            if url.endswith("/chat/completions"):
                sys_p = body["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    if state["critic_fail"]:
                        return _FakeHTTPResponse(
                            200,
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "content": json.dumps(
                                                {
                                                    "passed": False,
                                                    "hard_fail_items": [
                                                        {"item": "剑尖仍略近", "scope": "local", "fix": "略拉开间距"}
                                                    ],
                                                    "retry_ops": {"replace": [], "append": ["拉开间距"]},
                                                },
                                                ensure_ascii=False,
                                            )
                                        },
                                        "finish_reason": "stop",
                                    }
                                ]
                            },
                        )
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
                if "已选作品定点局部续改" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": json.dumps(
                                            {
                                                "safety_blocked": False,
                                                "safety_reason": "",
                                                "keep_anchors": ["人物五官", "天台机位"],
                                                "edit_scope_summary": "仅分离双剑刃",
                                                "final_image_prompt": "基于第1张原图仅把双剑分开呈独立交叉夹角，其余不变",
                                                "expected_visible_texts": [],
                                            },
                                            ensure_ascii=False,
                                        )
                                    },
                                    "finish_reason": "stop",
                                }
                            ]
                        },
                    )
                return _FakeHTTPResponse(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "safety_blocked": False,
                                            "safety_reason": "",
                                            "final_image_prompt": "雨夜天台两名剑客交锋，16:9，画面无字",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                raw_out = outs[state["img_idx"]]
                state["img_idx"] += 1
                return _FakeHTTPResponse(
                    200,
                    {
                        "data": [
                            {
                                "b64_json": base64.b64encode(raw_out).decode("ascii"),
                                "media_type": "image/png",
                                "image_edit_details": [
                                    {
                                        "type": "image_edit.encrypted",
                                        "format": "openai-images-v1",
                                        "data": f"enc_tok_{state['img_idx']}",
                                    }
                                ],
                            }
                        ]
                    },
                )
            raise AssertionError(f"意外 URL: {url}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                mark_file = tp / "mark.png"
                mark_file.write_bytes(ext_mark_png)

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp))
                plugin._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()

                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    # 1. 新生图 v1（含 edit_state 落盘校验）
                    ev1 = _FakeEvent("qq_official", "生图 16:9 雨夜天台双剑交锋")
                    self.assertTrue(flt.filter(ev1, {}))
                    await plugin.handle_image_harness(ev1)
                    img_reqs_1 = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_reqs_1), 1)
                    self.assertNotIn("input_references", img_reqs_1[0]["json"])
                    v1_info = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v1_info is not None
                    self.assertEqual(v1_info["version_no"], 1)
                    v1_dir = tp / "jobs" / v1_info["job_dir_name"]
                    _, mf1 = load_resume_manifest(tp / "jobs", v1_info["job_dir_name"])
                    self.assertEqual(mf1["schema_version"], 2)
                    self.assertEqual(mf1["source_asset"]["sha256"], _sha(v1_raw_png))
                    self.assertEqual(mf1["source_asset"]["provider"], "openrouter_images")
                    self.assertIsNone(mf1["source_asset"]["edit_state"], "edit_state 不得内联写入 manifest")
                    self.assertEqual(mf1["source_asset"]["edit_state_file"], "", "默认 stateful 未开放时不得写侧车")
                    self.assertEqual(mf1["source_asset"]["edit_state_bytes"], 0)
                    self.assertNotIn("edit_state_file", mf1["files"])
                    self.assertFalse((v1_dir / EDIT_STATE_SIDECAR_FILE).exists())
                    self.assertLess((v1_dir / "resume_manifest.json").stat().st_size, 8192)
                    src1 = resolve_manifest_source_asset(v1_dir, mf1)
                    assert src1 is not None
                    self.assertIsNone(src1["edit_state"])
                    self.assertEqual(src1["edit_state_file"], "")
                    self.assertTrue(mf1["source_asset"]["is_original_provider_output"])

                    # 2. 改这张 v2（开启 critic_fail 模拟硬错：硬封顶只提交 1 次画师 + 原样无损 PNG 字节一致）
                    state["critic_fail"] = True
                    ev2 = _FakeEvent("qq_official", "改这张 只修多余的剑刃")
                    self.assertTrue(flt.filter(ev2, {}))
                    await plugin.handle_image_harness(ev2)
                    img_reqs_2 = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_reqs_2), 2, "主动编辑即使质检硬错也最多提交 1 次画师")
                    refs2 = img_reqs_2[1]["json"]["input_references"]
                    self.assertEqual(len(refs2), 1)
                    uri0 = refs2[0]["image_url"]["url"]
                    self.assertTrue(uri0.startswith("data:image/png;base64,"), "自有原图不得重压为 JPEG")
                    sent_bytes_0 = base64.b64decode(uri0.split(",", 1)[1])
                    self.assertEqual(_sha(sent_bytes_0), _sha(v1_raw_png), "无损 PNG 透传必须与原图 SHA-256 严格一致")
                    self.assertIn(SELECTED_EDIT_HARD_FAIL_NOTICE, "\n".join(_sent_texts(ev2)))
                    self.assertEqual(_daily_image_attempts(tp / "state.db"), 2)

                    # 3. 再来一张 v3（同题重抽：请求体绝不含上一张成图！）
                    state["critic_fail"] = False
                    ev3 = _FakeEvent("qq_official", "再来一张")
                    self.assertTrue(flt.filter(ev3, {}))
                    await plugin.handle_image_harness(ev3)
                    img_reqs_3 = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_reqs_3), 3)
                    self.assertNotIn("input_references", img_reqs_3[2]["json"], "再来一张不得把上一张成图作为底图")

                    # 4. 改这张 附带外部圈注图（第 1 张无损 PNG，第 2 张走外部清洗）
                    ev4 = _FakeEvent(
                        "qq_official",
                        "改这张 按红圈修剑尖",
                        messages=[AstrImage.fromFileSystem(str(mark_file)), Plain("改这张 按红圈修剑尖")],
                    )
                    self.assertTrue(flt.filter(ev4, {}))
                    await plugin.handle_image_harness(ev4)
                    img_reqs_4 = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_reqs_4), 4)
                    refs4 = img_reqs_4[3]["json"]["input_references"]
                    self.assertEqual(len(refs4), 2)
                    u_base = refs4[0]["image_url"]["url"]
                    u_extra = refs4[1]["image_url"]["url"]
                    self.assertTrue(u_base.startswith("data:image/png;base64,"))
                    self.assertEqual(_sha(base64.b64decode(u_base.split(",", 1)[1])), _sha(v3_regen_png))
                    self.assertTrue(u_extra.startswith("data:image/jpeg;base64,"), "外部附带图仍应经过安全重编码清洗")

        asyncio.run(_run())

    def test_05_version_branching_revert_select_list_zero_cost(self) -> None:
        raws = {
            "v1": _png_bytes((10, 20, 30)),
            "v2": _png_bytes((40, 50, 60)),
            "v3": _png_bytes((70, 80, 90)),
        }
        calls = {"vlm": 0, "img": 0, "seq": 0}
        seq_bytes = [raws["v1"], raws["v2"], raws["v3"]]

        class _SeqClient:
            config = SimpleNamespace(
                image=SimpleNamespace(provider="openrouter_images", model="openai/gpt-image-2.6-sunburst"),
                image_model="openai/gpt-image-2.6-sunburst",
            )
            def resolve_image_model(self, channel=None, *, for_gif=False): return "openai/gpt-image-2.6-sunburst"
            def min_image_timeout_sec(self): return 1.0
            async def generate_json(self, **kw):
                calls["vlm"] += 1
                sys_p = str(kw.get("system_prompt") or "")
                if "视觉成品回检门禁" in sys_p:
                    return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                return JsonGenResult(
                    data={"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成图描述", "expected_visible_texts": []},
                    elapsed_sec=0.01, model="m", usage={},
                )
            async def generate_image(self, **kw):
                calls["img"] += 1
                b = seq_bytes[calls["seq"]]
                calls["seq"] += 1
                return ImageGenResult(image_bytes=b, mime_type="image/png", elapsed_sec=0.01, model="openai/gpt-image-2.6-sunburst", usage={})

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp))
                plugin._engine = ImageHarnessEngine(client=_SeqClient(), jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()

                # v1 生成 -> v2 改这张
                for text in ("生图 一只橘猫", "改这张 换暖灯光"):
                    ev = _FakeEvent("qq_official", text)
                    self.assertTrue(flt.filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                self.assertEqual(calls["img"], 2)

                # 恢复上一版 -> 回到 v1（0 VLM / 0 画师 / 0 生图配额）
                vlm_b, img_b, att_b = calls["vlm"], calls["img"], _daily_image_attempts(tp / "state.db")
                ev_r1 = _FakeEvent("qq_official", "恢复上一版")
                self.assertTrue(flt.filter(ev_r1, {}))
                await plugin.handle_image_harness(ev_r1)
                self.assertEqual((calls["vlm"], calls["img"], _daily_image_attempts(tp / "state.db")), (vlm_b, img_b, att_b))
                self.assertEqual(_sha(_sent_media_paths(ev_r1)[0].read_bytes()), _sha(raws["v1"]))

                # 已是第 1 版再恢复上一版 -> 提示无更早版本
                ev_r0 = _FakeEvent("qq_official", "回退上一版")
                self.assertTrue(flt.filter(ev_r0, {}))
                await plugin.handle_image_harness(ev_r0)
                self.assertIn("第 1 版", "\n".join(_sent_texts(ev_r0)))

                # 从 v1 分支继续改这张 -> 产出 v3（parent=1，绝不覆写 v2）
                ev_b3 = _FakeEvent("qq_official", "改这张 改冷色调")
                self.assertTrue(flt.filter(ev_b3, {}))
                await plugin.handle_image_harness(ev_b3)
                chain = plugin.policy_store.list_work_versions("qq_official:dm:u_owner")
                assert chain is not None
                self.assertEqual([v["version_no"] for v in chain["versions"]], [1, 2, 3])
                self.assertEqual(chain["versions"][2]["parent_version_no"], 1)

                # 在 v3 恢复上一版 -> 按 parent 回到 v1 而非 v2
                vlm_b, img_b, att_b = calls["vlm"], calls["img"], _daily_image_attempts(tp / "state.db")
                ev_r3 = _FakeEvent("qq_official", "恢复上一版")
                self.assertTrue(flt.filter(ev_r3, {}))
                await plugin.handle_image_harness(ev_r3)
                self.assertEqual((calls["vlm"], calls["img"], _daily_image_attempts(tp / "state.db")), (vlm_b, img_b, att_b))
                self.assertEqual(_sha(_sent_media_paths(ev_r3)[0].read_bytes()), _sha(raws["v1"]))

                # 选第 2 版 -> 0 费用重发 v2
                ev_s2 = _FakeEvent("qq_official", "选第2版")
                self.assertTrue(flt.filter(ev_s2, {}))
                await plugin.handle_image_harness(ev_s2)
                self.assertEqual((calls["vlm"], calls["img"], _daily_image_attempts(tp / "state.db")), (vlm_b, img_b, att_b))
                self.assertEqual(_sha(_sent_media_paths(ev_s2)[0].read_bytes()), _sha(raws["v2"]))

                # 越界选版 -> 明确提示且指针不变
                ev_s9 = _FakeEvent("qq_official", "切回第9版")
                self.assertTrue(flt.filter(ev_s9, {}))
                await plugin.handle_image_harness(ev_s9)
                self.assertIn("未找到第 9 版", "\n".join(_sent_texts(ev_s9)))
                self.assertEqual(plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")["version_no"], 2)

                # 查看版本 -> 0 费用且无本机路径泄露
                ev_lv = _FakeEvent("qq_official", "查看版本")
                self.assertTrue(flt.filter(ev_lv, {}))
                await plugin.handle_image_harness(ev_lv)
                txt_lv = "\n".join(_sent_texts(ev_lv))
                self.assertIn("第 1 版", txt_lv)
                self.assertIn("第 2 版", txt_lv)
                self.assertIn("第 3 版", txt_lv)
                self.assertIn("← 当前已选", txt_lv)
                self.assertNotIn(str(tp), txt_lv)

        asyncio.run(_run())

    def test_06_poster_ppt_gif_boundaries_and_pptx_version_revert(self) -> None:
        calls = {"vlm": 0, "img": 0}

        class _MixedClient:
            config = SimpleNamespace(
                image=SimpleNamespace(provider="openrouter_images", model="openai/gpt-image-2.6-sunburst"),
                image_model="openai/gpt-image-2.6-sunburst",
            )
            def resolve_image_model(self, channel=None, *, for_gif=False): return "openai/gpt-image-2.6-sunburst"
            def min_image_timeout_sec(self): return 1.0
            async def generate_json(self, **kw):
                calls["vlm"] += 1
                sys_p = str(kw.get("system_prompt") or "")
                if "视觉成品回检门禁" in sys_p:
                    return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                if "可编辑海报 .pptx 模式" in sys_p:
                    return JsonGenResult(
                        data={"safety_blocked": False, "bg_image_prompt": "展馆", "poster_spec": {"title": "初版海报", "subtitle": "周末见"}},
                        elapsed_sec=0.01, model="m", usage={},
                    )
                return JsonGenResult(
                    data={"safety_blocked": False, "final_image_prompt": "ok", "expected_visible_texts": []},
                    elapsed_sec=0.01, model="m", usage={},
                )
            async def generate_image(self, **kw):
                calls["img"] += 1
                return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="m", usage={})

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp))
                plugin._engine = ImageHarnessEngine(client=_MixedClient(), jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()

                # 可编辑海报：生成 -> 改字 -> 换色 -> 改这张(前置拒绝 0 锁/0 接话/0 费用) -> 恢复上一版(还原 v2 .pptx)
                ev_p = _FakeEvent("qq_official", "生图 展演海报 可编辑")
                self.assertTrue(flt.filter(ev_p, {}))
                await plugin.handle_image_harness(ev_p)

                ev_t = _FakeEvent("qq_official", "改字 标题=新版秋展")
                self.assertTrue(flt.filter(ev_t, {}))
                await plugin.handle_image_harness(ev_t)

                ev_c = _FakeEvent("qq_official", "换色 暖金")
                self.assertTrue(flt.filter(ev_c, {}))
                await plugin.handle_image_harness(ev_c)

                vlm_b, img_b = calls["vlm"], calls["img"]
                ev_bad = _FakeEvent("qq_official", "改这张 修一下背景")
                self.assertTrue(flt.filter(ev_bad, {}))
                await plugin.handle_image_harness(ev_bad)
                self.assertEqual((calls["vlm"], calls["img"]), (vlm_b, img_b))
                self.assertIn("改字", "\n".join(_sent_texts(ev_bad)))

                ev_rev = _FakeEvent("qq_official", "恢复上一版")
                self.assertTrue(flt.filter(ev_rev, {}))
                await plugin.handle_image_harness(ev_rev)
                self.assertEqual((calls["vlm"], calls["img"]), (vlm_b, img_b))
                pptx_paths = _sent_media_paths(ev_rev)
                self.assertEqual(len(pptx_paths), 1)
                prs = Presentation(str(pptx_paths[0]))
                all_txt = "\n".join(s.text_frame.text for s in prs.slides[0].shapes if s.has_text_frame)
                self.assertIn("新版秋展", all_txt)

                # GIF 作品：发「改这张」前置拒绝
                gif_dir = tp / "jobs" / "job_1797000099_gif001"
                gif_dir.mkdir(parents=True)
                (gif_dir / "final.gif").write_bytes(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;")
                write_resume_manifest(gif_dir, {"job_id": gif_dir.name, "render_track": "gif", "files": {"final_image_file": "final.gif"}})
                plugin.policy_store.record_work_version(
                    scope_key="qq_official:dm:u_owner", job_id=gif_dir.name, job_dir_name=gif_dir.name,
                    render_track="gif", action_kind="gif", new_chain=True,
                )
                ev_gif_bad = _FakeEvent("qq_official", "改这张 让猫眨眼快一点")
                self.assertTrue(flt.filter(ev_gif_bad, {}))
                await plugin.handle_image_harness(ev_gif_bad)
                self.assertEqual((calls["vlm"], calls["img"]), (vlm_b, img_b))
                self.assertIn("GIF", "\n".join(_sent_texts(ev_gif_bad)))

        asyncio.run(_run())

    def test_07_plan_incomplete_safety_and_delivery_error_guards(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                base_dir = jobs / "job_1797000010_base01"
                base_dir.mkdir(parents=True)
                base_png = _png_bytes((100, 110, 120))
                (base_dir / "final.png").write_bytes(base_png)
                write_resume_manifest(
                    base_dir,
                    {
                        "schema_version": 2,
                        "job_id": base_dir.name,
                        "render_track": "image_only",
                        "domain": "general",
                        "aspect_ratio": "1:1",
                        "resolution": "1K",
                        "original_prompt": "测试",
                        "request": {"kind": "generate", "mode": "generate"},
                        "source_asset": {
                            "file": "final.png",
                            "sha256": _sha(base_png),
                            "mime_type": "image/png",
                            "provider": "openrouter_images",
                            "model": "openai/gpt-image-2.6-sunburst",
                            "is_original_provider_output": True,
                            "edit_state": None,
                        },
                        "files": {"final_image_file": "final.png"},
                    },
                )

                mode = {"plan": "bad_missing_safety", "img_calls": 0}

                class _GuardClient:
                    config = SimpleNamespace(
                        image=SimpleNamespace(provider="openrouter_images", model="openai/gpt-image-2.6-sunburst"),
                        image_model="openai/gpt-image-2.6-sunburst",
                    )
                    def resolve_image_model(self, channel=None, *, for_gif=False): return "openai/gpt-image-2.6-sunburst"
                    def min_image_timeout_sec(self): return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        if mode["plan"] == "bad_missing_safety":
                            return JsonGenResult(data={"final_image_prompt": "缺安全字段"}, elapsed_sec=0.01, model="m", usage={})
                        if mode["plan"] == "bad_empty_prompt":
                            return JsonGenResult(data={"safety_blocked": False, "final_image_prompt": "   "}, elapsed_sec=0.01, model="m", usage={})
                        if mode["plan"] == "safety_block":
                            return JsonGenResult(data={"safety_blocked": True, "safety_reason": "安全拦截测试"}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合法局部改图", "expected_visible_texts": []},
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        mode["img_calls"] += 1
                        return ImageGenResult(image_bytes=_png_bytes((220, 220, 220)), mime_type="image/png", elapsed_sec=0.01, model="m", usage={})

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp))
                plugin._engine = ImageHarnessEngine(client=_GuardClient(), jobs_root=jobs)
                plugin.policy_store.record_work_version(
                    scope_key="qq_official:dm:u_owner", job_id=base_dir.name, job_dir_name=base_dir.name,
                    render_track="image_only", action_kind="generate", new_chain=True,
                )
                flt = ImageHarnessFilter()

                for bad_kind in ("bad_missing_safety", "bad_empty_prompt"):
                    mode["plan"] = bad_kind
                    ev = _FakeEvent("qq_official", "改这张 改颜色")
                    self.assertTrue(flt.filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                    self.assertEqual(mode["img_calls"], 0, bad_kind)
                    self.assertIn(SELECTED_EDIT_PLAN_INCOMPLETE_NOTICE, "\n".join(_sent_texts(ev)))
                    self.assertEqual(plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")["version_no"], 1)

                mode["plan"] = "safety_block"
                ev_sb = _FakeEvent("qq_official", "改这张 测试拦截")
                self.assertTrue(flt.filter(ev_sb, {}))
                await plugin.handle_image_harness(ev_sb)
                self.assertEqual(mode["img_calls"], 0)
                self.assertIn("安全拦截测试", "\n".join(_sent_texts(ev_sb)))
                self.assertEqual(plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")["version_no"], 1)

                # TransportUnavailableError 不推进版本指针
                mode["plan"] = "ok"
                with patch("astrbot_plugin_image_studio.main.send_final_image", side_effect=TransportUnavailableError("未提交")):
                    ev_tu = _FakeEvent("qq_official", "改这张 通道未就绪")
                    self.assertTrue(flt.filter(ev_tu, {}))
                    await plugin.handle_image_harness(ev_tu)
                self.assertEqual(plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")["version_no"], 1)

                # DeliveryUnconfirmedError 推进指针且不重发
                with patch("astrbot_plugin_image_studio.main.send_final_image", side_effect=DeliveryUnconfirmedError("回执不明")):
                    ev_du = _FakeEvent("qq_official", "改这张 回执不明")
                    self.assertTrue(flt.filter(ev_du, {}))
                    await plugin.handle_image_harness(ev_du)
                self.assertEqual(plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")["version_no"], 2)

        asyncio.run(_run())

    def test_08_prune_protects_active_version_chain_and_r6_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            jobs = tp / "jobs"
            jobs.mkdir()
            old_ts = time.time() - 10 * 86400

            d_prot = jobs / "job_1797000001_aa0001"
            d_drop = jobs / "job_1797000002_aa0002"
            d_keep_new = jobs / "job_1797000003_aa0003"
            d_unowned = jobs / "job_1797000004_aa0004"
            for d in (d_prot, d_drop, d_keep_new, d_unowned):
                d.mkdir()
            for d in (d_prot, d_drop, d_keep_new):
                _write_marker(d)
            os.utime(d_prot, (old_ts, old_ts))
            os.utime(d_drop, (old_ts, old_ts))
            os.utime(d_unowned, (old_ts, old_ts))

            store = SharedPolicyStore(tp / "state.db")
            store.record_work_version(
                scope_key="qq:dm:u1", job_id=d_prot.name, job_dir_name=d_prot.name,
                render_track="image_only", action_kind="generate", new_chain=True, ttl_sec=1800,
            )
            store.record_work_version(
                scope_key="qq:dm:u1", job_id=d_keep_new.name, job_dir_name=d_keep_new.name,
                render_track="image_only", action_kind="edit_selected", new_chain=False, ttl_sec=1800,
            )
            prot = store.get_protected_job_dir_names()
            self.assertIn(d_prot.name, prot)
            self.assertIn(d_keep_new.name, prot)

            _prune_old_jobs(jobs, max_age_days=7, max_dirs=1, min_protect_sec=3600, protected_dir_names=prot)
            self.assertTrue(d_prot.exists(), "活跃版本链历史目录必须受保护不被淘汰")
            self.assertTrue(d_keep_new.exists())
            self.assertFalse(d_drop.exists(), "未受保护的过期自有目录应正常清理")
            self.assertTrue(d_unowned.exists(), "R6 红线：无归属标记目录绝不误删")

    def test_09_advanced_edit_boundaries_and_phase45_manifest_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            orig_png = tp / "orig.png"
            orig_bytes = _png_bytes((33, 66, 99))
            orig_png.write_bytes(orig_bytes)
            recompressed_jpg = tp / "recomp.jpg"
            PILImage.open(orig_png).save(recompressed_jpg, format="JPEG", quality=90)
            extra_ref = tp / "extra.png"
            extra_ref.write_bytes(_png_bytes((10, 20, 30)))

            meta_ok = {
                "is_original_provider_output": True,
                "provider": "openrouter_images",
                "model": "openai/gpt-image-2.6-sunburst",
                "sha256": _sha(orig_bytes),
                "edit_state": {"tok": "abc"},
            }

            # 1. stateful 与 markup/mask/额外图互斥拒绝
            with self.assertRaises(ProviderConfigError):
                validate_edit_transport_request(
                    provider="openrouter_images", model="openai/gpt-image-2.6-sunburst",
                    edit_transport_mode="stateful", reference_images=[orig_png], markup_spec={"a": 1},
                    source_asset_meta=meta_ok, enabled_advanced_modes={"stateful"},
                )
            with self.assertRaises(ProviderConfigError):
                validate_edit_transport_request(
                    provider="openrouter_images", model="openai/gpt-image-2.6-sunburst",
                    edit_transport_mode="stateful", reference_images=[orig_png, extra_ref],
                    source_asset_meta=meta_ok, enabled_advanced_modes={"stateful"},
                )

            # 2. stateful 拒绝重压 JPEG（SHA-256 不匹配）与跨模型
            with self.assertRaises(ProviderConfigError):
                validate_edit_transport_request(
                    provider="openrouter_images", model="openai/gpt-image-2.6-sunburst",
                    edit_transport_mode="stateful", reference_images=[recompressed_jpg],
                    source_asset_meta=meta_ok, enabled_advanced_modes={"stateful"},
                )
            with self.assertRaises(ProviderConfigError):
                validate_edit_transport_request(
                    provider="openrouter_images", model="openai/gpt-image-2.5-sunburst",
                    edit_transport_mode="stateful", reference_images=[orig_png],
                    source_asset_meta=meta_ok, enabled_advanced_modes={"stateful"},
                )

            # 3. 4-A 默认拒绝 stateful 与 markup（0 HTTP）
            recorded: list[dict] = []
            client = _make_or_client()

            async def _call_adv() -> None:
                with patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(lambda i, r: _FakeHTTPResponse(200, {}), recorded),
                ):
                    with self.assertRaises(ProviderConfigError):
                        await client.generate_image(
                            prompt="x", reference_images=[orig_png],
                            edit_transport_mode="stateful", source_asset_meta=meta_ok,
                        )
                    with self.assertRaises(ProviderConfigError):
                        await client.generate_image(
                            prompt="x", reference_images=[orig_png],
                            edit_transport_mode="markup", markup_spec={"boxes": []},
                        )

            asyncio.run(_call_adv())
            self.assertEqual(recorded, [], "未开放的高级编辑模式必须 0 HTTP 直接拒绝")

            # 4. 第 4.5 阶段 manifest 契约（含 extension_meta 预留与版本列表格式化）
            jdir = tp / "jobs" / "job_1797000050_p45001"
            jdir.mkdir(parents=True)
            (jdir / "final.png").write_bytes(orig_bytes)
            write_resume_manifest(
                jdir,
                {
                    "schema_version": 2,
                    "job_id": jdir.name,
                    "render_track": "image_only",
                    "source_asset": {
                        "file": "final.png",
                        "sha256": _sha(orig_bytes),
                        "mime_type": "image/png",
                        "provider": "openrouter_images",
                        "model": "openai/gpt-image-2.6-sunburst",
                        "is_original_provider_output": True,
                        "edit_state": {"tok": "abc"},
                    },
                    "extension_meta": {"motion_fx": {"effect": "snow", "intensity": 0.4, "seed": 42}},
                    "files": {"final_image_file": "final.png"},
                },
            )
            loaded = load_resume_manifest(tp / "jobs", jdir.name)
            assert loaded is not None
            src = resolve_manifest_source_asset(loaded[0], loaded[1])
            assert src is not None
            self.assertEqual(src["edit_state"], {"tok": "abc"})
            self.assertEqual(loaded[1]["extension_meta"]["motion_fx"]["seed"], 42)
            deliv_p, deliv_k, _ = resolve_manifest_deliverable(loaded[0], loaded[1])
            self.assertEqual(deliv_k, "image")
            self.assertEqual(deliv_p, (jdir / "final.png").resolve())
            txt = format_version_list_text(
                {
                    "active_version_no": 1,
                    "versions": [{"version_no": 1, "action_kind": "generate", "parent_version_no": 0, "summary": "白猫"}],
                }
            )
            self.assertIn("第 1 版", txt)
            self.assertIn("新生成", txt)

    def test_10_edit_state_sidecar_safety_and_legacy_inline_compat(self) -> None:
        huge_token = "A" * 2_000_000
        big_state = [{"type": "image_edit.encrypted", "format": "openai-images-v1", "data": huge_token}]
        raw_out = _png_bytes((22, 44, 88), size=(96, 64))
        recorded: list[dict] = []

        def _handler(idx: int, req: dict):
            if req["url"].endswith("/chat/completions"):
                sys_p = (req["json"] or {})["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
                return _FakeHTTPResponse(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "safety_blocked": False,
                                            "safety_reason": "",
                                            "final_image_prompt": "一只蓝眼睛白猫，无文字",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
            if req["url"].endswith("/images"):
                return _FakeHTTPResponse(
                    200,
                    {
                        "data": [
                            {
                                "b64_json": base64.b64encode(raw_out).decode("ascii"),
                                "media_type": "image/png",
                                "image_edit_details": big_state,
                            }
                        ]
                    },
                )
            raise AssertionError(f"意外 URL: {req['url']}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    # 1. 默认 stateful 未开放：即使上游返回 2MB edit_state 也不写侧车文件且 manifest 精简
                    res_off = await engine.run(
                        HarnessRequest(
                            prompt="一只蓝眼睛白猫",
                            mode="generate",
                            aspect_ratio="3:2",
                            resolution="1K",
                            enable_critic=False,
                        )
                    )
                self.assertFalse((res_off.job_dir / EDIT_STATE_SIDECAR_FILE).exists())
                self.assertLess((res_off.job_dir / "resume_manifest.json").stat().st_size, 4096)
                _, mf_off = load_resume_manifest(jobs, res_off.job_dir.name)
                self.assertIsNone(mf_off["source_asset"]["edit_state"])
                self.assertEqual(mf_off["source_asset"]["edit_state_file"], "")
                self.assertEqual(mf_off["source_asset"]["edit_state_bytes"], 0)

                # 2. 显式模拟开放 stateful 后：2MB edit_state 落盘侧车并保持安全边界
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ), patch(
                    "astrbot_plugin_image_studio.harness.ENABLED_ADVANCED_EDIT_MODES",
                    frozenset({"stateful"}),
                ):
                    res = await engine.run(
                        HarnessRequest(
                            prompt="一只蓝眼睛白猫",
                            mode="generate",
                            aspect_ratio="3:2",
                            resolution="1K",
                            enable_critic=False,
                        )
                    )
                mf_path = res.job_dir / "resume_manifest.json"
                sidecar_path = res.job_dir / EDIT_STATE_SIDECAR_FILE
                self.assertTrue(sidecar_path.is_file())
                self.assertGreater(sidecar_path.stat().st_size, 1_900_000)
                self.assertLess(mf_path.stat().st_size, 4096, "resume_manifest.json 必须保持精简")
                _, mf = load_resume_manifest(jobs, res.job_dir.name)
                self.assertIsNone(mf["source_asset"]["edit_state"])
                src = resolve_manifest_source_asset(res.job_dir, mf)
                assert src is not None
                self.assertEqual(src["edit_state"], big_state)

                # 路径穿越防护（写入与读取均须拒绝）
                (tp / "outside.json").write_text(json.dumps({"leak": 1}), encoding="utf-8")
                self.assertIsNone(write_edit_state_sidecar(res.job_dir, {"a": 1}, "../escape.json"))
                self.assertIsNone(write_edit_state_sidecar(res.job_dir, {"a": 1}, "sub/edit_state.json"))
                self.assertIsNone(load_edit_state_sidecar(res.job_dir, "../outside.json"))
                self.assertIsNone(load_edit_state_sidecar(res.job_dir, "sub/edit_state.json"))
                # resolve() 前置 symlink 拦截验证
                orig_is_symlink = Path.is_symlink

                def _fake_is_symlink(self_p: Path) -> bool:
                    if self_p.name == EDIT_STATE_SIDECAR_FILE and self_p.parent == res.job_dir.resolve():
                        return True
                    return orig_is_symlink(self_p)

                with patch.object(Path, "is_symlink", _fake_is_symlink):
                    self.assertIsNone(load_edit_state_sidecar(res.job_dir, EDIT_STATE_SIDECAR_FILE))
                mf_evil = json.loads(json.dumps(mf))
                mf_evil["source_asset"]["edit_state_file"] = "../outside.json"
                mf_evil["source_asset"]["edit_state"] = {"should_not_bypass": True}
                self.assertIsNone(resolve_manifest_source_asset(res.job_dir, mf_evil)["edit_state"])

                # 超 8 MiB 保护（写与读均须拒绝）
                oversized = {"blob": "B" * (MAX_EDIT_STATE_SIDECAR_BYTES + 16)}
                self.assertIsNone(write_edit_state_sidecar(res.job_dir, oversized, "too_big.json"))
                self.assertFalse((res.job_dir / "too_big.json").exists())
                big_file = res.job_dir / "manual_big.json"
                with big_file.open("wb") as f:
                    f.seek(MAX_EDIT_STATE_SIDECAR_BYTES)
                    f.write(b"x")
                self.assertIsNone(load_edit_state_sidecar(res.job_dir, "manual_big.json"))

                # 旧版内联 dict 与 list[dict] 向下兼容读回
                for legacy_es in ({"tok": "legacy_dict"}, [{"tok": "legacy_list"}]):
                    leg_dir = jobs / f"job_1797000090_leg{len(str(legacy_es))}"
                    leg_dir.mkdir(parents=True)
                    (leg_dir / "final.png").write_bytes(raw_out)
                    leg_mf = {
                        "schema_version": 2,
                        "job_id": leg_dir.name,
                        "render_track": "image_only",
                        "source_asset": {
                            "file": "final.png",
                            "sha256": _sha(raw_out),
                            "mime_type": "image/png",
                            "provider": "openrouter_images",
                            "model": "openai/gpt-image-2.6-sunburst",
                            "is_original_provider_output": True,
                            "edit_state": legacy_es,
                        },
                        "files": {"final_image_file": "final.png"},
                    }
                    src_leg = resolve_manifest_source_asset(leg_dir, leg_mf)
                    assert src_leg is not None
                    self.assertEqual(src_leg["edit_state"], legacy_es)

        asyncio.run(_run())

    def test_11_markup_switch_off_and_controlled_openrouter_26_routing(self) -> None:
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("enable_markup_edit", schema)
        self.assertIs(schema["enable_markup_edit"]["default"], False)

        base_png = _png_bytes((30, 60, 90), size=(96, 64))
        out_png = _png_bytes((120, 150, 180), size=(96, 64))
        rgba_markup = _rgba_markup_png_bytes(size=(96, 64))
        rgba_opaque = _rgba_markup_png_bytes(size=(96, 64), opaque_fill=True)
        rgba_empty = _rgba_markup_png_bytes(size=(96, 64), all_empty=True)
        rgba_mismatch = _rgba_markup_png_bytes(size=(64, 64))
        rgb_plain = _png_bytes((255, 0, 0), size=(96, 64))

        recorded: list[dict] = []

        def _handler(idx: int, req: dict):
            url = req["url"]
            body = req["json"] or {}
            if url.endswith("/chat/completions"):
                sys_p = body["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
                return _FakeHTTPResponse(
                    200,
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "safety_blocked": False,
                                            "safety_reason": "",
                                            "keep_anchors": ["人物", "背景"],
                                            "edit_scope_summary": "按标注框局部修改",
                                            "final_image_prompt": "基于第1张原图仅修改红框处并保持柄刃轴线自然共线，不残留标注线条",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                return _FakeHTTPResponse(
                    200,
                    {
                        "data": [
                            {
                                "b64_json": base64.b64encode(out_png).decode("ascii"),
                                "media_type": "image/png",
                            }
                        ]
                    },
                )
            raise AssertionError(f"意外 URL: {url}")

        def _seed_v1(jobs_root: Path, plugin: ImageHarnessPlugin, name: str = "job_1797000201_mkbase") -> Path:
            d = jobs_root / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "final.png").write_bytes(base_png)
            write_resume_manifest(
                d,
                {
                    "schema_version": 2,
                    "job_id": name,
                    "render_track": "image_only",
                    "domain": "anime",
                    "aspect_ratio": "3:2",
                    "resolution": "1K",
                    "image_model_used": "openai/gpt-image-2.6-sunburst",
                    "original_prompt": "双剑交锋",
                    "request": {"kind": "generate", "mode": "generate", "aspect_ratio": "3:2", "resolution": "1K"},
                    "source_asset": {
                        "file": "final.png",
                        "sha256": _sha(base_png),
                        "mime_type": "image/png",
                        "provider": "openrouter_images",
                        "model": "openai/gpt-image-2.6-sunburst",
                        "is_original_provider_output": True,
                        "edit_state": None,
                    },
                    "files": {"final_image_file": "final.png"},
                },
            )
            plugin.policy_store.record_work_version(
                scope_key="qq_official:dm:u_owner",
                job_id=name,
                job_dir_name=name,
                render_track="image_only",
                action_kind="generate",
                new_chain=True,
            )
            return d

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                mk_file = tp / "markup.png"
                mk_file.write_bytes(rgba_markup)
                op_file = tp / "opaque_rgba.png"
                op_file.write_bytes(rgba_opaque)
                em_file = tp / "empty_rgba.png"
                em_file.write_bytes(rgba_empty)
                mm_file = tp / "mismatch_rgba.png"
                mm_file.write_bytes(rgba_mismatch)
                rgb_file = tp / "plain_rgb.png"
                rgb_file.write_bytes(rgb_plain)

                # 1. 开关关闭时：附带透明 RGBA PNG 沿用普通 reference_image（无 markup 键，2 张参考图）
                jobs_off = tp / "jobs_off"
                p_off = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp / "off", jobs_root=str(jobs_off), enable_markup_edit=False))
                p_off._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs_off)
                _seed_v1(jobs_off, p_off)
                flt = ImageHarnessFilter()
                recorded.clear()
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    ev_off = _FakeEvent(
                        "qq_official",
                        "改这张 按红框修剑刃",
                        messages=[AstrImage.fromFileSystem(str(mk_file)), Plain("改这张 按红框修剑刃")],
                    )
                    self.assertTrue(flt.filter(ev_off, {}))
                    await p_off.handle_image_harness(ev_off)
                img_off = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_off), 1)
                self.assertNotIn("markup", img_off[0]["json"])
                self.assertEqual(len(img_off[0]["json"]["input_references"]), 2)

                # 2. 开关开启 + OpenRouter 2.6 + 同尺寸透明 RGBA PNG -> 原生 markup 通道
                jobs_on = tp / "jobs_on"
                p_on = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp / "on", jobs_root=str(jobs_on), enable_markup_edit=True))
                p_on._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs_on)
                _seed_v1(jobs_on, p_on)
                recorded.clear()
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    ev_on = _FakeEvent(
                        "qq_official",
                        "改这张 按红框修剑刃",
                        messages=[AstrImage.fromFileSystem(str(mk_file)), Plain("改这张 按红框修剑刃")],
                    )
                    self.assertTrue(flt.filter(ev_on, {}))
                    await p_on.handle_image_harness(ev_on)
                chat_on = [r for r in recorded if r["url"].endswith("/chat/completions") and "已选作品定点局部续改" in r["json"]["messages"][0]["content"]]
                self.assertEqual(len(chat_on), 1)
                sys_mk = chat_on[0]["json"]["messages"][0]["content"]
                self.assertIn("【内容安全检查】", sys_mk)
                self.assertIn("柄刃轴线", sys_mk)
                self.assertIn("残留在最终成图中", sys_mk)
                self.assertIsNone(HEX_RE.search(sys_mk))

                img_on = [r for r in recorded if r["url"].endswith("/images")]
                self.assertEqual(len(img_on), 1)
                body_on = img_on[0]["json"]
                self.assertNotIn("image_edit_details", body_on)
                self.assertEqual(len(body_on["input_references"]), 1)
                base_uri = body_on["input_references"][0]["image_url"]["url"]
                self.assertEqual(_sha(base64.b64decode(base_uri.split(",", 1)[1])), _sha(base_png))
                self.assertIn("markup", body_on)
                self.assertEqual(body_on["markup"]["type"], "image_url")
                mk_uri = body_on["markup"]["image_url"]["url"]
                self.assertTrue(mk_uri.startswith("data:image/png;base64,"))
                with PILImage.open(io.BytesIO(base64.b64decode(mk_uri.split(",", 1)[1]))) as dec_mk:
                    self.assertEqual(dec_mk.mode, "RGBA")
                    self.assertEqual(dec_mk.size, (96, 64))
                    a_min, a_max = dec_mk.getchannel("A").getextrema()
                    self.assertLess(a_min, 255)
                    self.assertGreater(a_max, 0)
                v2_info = p_on.policy_store.get_active_work_version("qq_official:dm:u_owner")
                assert v2_info is not None
                _, mf2 = load_resume_manifest(jobs_on, v2_info["job_dir_name"])
                self.assertEqual(mf2["version_meta"]["edit_transport_mode"], "markup")
                self.assertEqual(mf2["files"]["markup_file"], "markup_overlay.png")

                # 3. 开关开启 + 普通 RGB 图 或 全不透明 RGBA 图 -> 仍安全走 reference_image
                for label, extra_p in (("rgb", rgb_file), ("opaque_rgba", op_file)):
                    recorded.clear()
                    with patch.dict(os.environ, {}, clear=True), patch(
                        "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                        side_effect=_session_factory(_handler, recorded),
                    ):
                        ev_norm = _FakeEvent(
                            "qq_official",
                            "改这张 参考这张图微调",
                            messages=[AstrImage.fromFileSystem(str(extra_p)), Plain("改这张 参考这张图微调")],
                        )
                        self.assertTrue(flt.filter(ev_norm, {}))
                        await p_on.handle_image_harness(ev_norm)
                    img_norm = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_norm), 1, label)
                    self.assertNotIn("markup", img_norm[0]["json"], label)
                    self.assertEqual(len(img_norm[0]["json"]["input_references"]), 2, label)

                # 4. 显式 markup 失败边界（全部 0 HTTP 且抛 ProviderConfigError）
                base_dir_name = "job_1797000201_mkbase"
                recorded.clear()
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    eng_26 = ImageHarnessEngine(client=_make_or_client(img_model="openai/gpt-image-2.6-sunburst"), jobs_root=jobs_on)
                    eng_25 = ImageHarnessEngine(client=_make_or_client(img_model="openai/gpt-image-2.5-sunburst"), jobs_root=jobs_on)
                    eng_oai = ImageHarnessEngine(client=_make_or_client(img_provider="openai_images", img_model="gpt-image-2.6-sunburst"), jobs_root=jobs_on)

                    cases = [
                        ("开关关", eng_26, dict(enable_markup_edit=False, markup_image_path=mk_file)),
                        ("非2.6模型", eng_25, dict(enable_markup_edit=True, markup_image_path=mk_file)),
                        ("非OpenRouter", eng_oai, dict(enable_markup_edit=True, markup_image_path=mk_file)),
                        ("RGB非透明", eng_26, dict(enable_markup_edit=True, markup_image_path=rgb_file)),
                        ("全不透明RGBA", eng_26, dict(enable_markup_edit=True, markup_image_path=op_file)),
                        ("全空RGBA", eng_26, dict(enable_markup_edit=True, markup_image_path=em_file)),
                        ("尺寸不匹配", eng_26, dict(enable_markup_edit=True, markup_image_path=mm_file)),
                        ("与edit_state互斥", eng_26, dict(enable_markup_edit=True, markup_image_path=mk_file, edit_state=[{"tok": "x"}])),
                        ("与mask_path互斥", eng_26, dict(enable_markup_edit=True, markup_image_path=mk_file, mask_path=mk_file)),
                    ]
                    for cname, eng, kw in cases:
                        with self.assertRaises(ProviderConfigError, msg=cname):
                            await eng.run_followup_edit_selected(
                                job_dir_name=base_dir_name,
                                instruction="按标注修改",
                                **kw,
                            )
                self.assertEqual(recorded, [], "显式 markup 失败边界必须 0 VLM / 0 画师 HTTP 调用")

        asyncio.run(_run())

    def test_12_p1_1_edit_then_selected_edit_then_regen_preserves_refs(self) -> None:
        ref_png = _png_bytes((200, 120, 60), size=(64, 64))
        v1_png = _png_bytes((20, 40, 80), size=(64, 64))
        v2_png = _png_bytes((30, 60, 100), size=(64, 64))
        v3_png = _png_bytes((40, 80, 120), size=(64, 64))
        regen_png = _png_bytes((50, 100, 140), size=(64, 64))
        seq_imgs = [v1_png, v2_png, v3_png, regen_png]
        recorded: list[dict] = []

        def _handler(_idx: int, req: dict):
            url = req["url"]
            if url.endswith("/chat/completions"):
                sys_p = (req["json"] or {})["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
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
                                            "safety_reason": "",
                                            "final_image_prompt": "保持原主体，仅按要求调整配色，画面无字。",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                idx_img = sum(1 for r in recorded if r["url"].endswith("/images")) - 1
                raw = seq_imgs[min(idx_img, len(seq_imgs) - 1)]
                return _FakeHTTPResponse(200, {"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})
            raise AssertionError(f"意外 URL: {url}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                in_ref = tp / "in_cat.png"
                in_ref.write_bytes(ref_png)
                jobs = tp / "jobs"
                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp))
                plugin._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs)
                flt = ImageHarnessFilter()

                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    # 1. 带原图「改图」-> v1
                    ev1 = _FakeEvent(
                        "qq_official",
                        "改图 把背景换成雨夜",
                        messages=[AstrImage.fromFileSystem(str(in_ref)), Plain("改图 把背景换成雨夜")],
                    )
                    self.assertTrue(flt.filter(ev1, {}))
                    await plugin.handle_image_harness(ev1)
                    v1 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v1 is not None

                    # 2. 「改这张」-> v2，验证新目录已复制原参考图
                    ev2 = _FakeEvent("qq_official", "改这张 衣服改深蓝")
                    self.assertTrue(flt.filter(ev2, {}))
                    await plugin.handle_image_harness(ev2)
                    v2 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v2 is not None
                    v2_dir, v2_mf = load_resume_manifest(jobs, v2["job_dir_name"])
                    self.assertEqual(len(v2_mf["files"]["ref_files"]), 1)
                    self.assertTrue((v2_dir / v2_mf["files"]["ref_files"][0]).is_file())

                    # 3. 再「改这张」-> v3，再「再来一张」必须成功复用参考图
                    ev3 = _FakeEvent("qq_official", "改这张 光线更柔和")
                    self.assertTrue(flt.filter(ev3, {}))
                    await plugin.handle_image_harness(ev3)
                    v3 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v3 is not None
                    v3_dir, v3_mf = load_resume_manifest(jobs, v3["job_dir_name"])
                    self.assertEqual(len(v3_mf["files"]["ref_files"]), 1)
                    self.assertTrue((v3_dir / v3_mf["files"]["ref_files"][0]).is_file())

                    ev4 = _FakeEvent("qq_official", "再来一张")
                    self.assertTrue(flt.filter(ev4, {}))
                    await plugin.handle_image_harness(ev4)
                    self.assertNotIn("参考图已过期缺失", "\n".join(_sent_texts(ev4)))
                    img_reqs = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_reqs), 4, "改图->改这张->改这张->再来一张 应共提交 4 次画师")
                    self.assertEqual(len(img_reqs[3]["json"].get("input_references") or []), 1)

                    # 4. 反例：手动删除当前版 ref 文件后再「改这张」->「再来一张」必须拒画不退化
                    (v3_dir / v3_mf["files"]["ref_files"][0]).unlink()
                    ev_sel = _FakeEvent("qq_official", "选第3版")
                    self.assertTrue(flt.filter(ev_sel, {}))
                    await plugin.handle_image_harness(ev_sel)
                    ev5 = _FakeEvent("qq_official", "改这张 加点雾")
                    self.assertTrue(flt.filter(ev5, {}))
                    await plugin.handle_image_harness(ev5)
                    ev6 = _FakeEvent("qq_official", "再来一张")
                    self.assertTrue(flt.filter(ev6, {}))
                    await plugin.handle_image_harness(ev6)
                    self.assertIn("参考图已过期缺失", "\n".join(_sent_texts(ev6)))
                    self.assertEqual(len([r for r in recorded if r["url"].endswith("/images")]), 5)

        asyncio.run(_run())

    def test_13_p1_2_reply_image_guard_for_selected_edit(self) -> None:
        v1_png = _png_bytes((15, 25, 45), size=(64, 64))
        v2_png = _png_bytes((90, 45, 25), size=(64, 64))
        v3_png = _png_bytes((35, 110, 65), size=(64, 64))
        other_png = _png_bytes((220, 220, 30), size=(64, 64))
        rgba_mk = _rgba_markup_png_bytes(size=(64, 64))
        seq_imgs = [v1_png, v2_png, v3_png, v3_png, v3_png]
        recorded: list[dict] = []

        def _handler(_idx: int, req: dict):
            url = req["url"]
            if url.endswith("/chat/completions"):
                sys_p = (req["json"] or {})["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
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
                                            "safety_reason": "",
                                            "final_image_prompt": "局部微调完成，画面无字。",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                idx_img = sum(1 for r in recorded if r["url"].endswith("/images")) - 1
                raw = seq_imgs[min(idx_img, len(seq_imgs) - 1)]
                return _FakeHTTPResponse(200, {"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})
            raise AssertionError(f"意外 URL: {url}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                other_p = tp / "other.png"
                other_p.write_bytes(other_png)
                mk_p = tp / "reply_mk.png"
                mk_p.write_bytes(rgba_mk)
                direct_ref_p = tp / "direct_ref.png"
                direct_ref_p.write_bytes(other_png)

                plugin = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_markup_edit=True))
                plugin._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs)
                flt = ImageHarnessFilter()

                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    # 生成 v1 与 v2
                    ev1 = _FakeEvent("qq_official", "生图 雨夜剑客")
                    self.assertTrue(flt.filter(ev1, {}))
                    await plugin.handle_image_harness(ev1)
                    v1 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v1 is not None
                    v1_img_path = jobs / v1["job_dir_name"] / "final.png"

                    ev2 = _FakeEvent("qq_official", "改这张 背景加雨雾")
                    self.assertTrue(flt.filter(ev2, {}))
                    await plugin.handle_image_harness(ev2)
                    v2 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v2 is not None
                    v2_img_path = jobs / v2["job_dir_name"] / "final.png"
                    base_imgs = len([r for r in recorded if r["url"].endswith("/images")])
                    self.assertEqual(base_imgs, 2)

                    # 1. 引用 v1 旧图发「改这张」-> 0 规划 / 0 画师 / 0 扣费拒绝，提示先发选第1版
                    recorded.clear()
                    ev_old_reply = _FakeEvent(
                        "qq_official",
                        "改这张 披风改红",
                        messages=[Reply(id="m1", chain=[AstrImage.fromFileSystem(str(v1_img_path))]), Plain("改这张 披风改红")],
                    )
                    self.assertTrue(flt.filter(ev_old_reply, {}))
                    await plugin.handle_image_harness(ev_old_reply)
                    self.assertEqual(recorded, [], "引用旧版图发改这张必须 0 HTTP 拒绝")
                    reply_txt = "\n".join(_sent_texts(ev_old_reply))
                    self.assertIn("第 1 版", reply_txt)
                    self.assertIn("选第1版", reply_txt)
                    self.assertEqual(_daily_image_attempts(tp / "state.db"), 2)

                    # 2. 引用未知外部图发「改这张」-> 0 规划 / 0 画师 / 0 扣费拒绝
                    recorded.clear()
                    ev_ext_reply = _FakeEvent(
                        "qq_official",
                        "改这张 披风改红",
                        messages=[Reply(id="m2", chain=[AstrImage.fromFileSystem(str(other_p))]), Plain("改这张 披风改红")],
                    )
                    self.assertTrue(flt.filter(ev_ext_reply, {}))
                    await plugin.handle_image_harness(ev_ext_reply)
                    self.assertEqual(recorded, [])
                    self.assertIn("不支持通过引用其他图片来切换底图", "\n".join(_sent_texts(ev_ext_reply)))
                    self.assertEqual(_daily_image_attempts(tp / "state.db"), 2)

                    # 3. 引用当前选中版 v2 原图发「改这张」-> 自动去重，仅传 1 张无损底图
                    recorded.clear()
                    ev_same_reply = _FakeEvent(
                        "qq_official",
                        "改这张 眼神更坚定",
                        messages=[Reply(id="m3", chain=[AstrImage.fromFileSystem(str(v2_img_path))]), Plain("改这张 眼神更坚定")],
                    )
                    self.assertTrue(flt.filter(ev_same_reply, {}))
                    await plugin.handle_image_harness(ev_same_reply)
                    img_same = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_same), 1)
                    self.assertEqual(len(img_same[0]["json"]["input_references"]), 1)

                    # 4. 开启 markup 后引用同尺寸透明 RGBA 标注 PNG -> 放行并升级走 markup 通道
                    v3 = plugin.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v3 is not None
                    recorded.clear()
                    ev_mk_reply = _FakeEvent(
                        "qq_official",
                        "改这张 只修标注处",
                        messages=[Reply(id="m4", chain=[AstrImage.fromFileSystem(str(mk_p))]), Plain("改这张 只修标注处")],
                    )
                    self.assertTrue(flt.filter(ev_mk_reply, {}))
                    await plugin.handle_image_harness(ev_mk_reply)
                    img_mk = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_mk), 1)
                    self.assertIn("markup", img_mk[0]["json"])

                    # 5. 同条消息直接附带普通参考图（非 Reply）-> 正常作为第 2 张附加参考图
                    recorded.clear()
                    ev_direct = _FakeEvent(
                        "qq_official",
                        "改这张 参考配色",
                        messages=[AstrImage.fromFileSystem(str(direct_ref_p)), Plain("改这张 参考配色")],
                    )
                    self.assertTrue(flt.filter(ev_direct, {}))
                    await plugin.handle_image_harness(ev_direct)
                    img_dir = [r for r in recorded if r["url"].endswith("/images")]
                    self.assertEqual(len(img_dir), 1)
                    self.assertEqual(len(img_dir[0]["json"]["input_references"]), 2)

        asyncio.run(_run())

    def test_14_p2_3_and_p2_4_legacy_seed_and_concurrent_parent_version(self) -> None:
        p1 = _png_bytes((10, 20, 30), size=(64, 64))
        p2 = _png_bytes((40, 50, 60), size=(64, 64))
        p3 = _png_bytes((70, 80, 90), size=(64, 64))
        recorded: list[dict] = []
        hook_state = {"store": None, "scope": "", "chain_id": "", "switch_once": False}

        def _handler(_idx: int, req: dict):
            url = req["url"]
            if url.endswith("/chat/completions"):
                sys_p = (req["json"] or {})["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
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
                                            "safety_reason": "",
                                            "final_image_prompt": "完成绘制，画面无字。",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                if hook_state["switch_once"] and hook_state["store"] is not None:
                    hook_state["switch_once"] = False
                    # 模拟改图进行中并发切回第 1 版
                    hook_state["store"].commit_work_version_selection(
                        hook_state["scope"],
                        chain_id=hook_state["chain_id"],
                        target_version_no=1,
                        ttl_sec=1800,
                    )
                cnt = sum(1 for r in recorded if r["url"].endswith("/images"))
                raw = [p1, p2, p3][min(cnt - 1, 2)]
                return _FakeHTTPResponse(200, {"data": [{"b64_json": base64.b64encode(raw).decode("ascii")}]})
            raise AssertionError(f"意外 URL: {url}")

        async def _run() -> None:
            # P2-3：旧单指针作品打开开关后「改这张」可回退原图
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                p_off = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_selected_edit=False))
                p_off._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs)
                flt = ImageHarnessFilter()

                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    ev1 = _FakeEvent("qq_official", "生图 窗边白猫")
                    self.assertTrue(flt.filter(ev1, {}))
                    await p_off.handle_image_harness(ev1)
                    leg = p_off.policy_store.get_last_job("qq_official:dm:u_owner")
                    assert leg is not None

                    p_on = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_selected_edit=True))
                    p_on._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs)
                    ev2 = _FakeEvent("qq_official", "改这张 窗外加微雪")
                    self.assertTrue(flt.filter(ev2, {}))
                    await p_on.handle_image_harness(ev2)

                    ev_list = _FakeEvent("qq_official", "查看版本")
                    self.assertTrue(flt.filter(ev_list, {}))
                    await p_on.handle_image_harness(ev_list)
                    list_txt = "\n".join(_sent_texts(ev_list))
                    self.assertIn("第 1 版", list_txt)
                    self.assertIn("第 2 版", list_txt)

                    ev_rev = _FakeEvent("qq_official", "恢复上一版")
                    self.assertTrue(flt.filter(ev_rev, {}))
                    await p_on.handle_image_harness(ev_rev)
                    rev_act = p_on.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert rev_act is not None
                    self.assertEqual(rev_act["version_no"], 1)
                    self.assertEqual(rev_act["job_dir_name"], leg["job_dir_name"])

                    # P2-4：先切到第 2 版，再在改图进行中并发切回第 1 版 -> 完成后的第 3 版 parent 仍必须为 2
                    ev_sel2 = _FakeEvent("qq_official", "选第2版")
                    self.assertTrue(flt.filter(ev_sel2, {}))
                    await p_on.handle_image_harness(ev_sel2)
                    v2_now = p_on.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v2_now is not None
                    hook_state["store"] = p_on.policy_store
                    hook_state["scope"] = "qq_official:dm:u_owner"
                    hook_state["chain_id"] = v2_now["chain_id"]
                    hook_state["switch_once"] = True

                    ev3 = _FakeEvent("qq_official", "改这张 雪稍微密一点")
                    self.assertTrue(flt.filter(ev3, {}))
                    await p_on.handle_image_harness(ev3)
                    v3_now = p_on.policy_store.get_active_work_version("qq_official:dm:u_owner")
                    assert v3_now is not None
                    self.assertEqual(v3_now["version_no"], 3)
                    self.assertEqual(v3_now["parent_version_no"], 2, "并发切回第1版时新版本父版本仍须锁定发起时的第2版")

        asyncio.run(_run())

    def test_15_p2_6_p2_7_p2_10_cross_side_prune_metrics_and_global_expiry(self) -> None:
        out_png = _png_bytes((60, 120, 180), size=(64, 64))
        recorded: list[dict] = []
        plan_mode = {"truncate": False}

        def _handler(_idx: int, req: dict):
            url = req["url"]
            if url.endswith("/chat/completions"):
                sys_p = (req["json"] or {})["messages"][0]["content"]
                if "视觉成品回检门禁" in sys_p:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"message": {"content": '{"passed": true, "hard_fail_items": []}'}, "finish_reason": "stop"}]},
                    )
                if plan_mode["truncate"]:
                    return _FakeHTTPResponse(
                        200,
                        {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
                    )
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
                                            "safety_reason": "",
                                            "final_image_prompt": "完成绘制，画面无字。",
                                            "expected_visible_texts": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/images"):
                return _FakeHTTPResponse(200, {"data": [{"b64_json": base64.b64encode(out_png).decode("ascii")}]})
            raise AssertionError(f"意外 URL: {url}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                jobs.mkdir(parents=True)
                data_dir = tp / "metrics_dir"
                metrics = MetricsLogger(data_dir, enabled=True)

                # P2-6：写入另一端活跃版本目录（模拟微信已开开关、QQ 关开关）
                old_shared_dir = jobs / "job_1700000001_wxkeep"
                old_shared_dir.mkdir(parents=True)
                (old_shared_dir / "final.png").write_bytes(out_png)
                old_ts = time.time() - 7200
                os.utime(old_shared_dir, (old_ts, old_ts))

                p_qq_off = ImageHarnessPlugin(SimpleNamespace(), config=_plugin_cfg(tp, enable_selected_edit=False))
                p_qq_off.policy_store.record_work_version(
                    scope_key="weixin_oc:dm:other_user",
                    job_id="job_1700000001_wxkeep",
                    job_dir_name=old_shared_dir.name,
                    render_track="image_only",
                    action_kind="generate",
                    summary="另一端活跃作品",
                    new_chain=True,
                    ttl_sec=1800,
                )
                # P2-10：写入第三位用户的已过期记录（含摘要）
                p_qq_off.policy_store.record_work_version(
                    scope_key="qq_official:dm:stale_user",
                    job_id="job_1600000000_stale",
                    job_dir_name="job_1600000000_stale",
                    render_track="image_only",
                    action_kind="generate",
                    summary="绝不应长期滞留的过期摘要",
                    new_chain=True,
                    ttl_sec=60,
                    now=time.time() - 600,
                )
                # 在本端关闭 enable_selected_edit 时发起普通生图 -> 仍应保护另一端活跃目录
                p_qq_off._engine = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs, metrics_logger=metrics)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    ev_gen = _FakeEvent("qq_official", "生图 晨曦山峦")
                    self.assertTrue(ImageHarnessFilter().filter(ev_gen, {}))
                    await p_qq_off.handle_image_harness(ev_gen)
                self.assertTrue(old_shared_dir.is_dir(), "关闭 enable_selected_edit 的另一端清理不得误删活跃版本链目录")

                # 确认 P2-10 全局过期清理生效
                p_qq_off.policy_store.record_work_version(
                    scope_key="qq_official:dm:u_owner",
                    job_id="job_1799000001_cur",
                    job_dir_name="job_1799000001_cur",
                    render_track="image_only",
                    action_kind="generate",
                    summary="当前作品",
                    new_chain=True,
                    ttl_sec=1800,
                )
                with closing(sqlite3.connect(tp / "state.db")) as conn:
                    stale_v = conn.execute(
                        "SELECT COUNT(*) FROM work_versions WHERE scope_key = 'qq_official:dm:stale_user'"
                    ).fetchone()[0]
                    stale_c = conn.execute(
                        "SELECT COUNT(*) FROM work_chains WHERE scope_key = 'qq_official:dm:stale_user'"
                    ).fetchone()[0]
                self.assertEqual(stale_v, 0)
                self.assertEqual(stale_c, 0)

                # P2-7：改这张 PASS 与 PLAN_INCOMPLETE 均写入 metrics.jsonl 且无隐私泄露
                base_dir = jobs / "job_1799000002_base"
                base_dir.mkdir(parents=True)
                (base_dir / "final.png").write_bytes(out_png)
                write_resume_manifest(
                    base_dir,
                    {
                        "schema_version": 2,
                        "job_id": base_dir.name,
                        "render_track": "image_only",
                        "domain": "general",
                        "aspect_ratio": "1:1",
                        "resolution": "1K",
                        "original_prompt": "SECRET_PROMPT_MARKER",
                        "source_asset": {
                            "file": "final.png",
                            "sha256": _sha(out_png),
                            "mime_type": "image/png",
                            "provider": "openrouter_images",
                            "model": "openai/gpt-image-2.6-sunburst",
                            "is_original_provider_output": True,
                            "edit_state": None,
                        },
                        "files": {"final_image_file": "final.png"},
                    },
                )
                eng_m = ImageHarnessEngine(client=_make_or_client(), jobs_root=jobs, metrics_logger=metrics)
                with patch.dict(os.environ, {}, clear=True), patch(
                    "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                    side_effect=_session_factory(_handler, recorded),
                ):
                    await eng_m.run_followup_edit_selected(
                        job_dir_name=base_dir.name,
                        instruction="SECRET_INSTRUCTION_USER_ID",
                        enable_critic=False,
                    )
                    plan_mode["truncate"] = True
                    res_inc = await eng_m.run_followup_edit_selected(
                        job_dir_name=base_dir.name,
                        instruction="SECRET_TRUNC_MARKER",
                        enable_critic=False,
                    )
                    self.assertEqual(res_inc.status, "PLAN_INCOMPLETE")

                raw_metrics = (data_dir / "metrics.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("SECRET_", raw_metrics)
                self.assertNotIn("u_owner", raw_metrics)
                rows = [json.loads(line) for line in raw_metrics.splitlines() if line.strip()]
                edit_rows = [r for r in rows if r.get("mode") == "edit_selected"]
                self.assertEqual(len(edit_rows), 2)
                self.assertEqual(edit_rows[0]["status"], "PASS")
                self.assertEqual(edit_rows[0]["paid_image_calls"], 1)
                self.assertEqual(edit_rows[1]["status"], "PLAN_INCOMPLETE")
                self.assertEqual(edit_rows[1]["paid_image_calls"], 0)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
