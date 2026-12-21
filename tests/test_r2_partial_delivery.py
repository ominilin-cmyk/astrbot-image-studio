"""R2 专项端到端测试：PPT 部分完成提醒、规划少页停止、空大纲拒绝、提醒失败隔离与微信投递边界。"""
from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from pptx import Presentation

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot.api.message_components import Plain  # noqa: E402
from astrbot_plugin_image_studio.delivery import DeliveryUnconfirmedError  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.providers import ProviderAPIError  # noqa: E402


def _png(color=(180, 200, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeEvent:
    def __init__(self, platform: str, text: str, sender_id: str = "u1"):
        self._platform = platform
        self._text = text
        self._sender = sender_id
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
    def is_admin(self): return True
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


def _sent_files(ev: _FakeEvent) -> list[str]:
    out = []
    for m in ev.sent:
        for c in (getattr(m, "chain", None) or []):
            f = getattr(c, "file", None)
            if f:
                out.append(str(f))
    return out


class TestR2PartialDelivery(unittest.TestCase):
    def _make_plugin(self, tp: Path) -> ImageHarnessPlugin:
        return ImageHarnessPlugin(
            SimpleNamespace(),
            config={
                "enabled": True, "owner_only": False, "allowed_users": ["*"],
                "user_cooldown_sec": 0, "global_daily_limit": 30, "max_concurrency": 1,
                "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
            },
        )

    def test_01_visual_3_pages_p2_timeout_qq_and_weixin_oc(self):
        async def _run(platform: str):
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)

                class _P2TimeoutClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False, "deck_title": "缺页验证",
                                "slides": [
                                    {"title": "第1页", "image_prompt": "IMG_P1", "speaker_notes": "NOTE_PAGE_1"},
                                    {"title": "第2页", "image_prompt": "IMG_P2", "speaker_notes": "NOTE_PAGE_2"},
                                    {"title": "第3页", "image_prompt": "IMG_P3", "speaker_notes": "NOTE_PAGE_3"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        p = str(kw.get("prompt") or "")
                        if "IMG_P2" in p:
                            raise ProviderAPIError("timeout", status=504)
                        col = (255, 0, 0) if "IMG_P1" in p else (0, 0, 255)
                        return ImageGenResult(image_bytes=_png(col), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_P2TimeoutClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent(platform, "@bot 生成PPT 缺页测试 3页 整图版")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)

                files = _sent_files(ev)
                self.assertEqual(len(files), 1)
                prs = Presentation(files[0])
                self.assertEqual(len(prs.slides), 2)
                self.assertEqual(prs.slides[0].notes_slide.notes_text_frame.text.strip(), "NOTE_PAGE_1")
                self.assertEqual(prs.slides[1].notes_slide.notes_text_frame.text.strip(), "NOTE_PAGE_3")

                joined = "\n".join(_sent_texts(ev))
                self.assertIn("原计划 3 页，已交付 2 页", joined)
                self.assertIn("原第 2 页", joined)
                self.assertIsNotNone(plugin.policy_store.get_last_job(f"{platform}:dm:u1"))

        asyncio.run(_run("qq_official"))
        asyncio.run(_run("weixin_oc"))

    def test_02_all_fail_no_empty_file_and_plan_incomplete_stops_before_gen(self):
        async def _run():
            # 1. 全部页失败不发空文件，不推进 last_job
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_keep", job_dir_name="job_keep",
                    render_track="editable_pptx", ttl_sec=1800,
                )
                class _AllFailClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        return JsonGenResult(
                            data={"safety_blocked": False, "deck_title": "全挂", "slides": [{"title": f"P{i}", "image_prompt": f"I{i}"} for i in range(1, 4)]},
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        raise ProviderAPIError("timeout", status=504)
                plugin._engine = ImageHarnessEngine(client=_AllFailClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 全挂测试 3页 整图版")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_sent_files(ev), [])
                self.assertEqual(plugin.policy_store.get_last_job("qq_official:dm:u1")["job_id"], "job_keep")

            # 2. 规划少页（6->3 / 10->上限6仅规4）与空大纲 -> 0 次生图并说明差额
            for cmd, ret_slides, expect_words in [
                ("@bot 生成PPT 方案 6页", [{"layout": "title_cover", "title": f"P{i}"} for i in range(1, 4)], ("6", "3", "3")),
                ("@bot 生成PPT 方案 10页 整图版", [{"title": f"P{i}", "image_prompt": f"I{i}"} for i in range(1, 5)], ("6", "4", "2")),
                ("@bot 生成PPT 方案", [], ("为空", "未发起任何生图请求")),
            ]:
                with tempfile.TemporaryDirectory() as tmp:
                    tp = Path(tmp)
                    plugin = self._make_plugin(tp)
                    gen_calls = 0
                    class _ShortPlanClient:
                        async def generate_json(self, **kw):
                            return JsonGenResult(data={"safety_blocked": False, "deck_title": "少页", "slides": ret_slides}, elapsed_sec=0.01, model="m", usage={})
                        async def generate_image(self, **kw):
                            nonlocal gen_calls
                            gen_calls += 1
                            return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                    plugin._engine = ImageHarnessEngine(client=_ShortPlanClient(), jobs_root=tp / "jobs")
                    ev = _FakeEvent("qq_official", cmd)
                    self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                    self.assertEqual(gen_calls, 0, f"{cmd} 规划不足时必须 0 次生图")
                    self.assertEqual(_sent_files(ev), [])
                    joined = "\n".join(_sent_texts(ev))
                    for w in expect_words:
                        self.assertIn(w, joined, f"{cmd} 回复缺少 {w}: {joined}")

        asyncio.run(_run())

    def test_03_notify_failure_isolated_and_delivery_unconfirmed(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)

                class _P2TimeoutClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False, "deck_title": "提醒失败隔离",
                                "slides": [
                                    {"title": "P1", "image_prompt": "IMG_P1", "speaker_notes": "N1"},
                                    {"title": "P2", "image_prompt": "IMG_P2", "speaker_notes": "N2"},
                                    {"title": "P3", "image_prompt": "IMG_P3", "speaker_notes": "N3"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        if "IMG_P2" in str(kw.get("prompt") or ""):
                            raise ProviderAPIError("timeout", status=504)
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_P2TimeoutClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 提醒测试 3页 整图版")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))

                send_file_count = 0
                real_send_text = None
                import astrbot_plugin_image_studio.main as mmod
                real_send_text = mmod.send_text
                real_send_file = mmod.send_final_file

                async def _count_file(*a, **kw):
                    nonlocal send_file_count
                    send_file_count += 1
                    return await real_send_file(*a, **kw)

                async def _fail_only_partial_notice(event_obj, text):
                    if "原计划 3 页" in str(text):
                        raise RuntimeError("notify send failed")
                    return await real_send_text(event_obj, text)

                with patch.object(mmod, "send_final_file", side_effect=_count_file), patch.object(mmod, "send_text", side_effect=_fail_only_partial_notice):
                    await plugin.handle_image_harness(ev)

                self.assertEqual(send_file_count, 1, "提醒失败严禁重发成品文件")
                self.assertIsNotNone(plugin.policy_store.get_last_job("qq_official:dm:u1"))

            # DeliveryUnconfirmedError：不重发不退费，推进 last_job
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)
                class _OkClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "deck_title": "回执不明", "slides": [{"title": "P1", "image_prompt": "I1"}]},
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_OkClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 回执不明 1页 整图版")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                import astrbot_plugin_image_studio.main as mmod
                with patch.object(mmod, "send_final_file", side_effect=DeliveryUnconfirmedError("unknown")):
                    await plugin.handle_image_harness(ev)
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["used"], 1)
                self.assertIsNotNone(plugin.policy_store.get_last_job("qq_official:dm:u1"))

        asyncio.run(_run())

    def test_04_editable_missing_visual_and_complete_no_extra_notice(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)
                class _MissingVisualClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False, "deck_title": "缺配图",
                                "cover_bg_prompt": "封面ok",
                                "content_images": [{"id": "img_1", "caption": "配图1", "prompt": "配图超时"}],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1"},
                                    {"layout": "timeline_or_closing", "title": "结束"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        if "配图超时" in str(kw.get("prompt") or ""):
                            raise ProviderAPIError("timeout", status=504)
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_MissingVisualClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 缺配图 3页")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(len(_sent_files(ev)), 1)
                joined = "\n".join(_sent_texts(ev))
                self.assertIn("第 2 页", joined)
                self.assertIn("配图生成失败", joined)

                # 完整成功无额外提醒（仅 1 条开场提示 + 0 条部分完成提示）
                class _AllOkClient(_MissingVisualClient):
                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                plugin._engine = ImageHarnessEngine(client=_AllOkClient(), jobs_root=tp / "jobs2")
                ev_ok = _FakeEvent("qq_official", "@bot 生成PPT 完整 3页")
                self.assertTrue(ImageHarnessFilter().filter(ev_ok, {}))
                await plugin.handle_image_harness(ev_ok)
                self.assertEqual(len(_sent_files(ev_ok)), 1)
                self.assertEqual(len(_sent_texts(ev_ok)), 1)

        asyncio.run(_run())

    def test_05_editable_missing_visual_all_reasons_cover_fallback_and_notify_failure(self):
        """R2 二轮专项：清单缺失/空提示词/引用不匹配/生成失败/时间不足均明确提醒，且提醒失败不重发不退款不回退。"""
        import time as _time
        from astrbot_plugin_image_studio.harness import HarnessRequest

        async def _run():
            scenarios = [
                (
                    "清单缺失",
                    [],
                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1"},
                    False,
                    "配图清单缺失或引用编号不匹配",
                ),
                (
                    "提示词为空",
                    [{"id": "img_1", "caption": "空图", "prompt": "   "}],
                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1"},
                    False,
                    "配图提示词为空",
                ),
                (
                    "引用编号不匹配",
                    [{"id": "img_other", "caption": "错号", "prompt": "画面A"}],
                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_missing"},
                    False,
                    "配图清单缺失或引用编号不匹配",
                ),
                (
                    "未指定编号",
                    [{"id": "img_1", "caption": "有图", "prompt": "画面A"}],
                    {"layout": "split_image_text", "title": "配图页"},
                    False,
                    "未指定配图编号",
                ),
                (
                    "生成失败",
                    [{"id": "img_1", "caption": "坏图", "prompt": "FAIL_ASSET"}],
                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1"},
                    False,
                    "配图生成失败",
                ),
            ]
            for label, assets, split_slide, fail_cover, expected_kw in scenarios:
                with tempfile.TemporaryDirectory() as tmp:
                    tp = Path(tmp)
                    plugin = self._make_plugin(tp)

                    class _ScenarioClient:
                        def min_image_timeout_sec(self) -> float: return 1.0
                        async def generate_json(self, **kw):
                            if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                                return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                            return JsonGenResult(
                                data={
                                    "safety_blocked": False,
                                    "deck_title": f"场景_{label}",
                                    "cover_bg_prompt": "COVER_OK",
                                    "content_images": assets,
                                    "slides": [
                                        {"layout": "title_cover", "title": "封面"},
                                        split_slide,
                                        {"layout": "timeline_or_closing", "title": "结束"},
                                    ],
                                },
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        async def generate_image(self, *args, before_submit=None, **kw):
                            if before_submit is not None:
                                await before_submit()
                            p = str(kw.get("prompt") or "")
                            if fail_cover and "COVER_OK" in p:
                                raise ProviderAPIError("upstream 503", status=503)
                            if "FAIL_ASSET" in p:
                                raise ProviderAPIError("boom", status=500)
                            return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                    plugin._engine = ImageHarnessEngine(client=_ScenarioClient(), jobs_root=tp / "jobs")
                    ev = _FakeEvent("qq_official", f"@bot 生成PPT {label} 3页")
                    self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                    files = _sent_files(ev)
                    self.assertEqual(len(files), 1, f"{label} 应交付 1 份 PPTX")
                    prs = Presentation(str(files[0]))
                    self.assertEqual(len(prs.slides), 3)
                    joined = "\n".join(_sent_texts(ev))
                    self.assertIn("第 2 页", joined, label)
                    self.assertIn(expected_kw, joined, label)
                    self.assertIn("已使用封面图片替代", joined, label)

            # 时间预算不足跳过内页配图 + 封面渐变兜底组合
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)

                class _TightDeadlineClient:
                    def min_image_timeout_sec(self) -> float: return 50.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "时间不足",
                                "cover_bg_prompt": "COVER_FB",
                                "content_images": [{"id": "img_1", "caption": "图1", "prompt": "IMG_SKIP"}],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1"},
                                    {"layout": "timeline_or_closing", "title": "结束"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        raise ProviderAPIError("upstream 503", status=503)

                eng_t = ImageHarnessEngine(client=_TightDeadlineClient(), jobs_root=tp / "jobs")
                res_t = await eng_t.run(
                    HarnessRequest(
                        prompt="时间不足 3页",
                        mode="ppt",
                        ppt_mode="editable_pptx",
                        ppt_pages=3,
                        deadline_ts=_time.monotonic() + 10.0,
                    )
                )
                self.assertTrue(res_t.partial_completed)
                self.assertIn("渐变封面兜底", res_t.user_notice)
                self.assertIn("第 2 页", res_t.user_notice)
                self.assertIn("剩余时间不足已跳过", res_t.user_notice)
                self.assertIn("已自动切换为纯文字版式", res_t.user_notice)
                self.assertEqual(len(Presentation(str(res_t.final_pptx_path)).slides), 3)

            # 提醒发送失败：不重发文件、不重跑生图、不退费、last_job 不回退
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp)
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_old", job_dir_name="job_old",
                    render_track="editable_pptx", ttl_sec=1800,
                )
                img_calls = 0

                class _NoAssetClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "提醒失败隔离",
                                "cover_bg_prompt": "COVER_OK",
                                "content_images": [],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_missing"},
                                    {"layout": "timeline_or_closing", "title": "结束"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, *args, before_submit=None, **kw):
                        nonlocal img_calls
                        if before_submit is not None:
                            await before_submit()
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_NoAssetClient(), jobs_root=tp / "jobs")
                ev_nf = _FakeEvent("qq_official", "@bot 生成PPT 提醒失败隔离 3页")
                self.assertTrue(ImageHarnessFilter().filter(ev_nf, {}))
                from astrbot_plugin_image_studio.delivery import send_text as _orig_send_text
                async def _fail_notice_send(event, text):
                    if "已使用封面图片替代" in str(text):
                        raise RuntimeError("mock notify channel down")
                    return await _orig_send_text(event, text)

                with patch("astrbot_plugin_image_studio.main.send_text", side_effect=_fail_notice_send):
                    await plugin.handle_image_harness(ev_nf)

                self.assertEqual(len(_sent_files(ev_nf)), 1)
                self.assertEqual(img_calls, 1)
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["used"], 1)
                lj = plugin.policy_store.get_last_job("qq_official:dm:u1")
                assert lj is not None
                self.assertNotEqual(lj["job_id"], "job_old")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
