"""v2.3.0 空间光学前后处理专项单测：按需物理核对卡、手性硬算、局部 1:1 放大复检与 PK 透传。

严守零外网请求、零真实群发；全部使用纯虚构中性测试样例。
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

PLUGIN_ROOT = ensure_plugin_package()

from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.optics_helper import (  # noqa: E402
    compute_mirror_handedness,
    crop_inspect_rois,
)
from astrbot_plugin_image_studio.visual_kb import kb_router  # noqa: E402

HEX_RE = re.compile(r"#[0-9A-Fa-f]{3,8}(?![0-9A-Fa-f])")


def _png_bytes(color=(210, 220, 232), size=(1000, 1000)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _OpticsStubClient:
    """离线模拟大脑 + 画师客户端，记录各角色调用。"""

    def __init__(
        self,
        *,
        hand_spec=None,
        critic_passed: bool = True,
        critic_hard_fails: list[str] | None = None,
        critic_rois: list[dict] | None = None,
        zoom_mode: str = "pass",
        compare_prefers_v1: bool = True,
    ):
        self.hand_spec = hand_spec
        self.critic_passed = critic_passed
        self.critic_hard_fails = list(critic_hard_fails or [])
        self.critic_rois = critic_rois
        self.zoom_mode = zoom_mode
        self.compare_prefers_v1 = compare_prefers_v1

        self.planner_sys: list[str] = []
        self.critic_sys: list[str] = []
        self.zoom_calls: list[dict] = []
        self.compare_sys: list[str] = []
        self.image_prompts: list[str] = []

    async def generate_json(self, **kw):
        sys_p = kw.get("system_prompt", "")
        imgs = kw.get("images") or []

        if "局部 1:1 放大复检门禁" in sys_p:
            self.zoom_calls.append({"system_prompt": sys_p, "images": [str(x) for x in imgs]})
            if self.zoom_mode == "error":
                raise TimeoutError("mock zoom critic timeout")
            if self.zoom_mode in ("fail", "fail_str_false"):
                return JsonGenResult(
                    data={
                        "passed": "false" if self.zoom_mode == "fail_str_false" else False,
                        "hard_fail_items": ["镜中手部掌心手背拧反"],
                        "retry_ops": {
                            "replace": [],
                            "append": ["确保镜中背影右侧手背光滑朝向镜头且大拇指朝上"],
                        },
                        "summary": "放大确认镜中手背画反",
                    },
                    elapsed_sec=0.02,
                    model="mock-vlm",
                    usage={},
                )
            if self.zoom_mode == "aesthetic_only":
                return JsonGenResult(
                    data={
                        "passed": False,
                        "hard_fail_items": [],
                        "summary": "轻微笔触粗糙但不属硬错",
                    },
                    elapsed_sec=0.02,
                    model="mock-vlm",
                    usage={},
                )
            return JsonGenResult(
                data={"passed": True, "hard_fail_items": [], "summary": "局部细节核验通过"},
                elapsed_sec=0.01,
                model="mock-vlm",
                usage={},
            )

        if "双图硬错对比裁判" in sys_p:
            self.compare_sys.append(sys_p)
            img_names = [Path(x).name for x in imgs]
            if self.compare_prefers_v1 and len(img_names) >= 2:
                a_err = ["镜中手背拧反"] if "v0" in img_names[0] else []
                b_err = ["镜中手背拧反"] if "v0" in img_names[1] else []
            else:
                a_err, b_err = [], []
            return JsonGenResult(
                data={"image_a_hard_errors": a_err, "image_b_hard_errors": b_err, "summary": "客观比对完成"},
                elapsed_sec=0.02,
                model="mock-vlm",
                usage={},
            )

        if "视觉成品回检门禁" in sys_p:
            self.critic_sys.append(sys_p)
            data = {
                "passed": self.critic_passed,
                "hard_fail_items": self.critic_hard_fails,
                "taste_fail_items": [],
                "retry_ops": {"replace": [], "append": ["修正主画面问题"]},
            }
            if self.critic_rois is not None:
                data["inspect_rois"] = self.critic_rois
            return JsonGenResult(data=data, elapsed_sec=0.01, model="mock-vlm", usage={})

        self.planner_sys.append(sys_p)
        pdata = {
            "safety_blocked": False,
            "final_image_prompt": "青岚画室海报，暖米色卡纸层次与柔和窗光，主标题青岚冬日展",
            "expected_visible_texts": ["青岚冬日展"],
        }
        if self.hand_spec is not None:
            pdata["optics_hand_check"] = self.hand_spec
        return JsonGenResult(data=pdata, elapsed_sec=0.01, model="mock-planner", usage={})

    async def generate_image(self, **kw):
        self.image_prompts.append(kw.get("prompt", ""))
        return ImageGenResult(
            image_bytes=_png_bytes(),
            mime_type="image/png",
            elapsed_sec=0.01,
            model="mock-img",
            usage={},
        )


class TestOpticsHelperUnit(unittest.TestCase):
    def test_00_spatial_optics_card_on_demand_activation(self):
        plain = kb_router.match_and_activate("云杉社区秋季手作咖啡节海报")
        self.assertIsNone(plain["spatial_optics_card"])

        # 英文整词匹配防误伤：mirrored 不应误命中 mirror
        no_sub = kb_router.match_and_activate("a minimal poster with unmirrored typography")
        self.assertIsNone(no_sub["spatial_optics_card"])

        # 命中软检查卡（立体书）时不写入 critic_hard_checks
        soft_only = kb_router.match_and_activate("薄卡纸立体书风格的森林小屋海报")
        sc_soft = soft_only["spatial_optics_card"]
        assert sc_soft is not None
        self.assertEqual(sc_soft["matched_ids"], ["micro_diorama_depth"])
        self.assertEqual(sc_soft["critic_hard_checks"], [])
        self.assertTrue(sc_soft["critic_soft_checks"])

        # 同时命中 4 张卡时按上限截断为 3 张
        multi = kb_router.match_and_activate("薄卡纸立体书画室，女孩靠着懒人沙发握笔作画，后墙镜子倒影清晰")
        sc_multi = multi["spatial_optics_card"]
        assert sc_multi is not None
        self.assertLessEqual(len(sc_multi["matched_ids"]), 3)
        self.assertIn("mirror_reflection", sc_multi["matched_ids"])
        self.assertTrue(sc_multi["critic_hard_checks"])

    def test_01_vertical_mirror_facing_camera_left_hand(self):
        res = compute_mirror_handedness(
            {
                "surface": "vertical_mirror",
                "subject_facing": "camera",
                "active_hand": "left",
                "reach_dir": "right",
                "palm_facing": "camera",
                "thumb_dir": "auto",
                "held_object": "#FF8800画笔",
            }
        )
        assert res is not None
        self.assertEqual(res["real_hand"], "左手")
        self.assertGreater(res["real_det"], 0.0)
        self.assertEqual(res["real_thumb_dir_zh"], "上")
        self.assertEqual(res["screen_side_zh"], "画面右侧")
        self.assertEqual(res["mirrored_hand_geometry"], "右手")
        self.assertLess(res["mirrored_det"], 0.0)
        self.assertEqual(res["mirrored_thumb_dir_zh"], "上")
        self.assertIn("光滑手背朝向镜头", res["mirrored_visible_side_zh"])
        self.assertFalse(res["thumb_auto_corrected"])
        self.assertEqual(res["held_object"], "画笔")
        self.assertIsNone(HEX_RE.search(res["prompt_constraint_zh"]))
        self.assertIn("经几何硬算校验", res["prompt_constraint_zh"])

    def test_02_vertical_mirror_facing_mirror_right_hand(self):
        res = compute_mirror_handedness(
            {
                "surface": "vertical_mirror",
                "subject_facing": "mirror",
                "active_hand": "right",
                "reach_dir": "up",
                "palm_facing": "mirror",
                "held_object": "咖啡杯",
            }
        )
        assert res is not None
        self.assertEqual(res["real_hand"], "右手")
        self.assertLess(res["real_det"], 0.0)
        self.assertEqual(res["real_thumb_dir_zh"], "左")
        self.assertEqual(res["mirrored_hand_geometry"], "左手")
        self.assertGreater(res["mirrored_det"], 0.0)
        self.assertEqual(res["mirrored_visible_side_zh"], "掌心朝向镜头")
        self.assertEqual(res["screen_side_zh"], "画面右侧")
        self.assertIsNone(HEX_RE.search(res["prompt_constraint_zh"]))

    def test_03_horizontal_water_flips_thumb_down(self):
        res = compute_mirror_handedness(
            {
                "surface": "horizontal_water",
                "subject_facing": "camera",
                "active_hand": "left",
                "reach_dir": "right",
                "palm_facing": "camera",
            }
        )
        assert res is not None
        self.assertEqual(res["real_hand"], "左手")
        self.assertEqual(res["real_thumb_dir_zh"], "上")
        self.assertEqual(res["mirrored_hand_geometry"], "右手")
        self.assertEqual(res["mirrored_thumb_dir_zh"], "下")
        self.assertIn("水中倒影", res["prompt_constraint_zh"])

    def test_04_contradictory_thumb_auto_corrected(self):
        res = compute_mirror_handedness(
            {
                "surface": "vertical_mirror",
                "subject_facing": "camera",
                "active_hand": "left",
                "reach_dir": "right",
                "palm_facing": "camera",
                "thumb_dir": "down",
            }
        )
        assert res is not None
        self.assertTrue(res["thumb_auto_corrected"])
        self.assertEqual(res["real_thumb_dir_zh"], "上")
        self.assertGreater(res["real_det"], 0.0)

    def test_05_non_human_or_invalid_returns_none(self):
        self.assertIsNone(compute_mirror_handedness(None))
        self.assertIsNone(compute_mirror_handedness([]))
        self.assertIsNone(compute_mirror_handedness({}))
        self.assertIsNone(compute_mirror_handedness({"active_hand": "none", "surface": "vertical_mirror"}))
        self.assertIsNone(compute_mirror_handedness({"active_hand": "unknown"}))

    def test_06_crop_inspect_rois_filtering_upscale_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            img = tdir / "sample.png"
            img.write_bytes(_png_bytes(size=(1000, 1000)))

            rois = [
                {"label": "全图过大框", "box": [0.05, 0.05, 0.95, 0.95]},
                {"label": "极小噪点框", "box": [0.1, 0.1, 0.11, 0.11]},
                {"label": "倒置非法框", "box": [0.5, 0.5, 0.2, 0.2]},
                {"label": "镜中右手", "box": [0.10, 0.20, 0.25, 0.35]},
                {"label": "现实握笔手", "box": [0.50, 0.50, 0.95, 0.95]},
                {"label": "第三个框应截断", "box": [0.30, 0.30, 0.45, 0.45]},
            ]
            crops = crop_inspect_rois(img, rois, tdir / "out", tag="img", max_rois=2)
            self.assertEqual(len(crops), 2)

            c1, c2 = crops
            self.assertEqual(c1["label"], "镜中右手")
            self.assertEqual(c1["crop_size_px"], [174, 174])
            self.assertEqual(c1["saved_size_px"], [384, 384])
            self.assertTrue(c1["upscaled"])
            self.assertTrue(c1["path"].is_file())

            self.assertEqual(c2["label"], "现实握笔手")
            self.assertFalse(c2["upscaled"])
            self.assertGreaterEqual(max(c2["saved_size_px"]), 384)
            self.assertTrue(c2["path"].is_file())


class TestOpticsHarnessIntegration(unittest.TestCase):
    def test_07_plain_request_zero_optics_overhead(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                client = _OpticsStubClient(
                    hand_spec={"surface": "vertical_mirror", "subject_facing": "camera", "active_hand": "left"},
                    critic_passed=True,
                    critic_rois=[{"label": "任意区域", "box": [0.1, 0.1, 0.3, 0.3]}],
                )
                res = await ImageHarnessEngine(client=client, jobs_root=jobs).run(
                    HarnessRequest(prompt="云杉手作咖啡节秋季海报", job_id="plain_zero")
                )
                self.assertEqual(res.selected_version, "v0")
                self.assertFalse((res.job_dir / "optics_precheck.json").exists())
                self.assertEqual(len(client.zoom_calls), 0)
                self.assertEqual(len(client.image_prompts), 1)
                self.assertNotIn("经几何硬算校验", client.image_prompts[0])

        asyncio.run(_run())

    def test_08_mirror_handedness_precheck_and_zoom_triggers_single_v1_with_pk_checks(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                client = _OpticsStubClient(
                    hand_spec={
                        "surface": "vertical_mirror",
                        "subject_facing": "camera",
                        "active_hand": "left",
                        "reach_dir": "right",
                        "palm_facing": "camera",
                        "thumb_dir": "auto",
                        "held_object": "画笔",
                    },
                    critic_passed=True,
                    critic_rois=[{"label": "镜中手部", "box": [0.12, 0.22, 0.30, 0.40]}],
                    zoom_mode="fail_str_false",
                )
                res = await ImageHarnessEngine(client=client, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="青岚画室海报，女孩背靠墙面大镜子反射出举起画笔的背影",
                        enable_v0_v1_compare=True,
                        max_refinements=1,
                        job_id="mirror_zoom_retry",
                    )
                )
                pre_file = res.job_dir / "optics_precheck.json"
                self.assertTrue(pre_file.is_file())
                pre_data = json.loads(pre_file.read_text(encoding="utf-8"))
                self.assertEqual(pre_data["mirrored_hand_geometry"], "右手")
                self.assertIn("经几何硬算校验", pre_data["prompt_constraint_zh"])
                self.assertIn("手部与倒影视觉细节", client.image_prompts[0])
                self.assertIn("光滑手背朝向镜头", client.image_prompts[0])
                for ip in client.image_prompts:
                    self.assertIsNone(HEX_RE.search(ip))

                self.assertEqual(len(client.zoom_calls), 1)
                self.assertEqual(len(client.image_prompts), 2)
                self.assertTrue((res.job_dir / "critic_img_v0_zoom.json").is_file())
                assert res.v0_verdict is not None
                self.assertTrue(res.v0_verdict.get("zoom_critic_checked"))
                self.assertTrue(res.v0_verdict.get("zoom_critic_triggered_retry"))
                self.assertFalse(res.v0_verdict.get("zoom_critic_degraded", False))
                self.assertFalse(res.v0_verdict.get("passed"))
                self.assertIn("镜中手部掌心手背拧反", res.v0_verdict.get("hard_fail_items", []))

                self.assertEqual(len(client.compare_sys), 1)
                self.assertIn("空间/光学/手部专项硬错核验", client.compare_sys[0])
                self.assertEqual(res.selected_version, "v1")

        asyncio.run(_run())

    def test_09_zoom_critic_error_fail_open_keeps_v0(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                client = _OpticsStubClient(
                    hand_spec=None,
                    critic_passed=True,
                    critic_rois=[{"label": "水面倒影", "box": [0.20, 0.55, 0.50, 0.85]}],
                    zoom_mode="error",
                )
                res = await ImageHarnessEngine(client=client, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="澄波湖冬日音乐季海报，平静湖面镜面反射雪山与木屋倒影",
                        max_refinements=1,
                        job_id="zoom_fail_open",
                    )
                )
                self.assertFalse((res.job_dir / "optics_precheck.json").exists())
                self.assertEqual(len(client.zoom_calls), 1)
                self.assertEqual(len(client.image_prompts), 1)
                self.assertEqual(res.selected_version, "v0")
                assert res.v0_verdict is not None
                self.assertTrue(res.v0_verdict.get("zoom_critic_degraded"))
                self.assertEqual(res.v0_verdict.get("zoom_critic_error"), "TimeoutError")

        asyncio.run(_run())

    def test_10_zoom_critic_skipped_when_initial_failed_or_soft_only(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                c_fail = _OpticsStubClient(
                    critic_passed=False,
                    critic_hard_fails=["主标题错字"],
                    critic_rois=[{"label": "镜中手部", "box": [0.1, 0.1, 0.3, 0.3]}],
                )
                await ImageHarnessEngine(client=c_fail, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="青岚画室镜子反射人像海报",
                        max_refinements=1,
                        job_id="skip_zoom_on_fail",
                    )
                )
                self.assertEqual(len(c_fail.zoom_calls), 0)
                self.assertEqual(len(c_fail.image_prompts), 2)

                c_soft = _OpticsStubClient(
                    critic_passed=True,
                    critic_rois=[{"label": "镜中手部", "box": [0.1, 0.1, 0.3, 0.3]}],
                    zoom_mode="aesthetic_only",
                )
                r_soft = await ImageHarnessEngine(client=c_soft, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="青岚画室镜子反射人像海报",
                        max_refinements=1,
                        job_id="zoom_soft_no_retry",
                    )
                )
                self.assertEqual(len(c_soft.zoom_calls), 1)
                self.assertEqual(len(c_soft.image_prompts), 1)
                self.assertEqual(r_soft.selected_version, "v0")
                assert r_soft.v0_verdict is not None
                self.assertTrue(r_soft.v0_verdict.get("zoom_critic_checked"))
                self.assertFalse(r_soft.v0_verdict.get("zoom_critic_degraded", False))
                self.assertFalse(r_soft.v0_verdict.get("zoom_critic_triggered_retry", False))

                c_pass = _OpticsStubClient(
                    critic_passed=True,
                    critic_rois=[{"label": "镜中手部", "box": [0.1, 0.1, 0.3, 0.3]}],
                    zoom_mode="pass",
                )
                r_pass = await ImageHarnessEngine(client=c_pass, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="青岚画室镜子反射人像海报",
                        max_refinements=1,
                        job_id="zoom_pass_ok",
                    )
                )
                self.assertEqual(len(c_pass.zoom_calls), 1)
                self.assertEqual(len(c_pass.image_prompts), 1)
                self.assertEqual(r_pass.selected_version, "v0")
                assert r_pass.v0_verdict is not None
                self.assertTrue(r_pass.v0_verdict.get("zoom_critic_checked"))
                self.assertFalse(r_pass.v0_verdict.get("zoom_critic_degraded", False))

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
