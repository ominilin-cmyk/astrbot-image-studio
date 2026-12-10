"""Phase 0a（v2.4.2）止血排雷回归测试：覆盖 12 项 P1 与 4 项 P2。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

PLUGIN_ROOT = ensure_plugin_package()
KB_ROOT = PLUGIN_ROOT / "visual_kb"

_kb_spec = importlib.util.spec_from_file_location("kb_router_phase0a", str(KB_ROOT / "kb_router.py"))
assert _kb_spec is not None and _kb_spec.loader is not None
kb_router = importlib.util.module_from_spec(_kb_spec)
_kb_spec.loader.exec_module(kb_router)

from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import (  # noqa: E402
    HarnessRequest,
    ImageHarnessEngine,
    _build_controlled_retry_prompt,
)
from astrbot_plugin_image_studio.optics_helper import compute_mirror_handedness  # noqa: E402
from astrbot_plugin_image_studio.policy import PolicyConfig, PolicyDenied, SharedPolicyStore  # noqa: E402


def _png_bytes(color: tuple[int, int, int] = (230, 220, 210), size: tuple[int, int] = (320, 420)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class Phase0aFixesTests(unittest.TestCase):
    def test_p1_01_and_05_explicit_style_and_safety_across_all_7_planners(self) -> None:
        """P1-① + P1-⑤：全 7 个 Planner 均含统一安全条款；未命中档案的显式风格优先且屏蔽默认档案冲突。"""
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]

        # 1) 5 个图 Planner 分支
        cases = [
            ("editable_poster", kb_router.match_and_activate("秋季音乐节海报", domain_override="poster", style_hint="水彩"), False, True),
            ("anime", kb_router.match_and_activate("动漫 樱花树下的少女", style_hint="水彩"), False, False),
            ("edit_refs", kb_router.match_and_activate("把背景换成海边", has_reference_image=True, style_hint="水彩"), True, False),
            ("general", kb_router.match_and_activate("窗台上的橘猫", style_hint="水彩"), False, False),
            ("poster", kb_router.match_and_activate("秋季音乐节海报", style_hint="水彩"), False, False),
        ]
        for label, act, has_refs, editable in cases:
            sys_p = engine._build_image_planner_sys(
                act,
                has_refs=has_refs,
                editable_poster=editable,
                enable_color_rules=True,
            )
            self.assertIn("safety_blocked", sys_p, f"{label} 缺 safety_blocked")
            self.assertIn("【内容安全检查】", sys_p, f"{label} 缺统一安全条款")
            self.assertIn("水彩", sys_p, f"{label} 丢失显式风格「水彩」")
            if label in ("editable_poster", "poster"):
                self.assertNotIn("【风格档案：", sys_p, f"{label} 未屏蔽冲突的默认风格档案块")
                self.assertNotIn("【色彩优先级 3 - 风格档案内置配色", sys_p, f"{label} 未屏蔽冲突的档案配色")

        # 命中内置档案如 风格:丝网印 时仍保留档案块
        act_hit = kb_router.match_and_activate("秋季音乐节海报", style_hint="丝网印")
        sys_hit = engine._build_image_planner_sys(act_hit, has_refs=False, editable_poster=False, enable_color_rules=True)
        self.assertIn("【风格档案：明快活力丝网印海报】", sys_hit)

        # 2) 2 个 PPT Planner 分支（visual_slide_pptx & editable_pptx）
        async def _run_ppt_checks() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                captured_sys: list[str] = []

                class _CapturePptClient:
                    async def generate_json(self, **kw):
                        captured_sys.append(str(kw.get("system_prompt") or ""))
                        return JsonGenResult(
                            data={"safety_blocked": True, "safety_reason": "test"},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                eng = ImageHarnessEngine(client=_CapturePptClient(), jobs_root=Path(tmp) / "jobs")
                await eng.run(HarnessRequest(prompt="城市商业方案", mode="ppt", ppt_mode="visual_slide_pptx", style_hint="水彩"))
                await eng.run(HarnessRequest(prompt="城市商业方案", mode="ppt", ppt_mode="editable_pptx", style_hint="水彩"))
                self.assertEqual(len(captured_sys), 2)
                for idx, sp in enumerate(captured_sys):
                    self.assertIn("【内容安全检查】", sp, f"PPT Planner #{idx} 缺统一安全条款")
                    self.assertIn("水彩", sp, f"PPT Planner #{idx} 丢失显式风格「水彩」")
                    self.assertNotIn("【风格档案：", sp, f"PPT Planner #{idx} 未屏蔽默认风格档案")

        asyncio.run(_run_ppt_checks())

    def test_p1_02_allowed_domains_prevents_ppt_leak(self) -> None:
        """P1-②：非 PPT 路径排除 ppt 域并在允许域内重取最高分。"""
        a1 = kb_router.match_and_activate("女孩在毕业典礼上演讲", allowed_domains={"general", "poster", "anime"})
        self.assertEqual(a1["domain"], "general")

        a2 = kb_router.match_and_activate("校园演讲比赛海报", allowed_domains={"general", "poster", "anime"})
        self.assertEqual(a2["domain"], "poster")

        async def _run_non_ppt() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                class _Stub:
                    async def generate_json(self, **kw):
                        return JsonGenResult(
                            data={"safety_blocked": True, "safety_reason": "stop"},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                eng = ImageHarnessEngine(client=_Stub(), jobs_root=Path(tmp) / "jobs")
                res = await eng.run(HarnessRequest(prompt="女孩在毕业典礼上演讲"))
                self.assertEqual(res.category, "general")

        asyncio.run(_run_non_ppt())

    def test_p1_03_and_10_critic_and_compare_receive_all_scaled_refs_and_text_free_order(self) -> None:
        """P1-③ + P1-⑩：无字+多参考图时 Critic 与 Compare 收到全部缩放参考图（≤768px）与准确图序。"""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                ref1 = tmp_path / "r1.png"
                ref2 = tmp_path / "r2.png"
                ref1.write_bytes(_png_bytes((200, 100, 100), (1400, 1000)))
                ref2.write_bytes(_png_bytes((100, 200, 100), (1200, 900)))
                critic_calls: list[dict] = []
                compare_calls: list[dict] = []

                class _MultiRefClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            critic_calls.append(kw)
                            return JsonGenResult(
                                data={"passed": False, "hard_fail_items": ["底图残留文字"], "retry_ops": {"replace": [], "append": ["移除残留文字"]}},
                                elapsed_sec=0.01,
                                model="m",
                                usage={},
                            )
                        if "双图硬错对比裁判" in sys_p:
                            compare_calls.append(kw)
                            return JsonGenResult(
                                data={"image_a_hard_errors": [], "image_b_hard_errors": ["文字"], "summary": "ok"},
                                elapsed_sec=0.01,
                                model="m",
                                usage={},
                            )
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净城市广场", "poster_spec": {"title": "艺术展"}},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_MultiRefClient(), jobs_root=tmp_path / "jobs")
                await eng.run(
                    HarnessRequest(
                        prompt="把这个海报做成可编辑的",
                        editable_poster=True,
                        reference_images=[ref1, ref2],
                        enable_v0_v1_compare=True,
                    )
                )
                self.assertEqual(len(critic_calls), 1)
                c_imgs = critic_calls[0]["images"]
                self.assertEqual(len(c_imgs), 3)  # 2 refs + v0
                for rp in c_imgs[:2]:
                    with Image.open(rp) as im:
                        self.assertLessEqual(max(im.size), 768)
                self.assertIn("前 2 张为原参考图", critic_calls[0]["system_prompt"])
                self.assertIn("允许含原文字", critic_calls[0]["system_prompt"])

                self.assertEqual(len(compare_calls), 1)
                self.assertEqual(len(compare_calls[0]["images"]), 4)  # 2 refs + A + B
                self.assertIn("前 2 张", compare_calls[0]["system_prompt"])

        asyncio.run(_run())

    def test_p1_04_ppt_content_images_filtered_by_raw_reference_and_target_cnt(self) -> None:
        """P1-④：可编辑 PPT 内页配图按原始 image_id 引用过滤且受 target_visual_cnt 截断。"""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                img_calls: list[str] = []

                class _PptClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "方案",
                                "cover_bg_prompt": "封面场景",
                                "content_images": [
                                    {"id": "unused_1", "caption": "未引用", "prompt": "未引用场景"},
                                    {"id": "../../escape", "caption": "被引用", "prompt": "被引用场景"},
                                    {"id": "extra_2", "caption": "超额", "prompt": "超额场景"},
                                ],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面", "items": []},
                                    {"layout": "split_image_text", "title": "内页", "image_id": "../../escape", "items": [{"heading": "要点", "bullets": ["内容"]}]},
                                ],
                            },
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                    async def generate_image(self, **kw):
                        img_calls.append(str(kw.get("prompt") or ""))
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_PptClient(), jobs_root=Path(tmp) / "jobs")
                await eng.run(HarnessRequest(prompt="测试主题 2页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=2))
                # 仅生成 1 张封面 + 1 张被引用配图 = 2 次，不生成 unused_1 和 extra_2
                self.assertEqual(len(img_calls), 2)
                self.assertIn("被引用场景", img_calls[1])

        asyncio.run(_run())

    def test_p1_07_controlled_rewrite_removed(self) -> None:
        """P1-⑦：移除 controlled_rewrite，仅传 single_retry_prompt 时走 fallback_append 保留原提示词。"""
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]
        act = kb_router.match_and_activate("一只橘猫在窗台晒太阳")
        critic_sys = engine._build_image_critic_sys(act, has_refs=False, text_free=False)
        self.assertNotIn("single_retry_prompt", critic_sys)
        self.assertNotIn("failed_items", critic_sys)

        rp, strat, lost = _build_controlled_retry_prompt(
            orig_prompt="温暖午后窗台上的橘猫插画，柔和自然光。",
            verdict={"hard_fail_items": ["尾巴多了一条"], "single_retry_prompt": "完全重写的赛博朋克机械猫。"},
            expected_texts=[],
            explicit_color_markers=[],
        )
        self.assertEqual(strat, "fallback_append")
        self.assertEqual(lost, [])
        self.assertIn("温暖午后窗台上的橘猫插画", rp)
        self.assertNotIn("赛博朋克机械猫", rp)

    def test_p1_08_compare_malformed_payload_falls_back_to_v1(self) -> None:
        """P1-⑧：_compare_v0_v1 响应缺键或非列表时统一 compare_degraded=True 交付 v1。"""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                class _MalformedCmpClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "双图硬错对比裁判" in sys_p:
                            return JsonGenResult(data={"summary": "缺键响应"}, elapsed_sec=0.01, model="m", usage={})
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(
                                data={"passed": False, "hard_fail_items": ["错字"], "retry_ops": {"replace": [], "append": ["修正错字"]}},
                                elapsed_sec=0.01,
                                model="m",
                                usage={},
                            )
                        return JsonGenResult(
                            data={"safety_blocked": False, "final_image_prompt": "咖啡海报", "expected_visible_texts": ["咖啡"]},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_MalformedCmpClient(), jobs_root=Path(tmp) / "jobs")
                res = await eng.run(HarnessRequest(prompt="咖啡节海报", enable_v0_v1_compare=True))
                self.assertEqual(res.selected_version, "v1")
                self.assertTrue(res.compare_verdict["compare_degraded"])

        asyncio.run(_run())

    def test_p1_09_editable_poster_includes_optics_planner_note(self) -> None:
        """P1-⑨：可编辑海报分支命中光学词时拼入 optics_planner_note。"""
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]
        act = kb_router.match_and_activate("女孩在梳妆镜前握笔画画海报", domain_override="poster")
        sys_p = engine._build_image_planner_sys(act, has_refs=False, editable_poster=True, enable_color_rules=True)
        self.assertIn("空间与光学物理核对卡", sys_p)

    def test_p1_11_unclassified_fail_recorded_without_blind_retry(self) -> None:
        """P1-⑪：passed=False 但 hard_fail_items=[] 时记 unclassified_fail=True 且不触发重绘。"""
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                img_cnt = 0

                class _UnclassifiedClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": False, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "final_image_prompt": "橘猫", "expected_visible_texts": []},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal img_cnt
                        img_cnt += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_UnclassifiedClient(), jobs_root=Path(tmp) / "jobs")
                res = await eng.run(HarnessRequest(prompt="一只橘猫"))
                self.assertEqual(img_cnt, 1)
                self.assertTrue(res.v0_verdict.get("unclassified_fail"))

        asyncio.run(_run())

    def test_p1_12_preflight_check_is_read_only(self) -> None:
        """P1-⑫：SharedPolicyStore.preflight_check 只读不落账、不写冷却。"""
        with tempfile.TemporaryDirectory() as tmp:
            store = SharedPolicyStore(Path(tmp) / "state.sqlite3")
            cfg = PolicyConfig(owner_only=False, allowed_users=["u1"], user_cooldown_sec=45, per_user_daily_limit=1)
            # 正常用户预检通过，且不写冷却、不占日额
            store.preflight_check(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=False, now=1000.0)
            store.preflight_check(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=False, now=1001.0)
            # 真正预约 1 次并释放（不退费）后，预检应立刻拒绝
            lid = store.reserve(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=False, now=1002.0)
            store.release(lid, refund=False, platform="qq_official", user_id="u1", group_id="", api_failed=False, cfg=cfg)
            with self.assertRaises(PolicyDenied):
                store.preflight_check(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=False, now=1010.0)

    def test_p2_optics_painter_constraint_and_plan_normalizer(self) -> None:
        """P2-⑯ + P2-8：光学新增纯视觉 painter_constraint_zh；嵌套字段畸形不崩。"""
        res = compute_mirror_handedness(
            {
                "surface": "vertical_mirror",
                "subject_facing": "camera",
                "active_hand": "right",
                "screen_side": "right",
                "reach_dir": "left",
                "palm_facing": "mirror",
                "thumb_dir": "auto",
                "held_object": "画笔",
            }
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn("经几何硬算校验", res["prompt_constraint_zh"])
        self.assertIn("painter_constraint_zh", res)
        self.assertNotIn("经几何硬算校验", res["painter_constraint_zh"])
        self.assertNotIn("三维几何形态为", res["painter_constraint_zh"])
        self.assertNotIn("语义上映照", res["painter_constraint_zh"])

        # 嵌套 poster_spec 返回字符串时不崩溃
        async def _run_malformed_spec() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                class _BadSpecClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净展馆", "poster_spec": "非法的字符串"},
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                    async def generate_image(self, **kw):
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_BadSpecClient(), jobs_root=Path(tmp) / "jobs")
                r = await eng.run(HarnessRequest(prompt="城市设计展海报", editable_poster=True))
                self.assertIsNotNone(r.final_pptx_path)
                self.assertTrue(r.final_pptx_path.is_file())

        asyncio.run(_run_malformed_spec())


if __name__ == "__main__":
    unittest.main()
