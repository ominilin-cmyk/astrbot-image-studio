"""第六轮公共回归测试：色彩优先级、单张创作无字由规划器第 4 条约束（无后置正则强塞）与 R7/R8 护栏。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.harness import ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.tests.test_creative_single_shot import (  # noqa: E402
    _FakeEvent,
    _FakeHTTPResponse,
    _make_client,
    _plugin_cfg,
    _png_b64,
    _session_factory,
    _sqlite_attempts,
)

FALLBACK_TEXT_FREE = "画面保持纯视觉无字，不添加标题、标语、字幕或水印。"
A02_S5_REAL_PROMPT = (
    "绘制一张 16:9 横幅动漫场景：雨夜的天台上，两名剑客在双剑相撞的一瞬交锋。"
    "采用贴近湿地的低机位，以两人的全身剪影撑开画面：左侧剑客压低肩背向前逼近，"
    "右侧剑客身体被撞得微微后仰，一只脚在积水中拖出短而宽的水痕。"
    "两道剑刃在画面中央偏上交成斜十字，碰撞处迸出一记紧凑的白光，"
    "只照亮握剑的手、绷紧的下颌和彼此紧盯的眼睛。用利落的动漫轮廓线和成块的赛璐璐阴影画出姿态，"
    "强风将衣摆掀向同一侧。雨线疏密有别，远处楼群和天台护栏归入深蓝灰的大暗面，"
    "地面的冷光倒影只留几笔。让观众先看见撞剑的白光，再看见右侧脚后被推开的水痕；"
    "不要用密集火花或碎水珠填满画面。"
)


class Round6PaletteAndTextFreeTests(unittest.TestCase):
    async def _run_entry(self, command: str, plan_answer: dict, *, pilot: bool = True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorded: list[dict] = []

            def reply(_idx, req):
                if "chat/completions" in req["url"]:
                    messages = req["json"]["messages"]
                    if "视觉成品回检门禁" in messages[0]["content"]:
                        answer = {"passed": True, "hard_fail_items": []}
                    else:
                        answer = plan_answer
                    return _FakeHTTPResponse(
                        200,
                        {
                            "choices": [
                                {
                                    "finish_reason": "stop",
                                    "message": {"content": json.dumps(answer, ensure_ascii=False)},
                                }
                            ]
                        },
                    )
                return _FakeHTTPResponse(200, {"data": [{"b64_json": _png_b64()}]})

            with patch.dict(os.environ, {}, clear=True), patch(
                "astrbot_plugin_image_studio.providers.aiohttp.ClientSession",
                side_effect=_session_factory(reply, recorded),
            ):
                plugin = ImageHarnessPlugin(
                    SimpleNamespace(), config=_plugin_cfg(root, enable_creative_single_shot=pilot)
                )
                plugin._engine = ImageHarnessEngine(client=_make_client(), jobs_root=root / "jobs")
                event = _FakeEvent("qq_official", command)
                self.assertTrue(ImageHarnessFilter().filter(event, {}), command)
                res = await plugin.handle_image_harness(event)

            planners = [
                r["json"]["messages"]
                for r in recorded
                if "chat/completions" in r["url"]
                and "视觉成品回检门禁" not in r["json"]["messages"][0]["content"]
            ]
            images = [r["json"] for r in recorded if r["url"].endswith("/images")]
            self.assertEqual(len(planners), 1, command)
            self.assertEqual(len(images), 1, command)
            self.assertEqual(_sqlite_attempts(root / "state.db"), 1, command)
            plan_files = list((root / "jobs").rglob("plan.json"))
            self.assertEqual(len(plan_files), 1, command)
            plan_saved = json.loads(plan_files[0].read_text(encoding="utf-8"))
            return str(planners[0][0]["content"]), str(planners[0][1]["content"]), str(images[0]["prompt"]), plan_saved, res

    def test_01_palette_priority_and_monochrome_protection(self) -> None:
        base_answer = {
            "safety_blocked": False,
            "safety_reason": "",
            "final_image_prompt": "合成古风动漫画面，画面无字。",
            "expected_visible_texts": [],
        }
        # 黑白水墨：走黑白条件式色彩保护，屏蔽预设彩色色板
        sys_bw, _, _, _, _ = asyncio.run(self._run_entry("生图 动漫 古风 黑白水墨", base_answer))
        self.assertIn("黑白/无彩条件式色彩保护", sys_bw)
        self.assertIn("已屏蔽无关的第三方预设色板", sys_bw)

        # 暮色雨夜：保留 Tier 1 用户显色/光影
        sys_t1, _, _, _, _ = asyncio.run(self._run_entry("生图 动漫 古风 暮色雨夜双人图", base_answer))
        self.assertIn("色彩优先级 1 - 用户显色/光影", sys_t1)

        # 吉卜力配色：色板家族正常激活
        sys_gh, _, _, _, _ = asyncio.run(self._run_entry("生图 吉卜力配色 夏日乡间小路上的白色小狗", base_answer))
        self.assertIn("ewenme/ghibli", sys_gh)

    def test_02_creative_text_free_prompt_rule_and_no_post_injection(self) -> None:
        from astrbot_plugin_image_studio import harness as harness_mod

        removed_symbols = (
            "_ensure_creative_text_free_prompt",
            "_strip_negated_text_phrases",
            "CREATIVE_TEXT_FREE_FALLBACK_SENTENCE",
            "_PROMPT_ALREADY_TEXT_FREE_RE",
            "_NEGATED_TEXT_PHRASE_RE",
            "_PROMPT_REQUESTS_VISIBLE_TEXT_RE",
            "_MISSING_FIELD_TEXT_CARRIER_RE",
        )
        for sym in removed_symbols:
            self.assertFalse(hasattr(harness_mod, sym), f"harness 不应再暴露已移除的后置补丁符号: {sym}")

        for cmd in (
            "生图 一只橘猫走在雨夜街道",
            "生图 2.6 16:9 动漫 雨夜天台两名剑客交锋，要有冲击力，别太碎",
        ):
            with self.subTest(rule_check=cmd):
                sys_p, _, img_prompt, plan_saved, _ = asyncio.run(
                    self._run_entry(
                        cmd,
                        {
                            "safety_blocked": False,
                            "safety_reason": "",
                            "final_image_prompt": A02_S5_REAL_PROMPT,
                            "expected_visible_texts": [],
                        },
                    )
                )
                self.assertIn(
                    "4. 没有明确要求可见文字，expected_visible_texts 必须是空数组，并在最终描述中写明画面无字，不自行添加标题、海报边框、标语、字幕或水印。",
                    sys_p,
                )
                self.assertIn(
                    "用户确实要文字时，只逐字列出需要看见的文字，并在最终描述中交代其位置，保留原有数字与标点。",
                    sys_p,
                )
                self.assertEqual(img_prompt, A02_S5_REAL_PROMPT)
                self.assertNotIn(FALLBACK_TEXT_FREE, img_prompt)
                self.assertEqual(plan_saved["final_image_prompt"], A02_S5_REAL_PROMPT)

        for mode_name, has_key, raw_val in (
            ("空数组", True, []),
            ("null", True, None),
            ("缺键", False, None),
        ):
            ans = {
                "safety_blocked": False,
                "safety_reason": "",
                "final_image_prompt": A02_S5_REAL_PROMPT,
            }
            if has_key:
                ans["expected_visible_texts"] = raw_val
            with self.subTest(no_post_inject=mode_name):
                _, _, img_prompt, plan_saved, _ = asyncio.run(
                    self._run_entry("生图 2.6 16:9 动漫 雨夜天台两名剑客交锋", ans)
                )
                self.assertEqual(img_prompt, A02_S5_REAL_PROMPT)
                self.assertNotIn(FALLBACK_TEXT_FREE, img_prompt)
                self.assertEqual(plan_saved["final_image_prompt"], A02_S5_REAL_PROMPT)

        for already in (
            "一只橘猫走在雨夜街道。画面无字。",
            "anime rooftop duel, no text, no watermark",
        ):
            with self.subTest(already=already):
                _, _, sent, _, _ = asyncio.run(
                    self._run_entry(
                        "生图 一只橘猫走在雨夜街道",
                        {
                            "safety_blocked": False,
                            "safety_reason": "",
                            "final_image_prompt": already,
                            "expected_visible_texts": [],
                        },
                    )
                )
                self.assertEqual(sent, already)

        _, _, sent_legacy, _, _ = asyncio.run(
            self._run_entry(
                "生图 动漫 雨夜天台双人交锋",
                {
                    "safety_blocked": False,
                    "safety_reason": "",
                    "final_image_prompt": A02_S5_REAL_PROMPT,
                    "expected_visible_texts": [],
                },
                pilot=False,
            )
        )
        self.assertEqual(sent_legacy, A02_S5_REAL_PROMPT)

        _, _, sent_hex, plan_hex, _ = asyncio.run(
            self._run_entry(
                "生图 动漫 黄昏海边灯塔",
                {
                    "safety_blocked": False,
                    "safety_reason": "",
                    "final_image_prompt": "黄昏海边灯塔，天空偏 #FF00AA 暖紫，画面无字。",
                    "expected_visible_texts": [],
                },
            )
        )
        self.assertNotIn("#FF00AA", sent_hex)
        self.assertIn("画面无字", sent_hex)
        self.assertEqual(plan_hex["final_image_prompt"], "黄昏海边灯塔，天空偏 #FF00AA 暖紫，画面无字。")

    def test_03_visible_text_requests_never_polluted(self) -> None:
        probe_cases = [
            ("生日蛋糕上写生日快乐", "生图 生日蛋糕上写生日快乐", "桌上放着奶油生日蛋糕，表面用巧克力写生日快乐。", "生日快乐"),
            ("路牌指向北京100km", "生图 路牌指向北京100km", "清晨公路边的蓝色金属路牌，清晰标示指向北京100km。", "100km"),
            ("英文蛋糕_Happy_Birthday", "生图 a birthday cake with Happy Birthday written on it", "A cream birthday cake with Happy Birthday written on it in chocolate.", "Happy Birthday"),
            ("混合否定_不要茶字要酒字", "生图 动漫 古风茶楼，不要写“茶”字，要写“酒”字", "雨夜古风茶楼，不要写“茶”字，门前挂牌写“酒”字。", "酒"),
        ]
        modes = [("缺键", False, None), ("null", True, None), ("空数组", True, []), ("非空目标数组", True, "TARGET")]
        for label, cmd, body, target_text in probe_cases:
            for mode_name, has_key, raw_val in modes:
                answer = {"safety_blocked": False, "safety_reason": "", "final_image_prompt": body}
                if has_key:
                    answer["expected_visible_texts"] = [target_text] if raw_val == "TARGET" else raw_val
                with self.subTest(probe=label, expected_mode=mode_name):
                    _, _, img_prompt, plan_saved, _ = asyncio.run(self._run_entry(cmd, answer))
                    self.assertIn(target_text, img_prompt)
                    self.assertNotIn(FALLBACK_TEXT_FREE, img_prompt)
                    self.assertEqual(img_prompt, body)
                    self.assertEqual(plan_saved["final_image_prompt"], body)

    def test_04_text_free_and_negation_prompts_pass_through_without_rewrite(self) -> None:
        passthrough_cases = [
            ("不要招牌和霓虹字", "生图 雨夜空街一只橘猫，不要招牌和霓虹字", "雨夜空街一只橘猫低头闻着水洼，街边保持空旷，不要招牌和霓虹字。"),
            ("空黑板没有写任何字", "生图 动漫 教室里有一块空黑板，没有写任何字，桌上有几本书", "午后教室里有一块空黑板，没有写任何字，木桌上有几本合上的书。"),
            ("袖口绣着银色云纹", "生图 动漫 竹林月色下白衣少年抚琴，袖口绣着银色云纹", "竹林月色下白衣少年抚琴，宽大袖口绣着精致的银色云纹。"),
        ]
        for case_name, cmd, body in passthrough_cases:
            answer = {"safety_blocked": False, "safety_reason": "", "final_image_prompt": body, "expected_visible_texts": []}
            with self.subTest(passthrough=case_name):
                _, _, img_prompt, plan_saved, _ = asyncio.run(self._run_entry(cmd, answer))
                self.assertEqual(img_prompt, body, case_name)
                self.assertNotIn(FALLBACK_TEXT_FREE, img_prompt, case_name)
                self.assertEqual(plan_saved["final_image_prompt"], body, case_name)

    def test_05_r7_spatial_depth_reflection_and_subtractive_guards(self) -> None:
        base_answer = {"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成古风动漫双人画面。画面无字。", "expected_visible_texts": []}
        sys_a01, _, _, _, _ = asyncio.run(self._run_entry("生图 动漫 画一张有宿命感的古风双人图", base_answer))
        for must_have in (
            "避免死板的左右正中心镜像对称摆拍",
            "符合机位反射几何",
            "非用户明确要求的服饰保持简洁素面剪裁",
            "剧场版动画电影关键帧质感",
        ):
            self.assertIn(must_have, sys_a01)
        for must_not in ("【结构化分段输出】", "no photorealistic skin pores"):
            self.assertNotIn(must_not, sys_a01)

        sys_cel, usr_cel, _, _, _ = asyncio.run(self._run_entry("生图 动漫 二阶赛璐璐 街头滑板少年", base_answer))
        self.assertIn("用户要求赛璐璐、水墨、厚涂或其他媒介时严格照做", sys_cel)
        self.assertIn("二阶赛璐璐", usr_cel)

        sys_bw, _, _, _, _ = asyncio.run(self._run_entry("生图 动漫 古风 黑白水墨", base_answer))
        self.assertIn("用户要求赛璐璐、水墨、厚涂或其他媒介时严格照做", sys_bw)
        self.assertIn("黑白/无彩条件式色彩保护", sys_bw)

    def test_06_r8_weapon_topology_building_physics_and_single_subject_guards(self) -> None:
        base_answer = {"safety_blocked": False, "safety_reason": "", "final_image_prompt": "合成测试画面。画面无字。", "expected_visible_texts": []}
        sys_a02, _, _, _, _ = asyncio.run(self._run_entry("生图 2.6 16:9 动漫 雨夜天台两名剑客交锋，要有冲击力，别太碎", base_answer))
        for must_have in (
            "双人或多人互动时，未经用户要求避免死板的左右正中心镜像对称摆拍",
            "相交处形成明确交叉夹角并严禁融合、粘连、穿插或首尾共线连成一体",
            "人物位于护栏内侧步道",
            "剧场版动画电影关键帧质感",
        ):
            self.assertIn(must_have, sys_a02)

        sys_g01, _, _, _, _ = asyncio.run(self._run_entry("生图 一只在雨夜街道流浪的橘猫，孤独又治愈", base_answer))
        for must_have in (
            "单主体日常或安静题材以主体自然舒展、构图稳妥为先",
            "人行道高于车道、屋檐下方避雨少雨不积深塘",
            "步态落地阴影与毛发质感保持自然柔和",
            "避免堆砌密集水花水柱阵列、硬刺湿毛",
        ):
            self.assertIn(must_have, sys_g01)
        for must_not in ("【结构化分段输出】", "剧场版动画电影关键帧质感"):
            self.assertNotIn(must_not, sys_g01)


if __name__ == "__main__":
    unittest.main(verbosity=2)
