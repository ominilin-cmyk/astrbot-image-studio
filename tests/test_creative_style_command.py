"""前置画风口令透传：真实消息解析到规划器 HTTP 请求的离线回归。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# 与单张创作试点回归共用合成事件、临时配置及 HTTP 桩。
try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()


from astrbot_plugin_image_studio.tests.test_creative_single_shot import (
    _FakeEvent,
    _FakeHTTPResponse,
    _make_client,
    _plugin_cfg,
    _png_b64,
    _session_factory,
    _sqlite_attempts,
)
from astrbot_plugin_image_studio.harness import ImageHarnessEngine
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin


STYLE_LABEL = "用户明确指定的画风："
PILOT_MARKER = "你负责把用户的一句话变成一张值得保留的画"
BODY = "雨后的木栈道上，一只小狗在等朋友"


class CreativeStyleCommandTests(unittest.TestCase):
    async def _capture(self, command: str, *, pilot: bool = True):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recorded: list[dict] = []

            def reply(_idx, req):
                if "chat/completions" in req["url"]:
                    messages = req["json"]["messages"]
                    if "视觉成品回检门禁" in messages[0]["content"]:
                        answer = {"passed": True, "hard_fail_items": []}
                    else:
                        answer = {
                            "safety_blocked": False,
                            "safety_reason": "",
                            "final_image_prompt": "合成测试画面",
                            "expected_visible_texts": [],
                        }
                    return _FakeHTTPResponse(200, {"choices": [{
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(answer, ensure_ascii=False)},
                    }]})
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
                await plugin.handle_image_harness(event)

            planners = [
                r["json"]["messages"] for r in recorded
                if "chat/completions" in r["url"]
                and "视觉成品回检门禁" not in r["json"]["messages"][0]["content"]
            ]
            images = [r["json"] for r in recorded if r["url"].endswith("/images")]
            self.assertEqual(len(planners), 1, command)
            self.assertEqual(len(images), 1, command)
            self.assertEqual(_sqlite_attempts(root / "state.db"), 1, command)
            return planners[0][0]["content"], planners[0][1]["content"], images[0]

    def test_explicit_style_words_across_channels_and_aspect_ratio_order(self):
        cases = (
            ("动漫 2.6 9:16", "动漫", "2.6", "9:16"),
            ("2.5 16:9 二次元", "二次元", "2.5", "16:9"),
            ("3:4 anime 2.6", "anime", "2.6", "3:4"),
            ("2.5 插画 4:3", "插画", "2.5", "4:3"),
        )
        for modifiers, style, channel, ratio in cases:
            with self.subTest(modifiers=modifiers):
                system, user, image = asyncio.run(self._capture(f"生图 {modifiers} {BODY}"))
                self.assertIn(PILOT_MARKER, system)
                self.assertIn(f"用户原始需求：{BODY}", user.splitlines())
                self.assertIn(f"{STYLE_LABEL}{style}", user.splitlines())
                self.assertEqual(user.count(STYLE_LABEL), 1)
                self.assertIn("明确写出用户指定的画风", system)
                self.assertNotIn(STYLE_LABEL, image["prompt"])
                self.assertIn(f"目标画幅比例：{ratio}", user.splitlines())
                self.assertEqual(image["model"], f"openai/gpt-image-{channel}-sunburst")
                self.assertEqual(image["aspect_ratio"], ratio)
                if style == "插画":
                    for other in ("动漫", "二次元", "anime"):
                        self.assertNotIn(other, user.lower())
                    self.assertNotIn("默认采用高完成度剧场版动画", system)

    def test_anime_and_ink_preserve_both_requirements(self):
        system, user, _ = asyncio.run(self._capture(f"生图 动漫 风格：水墨 {BODY}"))
        self.assertIn(STYLE_LABEL + "动漫", user.splitlines())
        self.assertIn("用户指定画风/媒介：水墨", user.splitlines())
        self.assertIn("水墨", system)
        self.assertIn("与指定画风结合", system)
        self.assertIn(f"用户原始需求：{BODY}", user.splitlines())

    def test_multiple_style_tokens_and_explicit_medium(self):
        system, user, _ = asyncio.run(self._capture(f"生图 动漫 插画 风格：水墨 {BODY}"))
        self.assertIn(PILOT_MARKER, system)
        self.assertIn(STYLE_LABEL + "动漫", user)
        self.assertIn("插画", user)
        self.assertIn("用户指定画风/媒介：水墨", user.splitlines())
        self.assertIn(BODY, user)

    def test_q_style_and_automatic_classification_do_not_add_style_label(self):
        for prompt in (f"Q版 {BODY}", f"q版 {BODY}", BODY, f"一张日系漫画，{BODY}"):
            with self.subTest(prompt=prompt):
                system, user, _ = asyncio.run(self._capture(f"生图 {prompt}"))
                self.assertIn(PILOT_MARKER, system)
                self.assertIn(f"用户原始需求：{prompt}", user.splitlines())
                self.assertNotIn(STYLE_LABEL, user)
                self.assertNotIn("明确写出用户指定的画风", system)

    def test_pilot_disabled_keeps_legacy_prompt(self):
        system, user, _ = asyncio.run(self._capture(f"生图 动漫 {BODY}", pilot=False))
        self.assertNotIn(PILOT_MARKER, system)
        self.assertNotIn(STYLE_LABEL, user)
        self.assertIn(f"用户原始需求：{BODY}", user.splitlines())


if __name__ == "__main__":
    unittest.main(verbosity=2)
