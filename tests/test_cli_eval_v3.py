"""Phase 4（cli_eval.py 多后端升级 + L5 标定 + L6 双盲拼图与符号检验）离线单测。"""
from __future__ import annotations

import io
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.cli_eval import (  # noqa: E402
    build_arg_parser,
    build_blind_ab_grid,
    build_eval_client,
    compute_critic_calibration_metrics,
    run_l5_calibrate,
    run_l6_blind,
    synthesize_l5_defect_samples,
    two_sided_sign_test,
)
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.providers import UnifiedModelClient  # noqa: E402


def _png(color, size=(200, 300)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class CliEvalV3Tests(unittest.TestCase):
    def test_l5_synthesize_and_calibration_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            samples = synthesize_l5_defect_samples(Path(tmp) / "l5")
            self.assertEqual(len(samples), 3)
            self.assertTrue((Path(tmp) / "l5" / "l5_manifest.json").is_file())
            m = compute_critic_calibration_metrics([
                {"has_hard_defect": True, "predicted_fail": True},
                {"has_hard_defect": True, "predicted_fail": False},
                {"has_hard_defect": False, "predicted_fail": False},
                {"has_hard_defect": False, "predicted_fail": True},
            ])
            self.assertEqual(m["tp"], 1)
            self.assertEqual(m["fp"], 1)
            self.assertEqual(m["tn"], 1)
            self.assertEqual(m["fn"], 1)
            self.assertAlmostEqual(m["fpr"], 0.5)
            self.assertAlmostEqual(m["fnr"], 0.5)

    def test_l6_blind_ab_grid_and_sign_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            p1 = tp / "edit.png"
            p2 = tp / "regen.png"
            p1.write_bytes(_png((220, 80, 80)))
            p2.write_bytes(_png((80, 80, 220)))
            grid_p = tp / "grid.png"
            key = build_blind_ab_grid(p1, p2, grid_p, rng=random.Random(42))
            self.assertTrue(grid_p.is_file())
            self.assertEqual(set(key.values()), {"edit_v0", "regen"})

            sig = two_sided_sign_test(21, 30)
            self.assertTrue(sig["significant"])
            self.assertAlmostEqual(sig["p_value"], 0.042774, places=4)
            not_sig = two_sided_sign_test(18, 30)
            self.assertFalse(not_sig["significant"])

    def test_build_eval_client_with_unified_config_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_p = Path(tmp) / "cfg.json"
            cfg_p.write_text(
                json.dumps({
                    "vlm_provider": "openai_compat",
                    "vlm_api_base": "https://openrouter.ai/api/v1",
                    "vlm_api_key": "dummy_openrouter_test_token",
                    "vlm_model": "openai/gpt-6.2-sol",
                    "image_provider": "openrouter_images",
                    "image_api_base": "https://openrouter.ai/api/v1",
                    "image_api_key": "dummy_openrouter_test_token",
                    "image_model": "openai/gpt-image-2.6-sunburst",
                }),
                encoding="utf-8",
            )
            client = build_eval_client(config_json=cfg_p)
            self.assertIsInstance(client, UnifiedModelClient)

    def test_build_eval_client_missing_config_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                build_eval_client(config_json=Path(tmp) / "not_exists.json")

    def test_l5_calibrate_end_to_end_and_extended_synth(self) -> None:
        import asyncio

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                samples12 = synthesize_l5_defect_samples(tp / "s12", count=12)
                self.assertEqual(len(samples12), 12)
                self.assertTrue(any(not s["has_hard_defect"] for s in samples12))
                self.assertTrue(any(s["has_hard_defect"] for s in samples12))

                seen_sys: list[str] = []

                class _FakeCriticClient:
                    async def generate_json(self, **kw):
                        seen_sys.append(str(kw.get("system_prompt") or ""))
                        img_name = Path(kw["images"][0]).name
                        is_bad = "clean" not in img_name
                        return JsonGenResult(
                            data={
                                "passed": not is_bad,
                                "hard_fail_items": [{"item": "水印", "scope": "local", "fix": "移除"}] if is_bad else [],
                            },
                            elapsed_sec=0.01,
                            model="m",
                            usage={},
                        )

                rep = await run_l5_calibrate(tp / "out_l5", client=_FakeCriticClient(), synth_count=6)
                self.assertEqual(len(seen_sys), 6)
                self.assertTrue(all("视觉成品回检门禁" in s for s in seen_sys))
                self.assertEqual(rep["metrics"]["total"], 6)
                self.assertEqual(rep["metrics"]["fpr"], 0.0)
                self.assertEqual(rep["metrics"]["fnr"], 0.0)
                self.assertTrue((tp / "out_l5" / "l5_calibration_report.json").is_file())

        asyncio.run(_run())

    def test_l6_blind_end_to_end_and_score_sign_test(self) -> None:
        import asyncio

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                v0_1 = tp / "v0_1.png"
                v0_2 = tp / "v0_2.png"
                v0_1.write_bytes(_png((180, 180, 180)))
                v0_2.write_bytes(_png((160, 160, 160)))
                cases_p = tp / "cases.json"
                cases_p.write_text(
                    json.dumps([
                        {"id": "c1", "v0_path": str(v0_1), "orig_prompt": "少女持笔", "fix_instruction": "修正右手五指"},
                        {"id": "c2", "v0_path": str(v0_2), "orig_prompt": "展馆海报", "fix_instruction": "修正错别字"},
                    ], ensure_ascii=False),
                    encoding="utf-8",
                )

                calls: list[dict] = []

                class _FakeImgClient:
                    async def generate_image(self, **kw):
                        calls.append(kw)
                        color = (220, 90, 90) if kw.get("reference_images") else (90, 90, 220)
                        return ImageGenResult(image_bytes=_png(color), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                out_l6 = tp / "out_l6"
                rep_gen = await run_l6_blind(out_l6, client=_FakeImgClient(), cases_json=cases_p, seed=7)
                self.assertEqual(rep_gen["pair_count"], 2)
                self.assertEqual(len(calls), 4)
                self.assertTrue(bool(calls[0]["reference_images"]))
                self.assertIsNone(calls[1]["reference_images"])
                self.assertTrue((out_l6 / "blind_key.json").is_file())
                self.assertTrue((out_l6 / "grids" / "blind_c1.png").is_file())

                # 纯本地打分统计（0 API 调用）
                blind_key = json.loads((out_l6 / "blind_key.json").read_text(encoding="utf-8"))
                scores = []
                for cid, mp in blind_key.items():
                    win_side = "left" if mp["left"] == "edit_v0" else "right"
                    scores.append({"id": cid, "choice": win_side})
                scores_p = tp / "scores.json"
                scores_p.write_text(json.dumps(scores, ensure_ascii=False), encoding="utf-8")

                rep_score = await run_l6_blind(out_l6, scores_json=scores_p)
                self.assertEqual(rep_score["edit_wins"], 2)
                self.assertEqual(rep_score["regen_wins"], 0)
                self.assertTrue((out_l6 / "l6_sign_test_report.json").is_file())

        asyncio.run(_run())

    def test_cli_arg_parser_modes(self) -> None:
        parser = build_arg_parser()
        a1 = parser.parse_args(["--mode", "l5-calibrate", "--dry-run", "--synth-count", "10"])
        self.assertEqual(a1.mode, "l5-calibrate")
        self.assertTrue(a1.dry_run)
        self.assertEqual(a1.synth_count, 10)
        a2 = parser.parse_args(["--mode", "l6-blind", "--scores-json", "s.json"])
        self.assertEqual(a2.mode, "l6-blind")
        self.assertEqual(a2.scores_json, "s.json")


if __name__ == "__main__":
    unittest.main()
