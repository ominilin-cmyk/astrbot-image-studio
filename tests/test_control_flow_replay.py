"""L3 控制流、成本不变量、双模式 PPT 健壮性与隐私安全遥测回放测试。"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.metrics import MetricsLogger  # noqa: E402
from astrbot_plugin_image_studio.providers import ProviderAPIError, ProviderConfigError  # noqa: E402


def _png(color=(220, 210, 200), size=(320, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class ControlFlowReplayTests(unittest.TestCase):
    def test_metrics_logger_strict_privacy_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ml = MetricsLogger(data_dir, enabled=True)
            ml.record({
                "mode": "generate",
                "domain": "general",
                "prompt": "严禁落盘的私密提示词",
                "user_id": "secret_user_123",
                "group_id": "secret_group_456",
                "paid_image_calls": 1,
                "status": "PASS",
            })
            raw = (data_dir / "metrics.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("私密提示词", raw)
            self.assertNotIn("secret_user_123", raw)
            self.assertNotIn("secret_group_456", raw)
            obj = json.loads(raw.strip())
            self.assertEqual(obj["mode"], "generate")
            self.assertEqual(obj["paid_image_calls"], 1)

    def test_editable_ppt_cover_fallback_excludes_safety_and_config_errors(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                # 1. 上游瞬态报错 -> 渐变封面兜底成功，且 split_image_text 不复用假封面
                class _TransientCoverErrClient:
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "封面兜底测试",
                                "cover_bg_prompt": "现代空间",
                                "content_images": [],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面", "items": []},
                                    {"layout": "split_image_text", "title": "内页", "items": [{"heading": "要点1", "bullets": ["内容A"]}]},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        raise ProviderAPIError("upstream 503", status=503)

                ml = MetricsLogger(Path(tmp) / "data", enabled=True)
                eng = ImageHarnessEngine(client=_TransientCoverErrClient(), jobs_root=Path(tmp) / "jobs", metrics_logger=ml)
                res = await eng.run(HarnessRequest(prompt="测试方案 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))
                self.assertEqual(res.selected_version, "fallback")
                self.assertTrue(res.final_pptx_path and res.final_pptx_path.is_file())
                self.assertIn("渐变封面兜底", res.user_notice)

                # 2. 安全拦截绝不兜底
                class _SafetyCoverErrClient(_TransientCoverErrClient):
                    async def generate_image(self, **kw):
                        raise ProviderAPIError("safety blocked", safety_blocked=True)

                eng_s = ImageHarnessEngine(client=_SafetyCoverErrClient(), jobs_root=Path(tmp) / "jobs2")
                with self.assertRaises(ProviderAPIError):
                    await eng_s.run(HarnessRequest(prompt="测试方案 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))

                # 3. 配置错误绝不兜底
                class _CfgCoverErrClient(_TransientCoverErrClient):
                    async def generate_image(self, **kw):
                        raise ProviderConfigError("missing key")

                eng_c = ImageHarnessEngine(client=_CfgCoverErrClient(), jobs_root=Path(tmp) / "jobs3")
                with self.assertRaises(ProviderConfigError):
                    await eng_c.run(HarnessRequest(prompt="测试方案 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))

        asyncio.run(_run())

    def test_visual_ppt_partial_page_skip_and_all_fail_raises(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                calls = 0

                class _PartialVisualClient:
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "整图测试",
                                "slides": [
                                    {"title": "第1页", "image_prompt": "画面1"},
                                    {"title": "第2页", "image_prompt": "画面2"},
                                    {"title": "第3页", "image_prompt": "画面3"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal calls
                        calls += 1
                        if calls == 2:
                            raise ProviderAPIError("page 2 timeout", status=504)
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_PartialVisualClient(), jobs_root=Path(tmp) / "jobs")
                res = await eng.run(HarnessRequest(prompt="测试 3页", mode="ppt", ppt_mode="visual_slide_pptx", ppt_pages=3))
                self.assertTrue(res.final_pptx_path and res.final_pptx_path.is_file())
                self.assertIn("第 2 页", res.user_notice)

                # 全部页失败必须抛异常（防止 slide_imgs[0] 越界）
                class _AllFailClient(_PartialVisualClient):
                    async def generate_image(self, **kw):
                        raise ProviderAPIError("all down", status=503)

                eng_fail = ImageHarnessEngine(client=_AllFailClient(), jobs_root=Path(tmp) / "jobs2")
                with self.assertRaises(ProviderAPIError):
                    await eng_fail.run(HarnessRequest(prompt="测试 2页", mode="ppt", ppt_mode="visual_slide_pptx", ppt_pages=2))

        asyncio.run(_run())

    def test_s2_edit_v0_local_and_job_budget_and_structured_hard_items(self) -> None:
        """S2：结构化 hard_fail_items 不污染提示词、edit-v0 按开关分流、JobBudget 令牌原子扣减。"""
        from astrbot_plugin_image_studio.harness import JobBudget, _hard_texts, _normalize_hard_items

        norm = _normalize_hard_items([{"item": "右手六指", "scope": "local", "fix": "改为自然五指"}, "背景杂乱"])
        self.assertEqual(len(norm), 2)
        self.assertEqual(norm[0]["scope"], "local")
        self.assertEqual(norm[1]["scope"], "global")
        self.assertEqual(_hard_texts(norm), ["右手六指", "背景杂乱"])

        # 预算令牌：总计 2、主图预留 1 -> 非主图最多拿 1，主图可拿预留的 1
        b = JobBudget(paid_retries_left=2, reserved_primary_retries=1)
        self.assertTrue(b.try_consume_retry(is_primary=False))
        self.assertFalse(b.try_consume_retry(is_primary=False))
        self.assertTrue(b.try_consume_retry(is_primary=True))
        self.assertFalse(b.try_consume_retry(is_primary=True))

        # edit-v0 仅在局部硬错 + 支持编辑 + 后端在白名单时触发
        async def _run_edit_v0() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                img_calls: list[dict] = []

                class _EditV0Client:
                    class _Cfg:
                        class _Img:
                            provider = "openrouter_images"
                        image = _Img()
                        image_model = "openai/gpt-image-2.6-sunburst"
                    config = _Cfg()

                    def supports_edit_v0(self, model=None) -> bool:
                        return True

                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(
                                data={"passed": False, "hard_fail_items": [{"item": "右手六指", "scope": "local", "fix": "改为自然五指"}]},
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        return JsonGenResult(
                            data={"safety_blocked": False, "final_image_prompt": "少女握笔画画", "expected_visible_texts": []},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        img_calls.append(kw)
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_EditV0Client(), jobs_root=Path(tmp) / "jobs")
                res = await eng.run(HarnessRequest(prompt="少女握笔画画", edit_v0_enabled_providers=("openrouter_images",)))
                self.assertEqual(len(img_calls), 2)
                self.assertTrue(img_calls[1]["reference_images"])  # 以 v0 为基底
                self.assertEqual(res.v0_verdict["retry_strategy"], "edit_v0_local")

        asyncio.run(_run_edit_v0())

    def test_p1_4_budget_in_sem_and_p2_1_p2_2_p2_3(self) -> None:
        import time

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                # 1. P1-4：信号量内部时间预算检查生效（前2页耗时后剩余时间不足，后2页被跳过不付费）
                paid_calls = 0

                class _SlowVisualClient:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0  # need = 31.0s

                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "预算测试",
                                "slides": [{"title": f"页{i}", "image_prompt": f"图{i}"} for i in range(1, 5)],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal paid_calls
                        paid_calls += 1
                        await asyncio.sleep(0.18)
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.18, model="img", usage={})

                eng_b = ImageHarnessEngine(client=_SlowVisualClient(), jobs_root=Path(tmp) / "jobs_b")
                # 初始剩余 31.10s >= 31.0s，前两页并发跑完 0.18s 后剩余 30.92s < 31.0s，后两页拿锁后应被跳过
                res_b = await eng_b.run(
                    HarnessRequest(
                        prompt="预算测试 4页",
                        mode="ppt",
                        ppt_mode="visual_slide_pptx",
                        ppt_pages=4,
                        enable_critic=False,
                        deadline_ts=time.monotonic() + 31.10,
                    )
                )
                self.assertEqual(paid_calls, 2, f"后2页应在信号量内因预算不足跳过，实际付费 {paid_calls}")
                self.assertTrue(res_b.final_pptx_path and res_b.final_pptx_path.is_file())

                # 2. P2-2：主图直通后归还预留令牌，内页配图可拿到重试令牌；且付费总数 <= 图数 + 1
                ed_paid = 0

                class _PrimaryReleaseClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        usr_p = str(kw.get("user_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            if "内页配图" in usr_p:
                                return JsonGenResult(
                                    data={"passed": False, "hard_fail_items": [{"item": "主体畸形", "scope": "global", "fix": "重绘"}]},
                                    elapsed_sec=0.01, model="m", usage={},
                                )
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "预留归还测试",
                                "cover_bg_prompt": "现代空间",
                                "content_images": [{"id": "img_1", "caption": "内页图", "prompt": "产品特写"}],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面", "items": []},
                                    {"layout": "split_image_text", "title": "内页", "image_id": "img_1", "items": []},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal ed_paid
                        ed_paid += 1
                        if "产品特写" in str(kw.get("prompt") or ""):
                            await asyncio.sleep(0.05)  # 让封面先直通并释放预留
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng_r = ImageHarnessEngine(client=_PrimaryReleaseClient(), jobs_root=Path(tmp) / "jobs_r")
                await eng_r.run(HarnessRequest(prompt="测试 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))
                self.assertEqual(ed_paid, 3)  # 封面 1 + 内页 v0 1 + 内页 v1 1

                # 3. P2-3：封面安全拦截抛错时立即取消内页未完成任务，避免继续付费
                asset_paid = 0

                class _CancelClient:
                    async def generate_json(self, **kw):
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "取消测试",
                                "cover_bg_prompt": "封面",
                                "content_images": [{"id": "img_1", "caption": "内页图", "prompt": "内页延迟"}],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面", "items": []},
                                    {"layout": "split_image_text", "title": "内页", "image_id": "img_1", "items": []},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal asset_paid
                        if "内页延迟" in str(kw.get("prompt") or ""):
                            await asyncio.sleep(0.3)
                            asset_paid += 1
                            return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                        raise ProviderAPIError("safety blocked", safety_blocked=True)

                eng_c = ImageHarnessEngine(client=_CancelClient(), jobs_root=Path(tmp) / "jobs_c")
                with self.assertRaises(ProviderAPIError):
                    await eng_c.run(HarnessRequest(prompt="测试 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))
                self.assertEqual(asset_paid, 0, "封面安全拦截后应立即取消内页任务，不得继续付费")

                # 4. P2-1：Compare 新 schema 下 target_defects 为空时回落按总硬错数判 v1 胜
                class _CmpClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        self.last_sys = sys_p
                        return JsonGenResult(
                            data={
                                "image_a": {"target_defects_present": [], "other_hard_errors": ["严重穿帮"]},
                                "image_b": {"target_defects_present": [], "other_hard_errors": []},
                                "summary": "ok",
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                c_cli = _CmpClient()
                eng_cmp = ImageHarnessEngine(client=c_cli, jobs_root=Path(tmp) / "jobs_cmp")
                jdir = Path(tmp) / "jobs_cmp" / "j1"
                jdir.mkdir(parents=True)
                p0, p1 = jdir / "v0.png", jdir / "v1.png"
                p0.write_bytes(_png())
                p1.write_bytes(_png())
                # 固定随机序使 order=["v0","v1"]
                import astrbot_plugin_image_studio.harness as hmod

                orig_rng = hmod._SYS_RNG
                class _ZeroRng:
                    def random(self) -> float:
                        return 0.1
                hmod._SYS_RNG = _ZeroRng()
                try:
                    _, winner, rep = await eng_cmp._compare_v0_v1(
                        job_dir=jdir, tag="t", v0_path=p0, v1_path=p1,
                        clean_refs=[], expected_texts=[], text_free=False,
                        user_prompt="测试", timings={}, target_defects=[],
                    )
                finally:
                    hmod._SYS_RNG = orig_rng
                self.assertEqual(winner, "v1")
                self.assertIn("双图硬错对比裁判", c_cli.last_sys)

        asyncio.run(_run())

    def test_r4_inner_page_safety_and_config_abort_all_and_preserve_last_job(self) -> None:
        """R4：内页安全拦截/配置错误必须终止整单、取消排队与在途任务、0 交付且不推进 last_job。"""
        from types import SimpleNamespace
        from astrbot.api.message_components import Plain
        from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin

        class _FakeEvent:
            def __init__(self, text: str):
                self._text = text
                self.is_at_or_wake_command = True
                self._messages = [Plain(text)]
                self.message_obj = SimpleNamespace(raw_message={})
                self._extras = {}
                self.stopped = False
                self.sent = []
            def get_platform_name(self): return "qq_official"
            def get_sender_id(self): return "u1"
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

        async def _run_case(err_factory, expected_substr: str) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True, "owner_only": False, "allowed_users": ["*"],
                        "user_cooldown_sec": 0, "global_daily_limit": 20, "max_concurrency": 1,
                        "shared_state_db": str(tp / "state.db"), "jobs_root": str(tp / "jobs"),
                    },
                )
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u1", job_id="job_old", job_dir_name="job_old",
                    render_track="editable_pptx", ttl_sec=1800,
                )
                cover_cancelled = False
                asset2_called = 0
                cover_started = asyncio.Event()
                release_cover = asyncio.Event()

                class _InnerFatalClient:
                    def min_image_timeout_sec(self) -> float: return 1.0
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "R4内页终止",
                                "cover_bg_prompt": "封面慢任务",
                                "content_images": [
                                    {"id": "img_1", "caption": "图1", "prompt": "内页1致命"},
                                    {"id": "img_2", "caption": "图2", "prompt": "内页2排队"},
                                ],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "页2", "image_id": "img_1"},
                                    {"layout": "metrics_big_numbers", "title": "页3"},
                                    {"layout": "split_image_text", "title": "页4", "image_id": "img_2"},
                                    {"layout": "timeline_or_closing", "title": "结语"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal cover_cancelled, asset2_called
                        p = str(kw.get("prompt") or "")
                        if "封面慢任务" in p:
                            cover_started.set()
                            try:
                                await release_cover.wait()
                            except asyncio.CancelledError:
                                cover_cancelled = True
                                raise
                            return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                        if "内页1致命" in p:
                            await cover_started.wait()
                            raise err_factory()
                        if "内页2排队" in p:
                            asset2_called += 1
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_InnerFatalClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("@bot 生成PPT R4测试 5页")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)

                self.assertTrue(cover_cancelled, "封面慢任务应被取消退出")
                self.assertEqual(asset2_called, 0, "排队中的第 2 张内页不得发起请求")
                has_file = any(getattr(c, "file", None) for m in ev.sent for c in (getattr(m, "chain", None) or []))
                self.assertFalse(has_file, "内页致命错误绝不得发送 PPTX 文件")
                joined = "\n".join(str(getattr(c, "text", "")) for m in ev.sent for c in (getattr(m, "chain", None) or []))
                self.assertIn(expected_substr, joined)
                lj = plugin.policy_store.get_last_job("qq_official:dm:u1")
                self.assertIsNotNone(lj)
                assert lj is not None
                self.assertEqual(lj["job_id"], "job_old")
                self.assertEqual(plugin.policy_store.get_image_attempt_usage()["reserved"], 0)

        async def _run_visual_and_sublayer() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                p3_called = 0
                p1_started = asyncio.Event()
                p1_cancelled = False

                class _VisualFatalClient:
                    async def generate_json(self, **kw):
                        return JsonGenResult(
                            data={
                                "safety_blocked": False, "deck_title": "整图R4",
                                "slides": [
                                    {"title": "P1", "image_prompt": "V1慢"},
                                    {"title": "P2", "image_prompt": "V2致命"},
                                    {"title": "P3", "image_prompt": "V3排队"},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        nonlocal p3_called, p1_cancelled
                        p = str(kw.get("prompt") or "")
                        if "V1慢" in p:
                            p1_started.set()
                            try:
                                await asyncio.sleep(5)
                            except asyncio.CancelledError:
                                p1_cancelled = True
                                raise
                        if "V2致命" in p:
                            await p1_started.wait()
                            raise ProviderAPIError("safety blocked", safety_blocked=True)
                        if "V3排队" in p:
                            p3_called += 1
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng_v = ImageHarnessEngine(client=_VisualFatalClient(), jobs_root=Path(tmp) / "jobs_v")
                with self.assertRaises(ProviderAPIError):
                    await eng_v.run(HarnessRequest(prompt="整图R4 3页", mode="ppt", ppt_mode="visual_slide_pptx", ppt_pages=3))
                self.assertTrue(p1_cancelled)
                self.assertEqual(p3_called, 0)

            for exc_obj in (ProviderAPIError("critic blocked", safety_blocked=True), ProviderConfigError("bad cfg")):
                with tempfile.TemporaryDirectory() as tmp:
                    class _CriticFatalClient:
                        async def generate_json(self, **kw):
                            if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                                raise exc_obj
                            return JsonGenResult(
                                data={"safety_blocked": False, "final_image_prompt": "画面", "expected_visible_texts": []},
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        async def generate_image(self, **kw):
                            return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                    eng_f = ImageHarnessEngine(client=_CriticFatalClient(), jobs_root=Path(tmp) / "jobs_f")
                    with self.assertRaises(type(exc_obj)):
                        await eng_f.run(HarnessRequest(prompt="普通测试"))

            with tempfile.TemporaryDirectory() as tmp:
                class _CriticTransientClient:
                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            raise ProviderAPIError("timeout 504", status=504)
                        return JsonGenResult(
                            data={"safety_blocked": False, "final_image_prompt": "画面", "expected_visible_texts": []},
                            elapsed_sec=0.01, model="m", usage={},
                        )
                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng_ok = ImageHarnessEngine(client=_CriticTransientClient(), jobs_root=Path(tmp) / "jobs_ok")
                res_ok = await eng_ok.run(HarnessRequest(prompt="普通测试"))
                self.assertEqual(res_ok.selected_version, "v0")
                self.assertTrue(res_ok.final_image_path and res_ok.final_image_path.is_file())

        asyncio.run(_run_case(lambda: ProviderAPIError("safety blocked", safety_blocked=True), "安全"))
        asyncio.run(_run_case(lambda: ProviderConfigError("missing key"), "missing key"))
        asyncio.run(_run_visual_and_sublayer())


if __name__ == "__main__":
    unittest.main()
