"""L1 路由黄金集测试：核验域分类、零 ppt 域泄漏、色彩层级与光学按需激活。"""
from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

PLUGIN_ROOT = ensure_plugin_package()
KB_ROOT = PLUGIN_ROOT / "visual_kb"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "routing_golden.json"

_kb_spec = importlib.util.spec_from_file_location("kb_router_l1", str(KB_ROOT / "kb_router.py"))
assert _kb_spec is not None and _kb_spec.loader is not None
kb_router = importlib.util.module_from_spec(_kb_spec)
_kb_spec.loader.exec_module(kb_router)


class RoutingGoldenTests(unittest.TestCase):
    def test_routing_golden_cases(self) -> None:
        cases = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 25)
        for idx, item in enumerate(cases):
            allowed = set(item["allowed_domains"])
            act = kb_router.match_and_activate(item["prompt"], allowed_domains=allowed)
            self.assertIn(act["domain"], allowed, f"Case #{idx} 域越界: {item['prompt']}")
            self.assertEqual(act["domain"], item["expected_domain"], f"Case #{idx} 域不符: {item['prompt']}")
            if "expected_color_tier" in item:
                self.assertEqual(act["color_priority_tier"], item["expected_color_tier"], f"Case #{idx} 色彩层级不符")
            if "expected_optics" in item:
                matched = set((act.get("spatial_optics_card") or {}).get("matched_ids") or [])
                for oid in item["expected_optics"]:
                    self.assertIn(oid, matched, f"Case #{idx} 缺光学卡 {oid}")


if __name__ == "__main__":
    unittest.main()
