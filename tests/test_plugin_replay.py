"""AstrBot Image Studio（精画工坊 v3.0.0）多平台插件回放单测（纯虚构通用样本）。"""

from __future__ import annotations

import asyncio
import io
import os
import tempfile
import unittest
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

from astrbot.api.message_components import At, AtAll, File as AstrFile, Image as AstrImage, Plain  # noqa: E402

from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402


class FakeEvent:
    def __init__(
        self,
        *,
        platform: str,
        text: str,
        sender_id: str = "owner_1",
        self_id: str = "bot_self",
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
    def plain_result(self, text): return text

    async def send(self, payload):
        self.sent.append(payload)


def _png_bytes(color=(220, 232, 245), size=(640, 480)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FakeStudioClient:
    async def generate_json(self, *, system_prompt: str, user_prompt: str, images=None, **kwargs):
        if "视觉成品回检门禁" in system_prompt:
            return JsonGenResult(
                data={"passed": True, "failed_items": [], "single_retry_prompt": ""},
                elapsed_sec=0.01,
                model="fake-vlm",
                usage={},
            )
        if "可编辑海报 .pptx 模式" in system_prompt:
            return JsonGenResult(
                data={
                    "safety_blocked": False,
                    "bg_image_prompt": "干净无字美术馆视觉底图",
                    "poster_spec": {
                        "eyebrow": "春季焕新",
                        "title": "星海艺术馆",
                        "subtitle": "城市光影特展",
                        "highlights": ["展览", "导览"],
                        "footer_lines": ["中心大道100号"],
                    },
                },
                elapsed_sec=0.01,
                model="fake-vlm",
                usage={},
            )
        if "可编辑 PPTX 架构师" in system_prompt:
            return JsonGenResult(
                data={
                    "safety_blocked": False,
                    "deck_title": "星海艺术季推介",
                    "cover_bg_prompt": "16:9 现代建筑封面无字底图",
                    "content_bg_prompt": "16:9 极简浅色内页无字底板",
                    "slides": [
                        {"layout": "title_cover", "section_tag": "2026 春季", "title": "星海艺术季", "subtitle": "合作推介", "items": [], "footer": "中心大道100号"},
                        {"layout": "agenda_overview", "section_tag": "目录", "title": "议程概览", "subtitle": "", "items": [{"heading": "定位", "desc": "空间体验"}]},
                        {"layout": "two_column_split", "section_tag": "亮点", "title": "双维价值", "subtitle": "", "items": [{"heading": "展览", "desc": "光影呈现"}, {"heading": "互动", "desc": "亲子友好"}]},
                        {"layout": "timeline_or_closing", "section_tag": "合作", "title": "诚邀合作", "subtitle": "", "items": [{"heading": "联系", "desc": "欢迎预约"}], "footer": "期待携手"},
                    ],
                },
                elapsed_sec=0.01,
                model="fake-vlm",
                usage={},
            )
        return JsonGenResult(
            data={
                "safety_blocked": False,
                "anchor_summary": "银发少女",
                "final_image_prompt": "精致日系插画，海滨夕阳",
                "expected_visible_texts": [],
            },
            elapsed_sec=0.01,
            model="fake-vlm",
            usage={},
        )

    async def generate_image(self, *, prompt: str, reference_images=None, aspect_ratio: str = "3:4", **kwargs):
        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.02, model="fake-img", usage={})


class TestStudioPluginReplay(unittest.TestCase):
    def test_01_strict_command_gates(self):
        flt = ImageHarnessFilter()

        for rejected in ("精画 咖啡海报", "精改 把天空变蓝", "精画帮助", "改图帮助", "生图", "改图", "做PPT 方案"):
            self.assertFalse(flt.filter(FakeEvent(platform="qq_official", text=rejected), {}), f"不应拦截: {rejected}")

        # 私聊生图帮助免 @；群聊必须 @bot 生图帮助
        self.assertTrue(flt.filter(FakeEvent(platform="qq_official", text="生图帮助", self_id="unknown_selfid", messages=[At(qq="qq_official"), Plain("生图帮助")]), {}))
        self.assertTrue(flt.filter(FakeEvent(platform="wechat_native", text="生图帮助"), {}))
        self.assertFalse(flt.filter(FakeEvent(platform="qq_official", text="生图帮助", group_id="QG1", at_wake=False, messages=[Plain("生图帮助")]), {}))
        self.assertTrue(flt.filter(FakeEvent(platform="qq_official", text="生图帮助", self_id="qq_official", group_id="QG1", messages=[At(qq="qq_official"), Plain("生图帮助")]), {}))
        self.assertTrue(
            flt.filter(
                FakeEvent(
                    platform="wechat_native",
                    text="生图帮助",
                    group_id="WG1",
                    raw_message={"mentions": {"state": "known", "self": True}, "body": "@助手\u2005生图帮助"},
                ),
                {},
            )
        )
        self.assertFalse(
            flt.filter(
                FakeEvent(
                    platform="wechat_native",
                    text="生图帮助",
                    group_id="WG1",
                    at_wake=True,
                    raw_message={"mentions": {"state": "known", "self": False}, "body": "生图帮助"},
                ),
                {},
            )
        )

        # @bot (空格) 生成PPT 严格门禁
        self.assertTrue(
            flt.filter(
                FakeEvent(
                    platform="qq_official",
                    text="@助手 生成ppt 春季特展 4页",
                    self_id="unknown_selfid",
                    messages=[At(qq="qq_official"), Plain("@助手 生成ppt 春季特展 4页")],
                ),
                {},
            )
        )
        self.assertFalse(
            flt.filter(
                FakeEvent(
                    platform="qq_official",
                    text="生成PPT 春季特展",
                    self_id="unknown_selfid",
                    messages=[At(qq="qq_official"), Plain("生成PPT 春季特展")],
                ),
                {},
            )
        )

    def test_02_blank_boot_and_end_to_end_delivery(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                flt = ImageHarnessFilter()
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": False,
                        "admin_user_ids": ["extra_admin"],
                        "shared_state_db": str(tmp_path / "state.db"),
                        "jobs_root": str(tmp_path / "jobs"),
                    },
                )

                # 1. 空白状态响应 生图帮助 与权限门禁
                ev_help = FakeEvent(platform="qq_official", text="生图帮助", sender_id="extra_admin", is_admin=False)
                self.assertTrue(flt.filter(ev_help, {}))
                await plugin.handle_image_harness(ev_help)
                self.assertTrue(ev_help.stopped)
                self.assertIn("AstrBot Image Studio v3.0", str(ev_help.sent[0].chain[0].text))

                plugin_strict = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": True,
                        "vlm_provider": "openai_compat",
                        "vlm_api_base": "https://private-relay.internal.example/v1",
                        "shared_state_db": str(tmp_path / "strict.db"),
                        "jobs_root": str(tmp_path / "jobs"),
                    },
                )
                ev_denied = FakeEvent(platform="qq_official", text="生图帮助", sender_id="stranger", is_admin=False)
                self.assertTrue(flt.filter(ev_denied, {}))
                await plugin_strict.handle_image_harness(ev_denied)
                self.assertNotIn("AstrBot Image Studio v3.0", str(ev_denied.sent[0].chain[0].text))

                ev_cfg_err = FakeEvent(platform="qq_official", text="生图 咖啡海报", sender_id="owner_1", is_admin=True)
                self.assertTrue(flt.filter(ev_cfg_err, {}))
                with patch.dict(os.environ, {}, clear=True):
                    await plugin_strict.handle_image_harness(ev_cfg_err)
                self.assertNotIn("private-relay.internal.example", str(ev_cfg_err.sent[0].chain[0].text))

                # 2. 注入 FakeStudioClient 验证 .png、可编辑海报 .pptx 与 4 页 PPT .pptx 发送
                plugin._engine = ImageHarnessEngine(client=FakeStudioClient(), jobs_root=tmp_path / "jobs")

                ev_img = FakeEvent(platform="qq_official", text="生图 动漫 16:9 银发少女夕阳", sender_id="extra_admin", is_admin=False)
                self.assertTrue(flt.filter(ev_img, {}))
                await plugin.handle_image_harness(ev_img)
                self.assertIsInstance(ev_img.sent[1].chain[0], AstrImage)

                ev_poster = FakeEvent(platform="qq_official", text="生图 星海艺术馆特展海报 可编辑", sender_id="extra_admin", is_admin=False)
                self.assertTrue(flt.filter(ev_poster, {}))
                await plugin.handle_image_harness(ev_poster)
                file_p = ev_poster.sent[1].chain[0]
                self.assertIsInstance(file_p, AstrFile)
                self.assertEqual(len(Presentation(file_p.file).slides), 1)

                ev_ppt = FakeEvent(platform="wechat_native", text="@助手 生成PPT 星海艺术季推介 4页", sender_id="extra_admin", is_admin=False)
                self.assertTrue(flt.filter(ev_ppt, {}))
                await plugin.handle_image_harness(ev_ppt)
                file_d = ev_ppt.sent[1].chain[0]
                self.assertIsInstance(file_d, AstrFile)
                self.assertEqual(len(Presentation(file_d.file).slides), 4)

                # 3. P2-9：非法字符串 visual_ppt_max_deck_retries 不抛 ValueError
                plugin.cfg["visual_ppt_max_deck_retries"] = "not-a-number"
                ev_bad_cfg = FakeEvent(platform="qq_official", text="生图 星海艺术馆特展海报 可编辑", sender_id="extra_admin", is_admin=False)
                self.assertTrue(flt.filter(ev_bad_cfg, {}))
                await plugin.handle_image_harness(ev_bad_cfg)
                self.assertIsInstance(ev_bad_cfg.sent[1].chain[0], AstrFile)

                # 4. P1-6：续改投递触发 DeliveryUnconfirmedError 时不退文本配额、不发失败文案、仍推进 last_job 指针
                plugin_u = type(plugin)(
                    context=plugin.context,
                    config={
                        "owner_only": False,
                        "allowed_groups": ["g_u"],
                        "daily_limit_per_user": 5,
                        "user_cooldown_sec": 0,
                        "shared_state_db": str(tmp_path / "u_state.db"),
                        "jobs_root": str(tmp_path / "u_jobs"),
                    },
                )
                plugin_u._engine = ImageHarnessEngine(client=FakeStudioClient(), jobs_root=tmp_path / "u_jobs")
                ev_u0 = FakeEvent(platform="qq_official", text="生图 星海艺术馆特展海报 可编辑", sender_id="u_norm", group_id="g_u", is_admin=False)
                self.assertTrue(flt.filter(ev_u0, {}))
                await plugin_u.handle_image_harness(ev_u0)
                scope_u = "qq_official:g_u:u_norm"
                first_job = plugin_u.policy_store.get_last_job(scope_u)
                self.assertIsNotNone(first_job)
                assert first_job is not None

                from astrbot_plugin_image_studio.delivery import DeliveryUnconfirmedError
                import astrbot_plugin_image_studio.main as main_mod

                orig_send_file = main_mod.send_final_file

                async def _boom_send_file(*a, **kw):
                    raise DeliveryUnconfirmedError("文件回执超时")

                main_mod.send_final_file = _boom_send_file
                try:
                    ev_u_rc = FakeEvent(platform="qq_official", text="换色 暖金", sender_id="u_norm", group_id="g_u", is_admin=False)
                    self.assertTrue(flt.filter(ev_u_rc, {}))
                    await plugin_u.handle_image_harness(ev_u_rc)
                finally:
                    main_mod.send_final_file = orig_send_file

                # 不应发送“续改处理失败”文案，且指针已推进到新 job_dir
                sent_texts = [str(m.chain[0].text) for m in ev_u_rc.sent if hasattr(m.chain[0], "text")]
                self.assertFalse(any("续改处理失败" in t for t in sent_texts))
                second_job = plugin_u.policy_store.get_last_job(scope_u)
                self.assertIsNotNone(second_job)
                assert second_job is not None
                self.assertNotEqual(second_job["job_dir_name"], first_job["job_dir_name"])

                # 5. 再来一张走主路径正常扣日预算
                ev_u_regen = FakeEvent(platform="qq_official", text="再来一张", sender_id="u_norm", group_id="g_u", is_admin=False)
                self.assertTrue(flt.filter(ev_u_regen, {}))
                await plugin_u.handle_image_harness(ev_u_regen)
                self.assertTrue(len(ev_u_regen.sent) >= 2)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
