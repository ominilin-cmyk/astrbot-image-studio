"""多平台插件入口（ImageHarnessFilter / ImageHarnessPlugin）空白初始化与离线模拟收发回归。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot.api.message_components import At, Image as AstrImage, Plain, Reply  # noqa: E402

from astrbot_plugin_image_studio.harness import ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402

try:
    from .test_harness_suite import FakeGeminiClient
except ImportError:
    from test_harness_suite import FakeGeminiClient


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


class TestMultiPlatformPluginReplay(unittest.TestCase):
    def test_filter_rules_multi_platform(self):
        flt = ImageHarnessFilter()

        self.assertFalse(flt.filter(FakeEvent(platform="qq_official", text="生图插件怎么用"), {}))
        self.assertFalse(flt.filter(FakeEvent(platform="wechat_native", text="今天天气不错"), {}))

        self.assertFalse(flt.filter(FakeEvent(platform="qq_official", text="生图 一只猫", group_id="G1", at_wake=False), {}))
        self.assertTrue(flt.filter(FakeEvent(platform="qq_official", text="生图 一只猫", group_id="G1", at_wake=True, messages=[At(qq="bot_self"), Plain("生图 一只猫")]), {}))
        self.assertTrue(flt.filter(FakeEvent(platform="qq_official", text="改图 把背景变蓝", messages=[At(qq="qq_official"), Plain("改图 把背景变蓝")]), {}))

        self.assertFalse(
            flt.filter(
                FakeEvent(
                    platform="wechat_native",
                    text="生图 海报",
                    group_id="WG1",
                    at_wake=False,
                    raw_message={"mentions": {"self": False, "userIds": ["other_user"]}},
                ),
                {},
            )
        )
        self.assertTrue(
            flt.filter(
                FakeEvent(
                    platform="wechat_native",
                    text="生图 海报",
                    group_id="WG1",
                    at_wake=True,
                    raw_message={"mentions": {"self": True}},
                ),
                {},
            )
        )

        # 通用第三方平台（如 aiocqhttp）私聊直达，群聊需唤醒
        self.assertTrue(flt.filter(FakeEvent(platform="aiocqhttp", text="生图 一只猫"), {}))
        self.assertFalse(flt.filter(FakeEvent(platform="aiocqhttp", text="生图 一只猫", group_id="OG1", at_wake=False), {}))
        self.assertTrue(flt.filter(FakeEvent(platform="aiocqhttp", text="生图 一只猫", group_id="OG1", at_wake=True), {}))

    def test_blank_plugin_boot_help_and_missing_key_guidance(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                with patch.dict(os.environ, {}, clear=True):
                    plugin = ImageHarnessPlugin(
                        SimpleNamespace(),
                        config={
                            "shared_state_db": str(tmp_path / "blank.db"),
                            "jobs_root": str(tmp_path / "jobs"),
                        },
                    )
                    flt = ImageHarnessFilter()

                    # 1. 空白配置下「生图帮助」可直接响应（并包含 QQ/微信发图指引）
                    ev_help = FakeEvent(platform="qq_official", text="生图帮助", is_admin=True)
                    self.assertTrue(flt.filter(ev_help, {}))
                    await plugin.handle_image_harness(ev_help)
                    self.assertTrue(ev_help.stopped)
                    self.assertEqual(len(ev_help.sent), 1)
                    help_txt = str(ev_help.sent[0].chain[0].text)
                    self.assertIn("精画工坊", help_txt)
                    self.assertIn("引用", help_txt)

                    # 2. 空白无密钥状态下触发生图 -> 给出配置提示、不熔断、退还额度
                    for _ in range(4):
                        ev_no_key = FakeEvent(platform="qq_official", text="生图 社区读书会海报", is_admin=True)
                        self.assertTrue(flt.filter(ev_no_key, {}))
                        await plugin.handle_image_harness(ev_no_key)
                        self.assertTrue(ev_no_key.stopped)
                        self.assertEqual(len(ev_no_key.sent), 1)
                        self.assertIn("API Key", str(ev_no_key.sent[0].chain[0].text))

        asyncio.run(_run())

    def test_end_to_end_wechat_original_and_qq_owner_gate(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": True,
                        "allowed_platforms": ["qq_official", "wechat_native"],
                        "shared_state_db": str(tmp_path / "shared.db"),
                        "jobs_root": str(tmp_path / "jobs"),
                    },
                )
                plugin._engine = ImageHarnessEngine(
                    client=FakeGeminiClient(scenario="layout_clean"),
                    jobs_root=tmp_path / "jobs",
                )
                flt = ImageHarnessFilter()

                # 0. 非白名单平台不拦截（stop_event 保持 False）
                ev_other = FakeEvent(platform="telegram", text="精画 一只猫", is_admin=True)
                self.assertTrue(flt.filter(ev_other, {}))
                await plugin.handle_image_harness(ev_other)
                self.assertFalse(ev_other.stopped)
                self.assertEqual(len(ev_other.sent), 0)

                # 1. 非管理员在 owner_only=True 时被礼貌拒绝
                ev_member = FakeEvent(
                    platform="qq_official",
                    text="精画 图文分离 光影建筑艺术季",
                    sender_id="normal_u1",
                    group_id="G1",
                    is_admin=False,
                    at_wake=True,
                )
                self.assertTrue(flt.filter(ev_member, {}))
                await plugin.handle_image_harness(ev_member)
                self.assertTrue(ev_member.stopped)
                self.assertEqual(len(ev_member.sent), 1)
                self.assertIn("管理员", str(ev_member.sent[0].chain[0].text))

                # 2. 微信端管理员私聊跑图文分离 -> 开画回执 + 未压缩本地原图
                ev_wx = FakeEvent(
                    platform="wechat_native",
                    text="精画 图文分离 光影建筑艺术季",
                    sender_id="owner_wx",
                    is_admin=True,
                )
                self.assertTrue(flt.filter(ev_wx, {}))
                await plugin.handle_image_harness(ev_wx)
                self.assertTrue(ev_wx.stopped)
                self.assertEqual(len(ev_wx.sent), 2)
                img_msg = ev_wx.sent[1]
                self.assertTrue(any(isinstance(c, AstrImage) for c in img_msg.chain))
                img_comp = [c for c in img_msg.chain if isinstance(c, AstrImage)][0]
                raw_file = unquote(img_comp.file.replace("file:///", "")) if img_comp.file.startswith("file:///") else img_comp.file
                sent_path = Path(raw_file)
                self.assertTrue(sent_path.is_file())
                with PILImage.open(sent_path) as final_img:
                    self.assertEqual(final_img.size, (1200, 1600))

                # 3. 改图未带原图 -> QQ 与微信分别提示发图方式且不耗额
                ev_edit_no_ref = FakeEvent(
                    platform="qq_official",
                    text="改图 把天空变蓝",
                    sender_id="owner_qq",
                    is_admin=True,
                    messages=[Plain("改图 把天空变蓝")],
                )
                self.assertTrue(flt.filter(ev_edit_no_ref, {}))
                await plugin.handle_image_harness(ev_edit_no_ref)
                self.assertTrue(ev_edit_no_ref.stopped)
                self.assertEqual(len(ev_edit_no_ref.sent), 1)
                self.assertIn("同一条消息", str(ev_edit_no_ref.sent[0].chain[0].text))

                ev_edit_wx_no_ref = FakeEvent(
                    platform="wechat_native",
                    text="改图 把天空变蓝",
                    sender_id="owner_wx",
                    is_admin=True,
                    messages=[Plain("改图 把天空变蓝")],
                )
                self.assertTrue(flt.filter(ev_edit_wx_no_ref, {}))
                await plugin.handle_image_harness(ev_edit_wx_no_ref)
                self.assertIn("引用", str(ev_edit_wx_no_ref.sent[0].chain[0].text))

                # 4. 改图支持 QQ 图文同发（图片在前/后均可）与微信引用原图 -> 均成功执行
                ref_img = tmp_path / "quoted.png"
                PILImage.new("RGB", (640, 800), (180, 190, 210)).save(ref_img)
                plugin._engine = ImageHarnessEngine(
                    client=FakeGeminiClient(scenario="pass_first"),
                    jobs_root=tmp_path / "jobs",
                )
                ev_edit_inline = FakeEvent(
                    platform="qq_official",
                    text="改图 动漫 把背景换成夜晚",
                    sender_id="owner_qq",
                    is_admin=True,
                    messages=[AstrImage.fromFileSystem(str(ref_img)), Plain("改图 动漫 把背景换成夜晚")],
                )
                self.assertTrue(flt.filter(ev_edit_inline, {}))
                await plugin.handle_image_harness(ev_edit_inline)
                self.assertTrue(ev_edit_inline.stopped)
                self.assertEqual(len(ev_edit_inline.sent), 2)

                ev_edit_ok = FakeEvent(
                    platform="wechat_native",
                    text="改图 动漫 把背景换成夜晚",
                    sender_id="owner_wx",
                    is_admin=True,
                    messages=[Reply(id="m1", chain=[Plain("[图片]")]), Plain("改图 动漫 把背景换成夜晚"), AstrImage.fromFileSystem(str(ref_img))],
                )
                self.assertTrue(flt.filter(ev_edit_ok, {}))
                await plugin.handle_image_harness(ev_edit_ok)
                self.assertTrue(ev_edit_ok.stopped)
                self.assertEqual(len(ev_edit_ok.sent), 2)

        asyncio.run(_run())

    def test_help_permission_gate_and_config_error_redaction(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                flt = ImageHarnessFilter()
                secret_help = "内部自定义帮助说明-SECRET-9988"

                # 1. owner_only=True 时，普通用户发「生图帮助」与「改图」均在验权阶段被拦截，不回发 help_text 也不提前提取参考图
                plugin_owner = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": True,
                        "help_text": secret_help,
                        "shared_state_db": str(tmp_path / "owner.db"),
                        "jobs_root": str(tmp_path / "jobs"),
                    },
                )
                ev_help_denied = FakeEvent(
                    platform="qq_official",
                    text="生图帮助",
                    sender_id="normal_u1",
                    group_id="G1",
                    is_admin=False,
                    at_wake=True,
                )
                self.assertTrue(flt.filter(ev_help_denied, {}))
                await plugin_owner.handle_image_harness(ev_help_denied)
                self.assertTrue(ev_help_denied.stopped)
                denied_txt = str(ev_help_denied.sent[0].chain[0].text)
                self.assertIn("管理员", denied_txt)
                self.assertNotIn(secret_help, denied_txt)

                with patch("astrbot_plugin_image_studio.main.extract_reference_images") as mock_extract:
                    ev_edit_denied = FakeEvent(
                        platform="qq_official",
                        text="改图 把天空变蓝",
                        sender_id="normal_u1",
                        group_id="G1",
                        is_admin=False,
                        at_wake=True,
                    )
                    self.assertTrue(flt.filter(ev_edit_denied, {}))
                    await plugin_owner.handle_image_harness(ev_edit_denied)
                    mock_extract.assert_not_called()
                    self.assertIn("管理员", str(ev_edit_denied.sent[0].chain[0].text))

                # 2. 白名单模式下：未入白名单的群/私聊均看不到 help_text；入白名单的可正常查看
                plugin_acl = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": False,
                        "admin_user_ids": ["extra_admin"],
                        "allowed_groups": ["G_OK"],
                        "allowed_users": ["U_OK"],
                        "help_text": secret_help,
                        "vlm_provider": "openai_compat",
                        "vlm_api_base": "https://private-relay.internal.example/v1",
                        "image_provider": "codex_subscription",
                        "codex_path": str(tmp_path / "secret_dir" / "missing_codex.exe"),
                        "shared_state_db": str(tmp_path / "acl.db"),
                        "jobs_root": str(tmp_path / "jobs"),
                    },
                )
                for ev_bad in (
                    FakeEvent(platform="qq_official", text="生图帮助", sender_id="u1", group_id="G_NO", is_admin=False, at_wake=True),
                    FakeEvent(platform="qq_official", text="生图帮助", sender_id="U_NO", group_id="", is_admin=False),
                ):
                    self.assertTrue(flt.filter(ev_bad, {}))
                    await plugin_acl.handle_image_harness(ev_bad)
                    self.assertNotIn(secret_help, str(ev_bad.sent[0].chain[0].text))

                for ev_ok in (
                    FakeEvent(platform="qq_official", text="生图帮助", sender_id="u1", group_id="G_OK", is_admin=False, at_wake=True),
                    FakeEvent(platform="qq_official", text="生图帮助", sender_id="U_OK", group_id="", is_admin=False),
                ):
                    self.assertTrue(flt.filter(ev_ok, {}))
                    await plugin_acl.handle_image_harness(ev_ok)
                    self.assertEqual(str(ev_ok.sent[0].chain[0].text), secret_help)

                # 3. 自定义网关缺少 Key 时：群聊（含管理员在群里）和普通私聊一律只收通用提示，不泄露网关域名/配置字段；
                #    仅管理员私聊（含 admin_user_ids）收到字段级排障提示，但仍不回显私人网关域名，完整主机名仅进后台日志
                with patch.dict(os.environ, {}, clear=True), patch("astrbot_plugin_image_studio.main.logger") as mock_log:
                    for ev_masked in (
                        FakeEvent(platform="qq_official", text="生图 咖啡海报", sender_id="u1", group_id="G_OK", is_admin=False, at_wake=True),
                        FakeEvent(platform="qq_official", text="生图 咖啡海报", sender_id="owner_1", group_id="G_OK", is_admin=True, at_wake=True),
                        FakeEvent(platform="qq_official", text="生图 咖啡海报", sender_id="U_OK", group_id="", is_admin=False),
                    ):
                        self.assertTrue(flt.filter(ev_masked, {}))
                        await plugin_acl.handle_image_harness(ev_masked)
                        reply_txt = str(ev_masked.sent[0].chain[0].text)
                        self.assertIn("配置异常", reply_txt)
                        self.assertNotIn("private-relay.internal.example", reply_txt)
                        self.assertNotIn("vlm_api_key", reply_txt)

                    ev_admin_dm = FakeEvent(
                        platform="qq_official",
                        text="生图 咖啡海报",
                        sender_id="extra_admin",
                        group_id="",
                        is_admin=False,
                    )
                    self.assertTrue(flt.filter(ev_admin_dm, {}))
                    await plugin_acl.handle_image_harness(ev_admin_dm)
                    dm_txt = str(ev_admin_dm.sent[0].chain[0].text)
                    self.assertIn("vlm_api_key", dm_txt)
                    self.assertNotIn("private-relay.internal.example", dm_txt)
                    self.assertTrue(
                        any("private-relay.internal.example" in str(call.args) for call in mock_log.warning.call_args_list)
                    )

                # 4. Codex 路径错误时：群聊只收通用提示，管理员私聊收到 codex_path 提示但不泄露绝对路径，路径仅记后台日志
                from astrbot_plugin_image_studio.codex_sub_image import resolve_codex_cli

                class _FakeCodexPathClient(FakeGeminiClient):
                    async def generate_image(self, **kwargs):
                        resolve_codex_cli(str(tmp_path / "secret_dir" / "missing_codex.exe"))

                plugin_acl._engine = ImageHarnessEngine(
                    client=_FakeCodexPathClient(scenario="pass_first"),
                    jobs_root=tmp_path / "jobs",
                )
                plugin_acl._engine_sig = plugin_acl._engine_config_signature()
                with patch("astrbot_plugin_image_studio.main.logger") as mock_log:
                    ev_grp_codex = FakeEvent(
                        platform="qq_official",
                        text="生图 动漫 夕阳海滨少女",
                        sender_id="u2",
                        group_id="G_OK",
                        is_admin=False,
                        at_wake=True,
                    )
                    self.assertTrue(flt.filter(ev_grp_codex, {}))
                    await plugin_acl.handle_image_harness(ev_grp_codex)
                    grp_err = str(ev_grp_codex.sent[-1].chain[0].text)
                    self.assertIn("配置异常", grp_err)
                    self.assertNotIn("secret_dir", grp_err)
                    self.assertNotIn("codex_path", grp_err)

                    ev_dm_codex = FakeEvent(
                        platform="qq_official",
                        text="生图 动漫 夕阳海滨少女",
                        sender_id="owner_1",
                        group_id="",
                        is_admin=True,
                    )
                    self.assertTrue(flt.filter(ev_dm_codex, {}))
                    await plugin_acl.handle_image_harness(ev_dm_codex)
                    dm_err = str(ev_dm_codex.sent[-1].chain[0].text)
                    self.assertIn("codex_path", dm_err)
                    self.assertNotIn("secret_dir", dm_err)
                    self.assertNotIn("missing_codex.exe", dm_err)
                    self.assertTrue(
                        any("missing_codex.exe" in str(call.args) for call in mock_log.warning.call_args_list)
                    )

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
