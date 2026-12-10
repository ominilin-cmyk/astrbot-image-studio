"""L4 PPTX 静态布局 lint 与畸形语料回归测试。"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package
from pptx_lint import lint_pptx

ensure_plugin_package()

from astrbot_plugin_image_studio.pptx_builder import (  # noqa: E402
    build_editable_deck_pptx,
    build_editable_poster_pptx,
    generate_gradient_fallback_cover,
    resolve_palette_roles,
)


def _png(color=(230, 225, 215), size=(960, 1280)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class PptxLintTests(unittest.TestCase):
    def test_malformed_and_long_text_deck_passes_static_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            roles = resolve_palette_roles(None)
            cov = generate_gradient_fallback_cover(tp / "cov.png", roles)
            slides = [{"layout": "title_cover", "title": "超长标题测试" * 8, "subtitle": "Mixed 中英 Subtitle " * 6, "items": []}]
            for i in range(1, 14):
                slides.append({
                    "layout": "split_image_text" if i % 3 == 0 else "bento_grid",
                    "title": f"第{i}页 业务专题",
                    "items": [] if i == 5 else [{"heading": "核心指标", "bullets": ["要点" * 12, "补充说明" * 10]}],
                    "footer": "结论：保持稳健节奏",
                })
            slides.append({"layout": "timeline_or_closing", "title": "感谢聆听", "items": [{"heading": "联系我们", "desc": "城市设计艺术中心 · 官方服务台"}]})
            out = build_editable_deck_pptx(
                tp / "deck15.pptx",
                cover_bg_path=cov,
                deck_spec={"slides": slides},
                palette_roles=roles,
                cover_is_fallback=True,
            )
            report = lint_pptx(out, expected_slides=15)
            self.assertTrue(report["ok"], f"PPTX lint 失败: {report['errors']}")

    def test_editable_poster_passes_static_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            bg = tp / "bg.png"
            bg.write_bytes(_png())
            out = build_editable_poster_pptx(
                tp / "poster.pptx",
                bg_image_path=bg,
                spec={
                    "eyebrow": "2026 AUTUMN",
                    "title": "城市光影艺术季特展",
                    "subtitle": "探索现代空间与自然光的诗意对话",
                    "highlights": ["免费预约", "周末夜场", "亲子导览"],
                    "footer_lines": ["时间：2026年10月1日 - 10月31日", "地点：城市设计艺术中心"],
                },
            )
            report = lint_pptx(out, expected_slides=1)
            self.assertTrue(report["ok"], f"海报 PPTX lint 失败: {report['errors']}")

    def test_s3_layout_probe_tiers_and_accent_respects_user_explicit_color(self) -> None:
        from astrbot_plugin_image_studio.layout_probe import (
            bake_gradient_scrim_png,
            pick_adaptive_accent,
            select_poster_preset,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            # 1. 纯浅底 -> direct 无卡片压字
            clean_bg = tp / "clean.png"
            clean_bg.write_bytes(_png((245, 245, 245), (600, 800)))
            r_clean = select_poster_preset(clean_bg, "3:4")
            self.assertEqual(r_clean["overlay"]["tier"], "direct")
            self.assertEqual(r_clean["overlay"]["title_hex"], "#14181F")

            # 2. 高频棋盘噪点底 -> card 实体卡片
            noisy = Image.new("RGB", (512, 512))
            px = [(255, 255, 255) if ((x + y) % 2 == 0) else (10, 10, 10) for y in range(512) for x in range(512)]
            noisy.putdata(px)
            noisy_bg = tp / "noisy.png"
            noisy.save(noisy_bg, format="PNG")
            r_noisy = select_poster_preset(noisy_bg, "3:4")
            self.assertEqual(r_noisy["overlay"]["tier"], "card")

            # 3. 渐变 PNG 保留 RGBA 透明通道
            scrim = bake_gradient_scrim_png(tp / "scrim.png", size=(300, 120), base_rgb=(15, 23, 42))
            with Image.open(scrim) as im:
                self.assertEqual(im.mode, "RGBA")

            # 4. 强调色严格避让用户显式色策略
            acc = pick_adaptive_accent((220, 40, 40), 240.0, "#C9A227", "user_explicit_color_or_lighting_wins")
            self.assertEqual(acc, "#C9A227")

            # 5. P2-8：渐变档在极端黑白高反差下尾部对比度不足 4.5 必须降级为 card
            from astrbot_plugin_image_studio.layout_probe import choose_overlay_tier

            extreme_grad = choose_overlay_tier({"edge_density": 0.12, "luma_std": 90.0, "luma_p10": 5.0, "luma_p90": 250.0, "luma_mean": 120.0})
            self.assertEqual(extreme_grad["tier"], "card")

            # 6. P1-5 & P2-8：暗色高噪杂黄底（card 档）+ 16:9 左栏长标题均正常通过 lint 且白卡上不出现低对比浅黄强调色
            dark_yellow_noisy = Image.new("RGB", (640, 360))
            px2 = [(250, 230, 40) if ((x + y) % 2 == 0) else (12, 12, 16) for y in range(360) for x in range(640)]
            dark_yellow_noisy.putdata(px2)
            dy_bg = tp / "dy_noisy.png"
            dark_yellow_noisy.save(dy_bg, format="PNG")
            out_card = build_editable_poster_pptx(
                tp / "poster_card_dark.pptx",
                bg_image_path=dy_bg,
                aspect_ratio="16:9",
                spec={
                    "eyebrow": "AUTUMN GALA",
                    "title": "城市光影艺术季开幕盛典特别企划",
                    "subtitle": "沉浸式空间美学与光影艺术的跨界对话",
                    "highlights": ["免费预约", "夜场限定"],
                    "footer_lines": ["2026年10月 · 城市设计艺术中心"],
                },
            )
            rep = lint_pptx(out_card, expected_slides=1)
            self.assertTrue(rep["ok"], f"卡片档 16:9 海报 lint 失败: {rep['errors']}")


if __name__ == "__main__":
    unittest.main()
