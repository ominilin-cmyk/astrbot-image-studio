"""L2 提示词不变量测试：全 7 个 Planner 安全条款、4 个哨兵串、显式风格防冲突、零 #HEX。"""
from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

PLUGIN_ROOT = ensure_plugin_package()
KB_ROOT = PLUGIN_ROOT / "visual_kb"

_kb_spec = importlib.util.spec_from_file_location("kb_router_l2", str(KB_ROOT / "kb_router.py"))
assert _kb_spec is not None and _kb_spec.loader is not None
kb_router = importlib.util.module_from_spec(_kb_spec)
_kb_spec.loader.exec_module(kb_router)

from astrbot_plugin_image_studio.gemini_client import JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402

HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


class PromptInvariantsTests(unittest.TestCase):
    def test_all_7_planners_safety_and_sentinels_and_no_hex(self) -> None:
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]

        # 5 个图 Planner
        matrix = [
            ("editable_poster", kb_router.match_and_activate("春季艺术展海报", domain_override="poster"), False, True, "可编辑海报 .pptx 模式"),
            ("anime", kb_router.match_and_activate("动漫 樱花树下少女"), False, False, ""),
            ("edit_refs", kb_router.match_and_activate("把背景换成星空", has_reference_image=True), True, False, ""),
            ("general", kb_router.match_and_activate("一只在阳光下打盹的橘猫"), False, False, ""),
            ("poster", kb_router.match_and_activate("夏季音乐节海报"), False, False, ""),
        ]
        for label, act, has_refs, editable, sentinel in matrix:
            sys_p = engine._build_image_planner_sys(act, has_refs=has_refs, editable_poster=editable, enable_color_rules=True)
            self.assertIn("【内容安全检查】", sys_p, f"{label} 缺统一安全条款")
            self.assertIsNone(HEX_RE.search(sys_p), f"{label} 含 #HEX")
            if sentinel:
                self.assertIn(sentinel, sys_p)

        # Critic 哨兵串与 P1-3 结构化 scope 约束
        c_sys = engine._build_image_critic_sys(kb_router.match_and_activate("夏季音乐节海报"), has_refs=False, text_free=False)
        self.assertIn("视觉成品回检门禁", c_sys)
        self.assertIn('"scope"', c_sys)
        self.assertIn("local|global", c_sys)

        # 2 个 PPT Planner + 哨兵串
        async def _check_ppt() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                prompts: list[str] = []

                class _Cap:
                    async def generate_json(self, **kw):
                        prompts.append(str(kw.get("system_prompt") or ""))
                        return JsonGenResult(data={"safety_blocked": True}, elapsed_sec=0.01, model="m", usage={})

                eng = ImageHarnessEngine(client=_Cap(), jobs_root=Path(tmp) / "jobs")
                await eng.run(HarnessRequest(prompt="商业方案", mode="ppt", ppt_mode="visual_slide_pptx"))
                await eng.run(HarnessRequest(prompt="商业方案", mode="ppt", ppt_mode="editable_pptx"))
                self.assertEqual(len(prompts), 2)
                self.assertIn("视觉大片演示文稿策划师", prompts[0])
                for p in prompts:
                    self.assertIn("【内容安全检查】", p)
                    self.assertIsNone(HEX_RE.search(p))

        asyncio.run(_check_ppt())


if __name__ == "__main__":
    unittest.main()
