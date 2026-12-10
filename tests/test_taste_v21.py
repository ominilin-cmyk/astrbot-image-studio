"""v2.1.0 风格档案、三档色彩优先级、影子分级回检、受控改写、二选一与 PPTX 溢出缩档专项单测。

严守零外网请求、零真实群发；全部使用纯虚构中性测试样例。
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image as PILImage
from pptx import Presentation

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

PLUGIN_ROOT = ensure_plugin_package()
KB_ROOT = PLUGIN_ROOT / "visual_kb"

from astrbot_plugin_image_studio.visual_kb import kb_router  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import GeminiAPIError, ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import (  # noqa: E402
    HarnessRequest,
    ImageHarnessEngine,
    _build_controlled_retry_prompt,
    _should_retry_from_verdict,
)
from astrbot_plugin_image_studio.intent import parse_intent, parse_ppt_command_rest  # noqa: E402
from astrbot_plugin_image_studio.pptx_builder import (  # noqa: E402
    build_editable_deck_pptx,
    build_editable_poster_pptx,
    resolve_palette_roles,
)

HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _png(color=(220, 225, 232), size=(960, 1280)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class TestTasteV21(unittest.TestCase):
    def test_01_style_profiles_integrity_mit_and_zero_keyword_overlap(self):
        cfg = json.loads((KB_ROOT / "core/style_profiles.json").read_text(encoding="utf-8"))
        profiles = cfg["profiles"]
        self.assertEqual(len(profiles), 7)

        seen_by_bucket: dict[tuple[str, str], dict[str, str]] = {}
        for prof in profiles:
            pid = prof["profile_id"]
            bucket = (prof["domain"], prof.get("submode", "all"))
            seen_by_bucket.setdefault(bucket, {})
            # 100% MIT 协议溯源
            for ref in prof["source_refs"]:
                self.assertEqual(ref["license"], "MIT", f"{pid} 存在非 MIT 溯源: {ref}")
            # 传给 Planner 的自然语言文本绝不含 #HEX
            for field in ("color_prompt_zh", "visual_direction_zh", "typography_feel_zh"):
                self.assertIsNone(HEX_RE.search(prof[field]), f"{pid}.{field} 不应包含 #HEX")
            # 同赛道/同子模式关键词严格零重叠
            for kw in prof["strong_keywords"] + prof["weak_keywords"]:
                k = kw.strip().lower()
                prev = seen_by_bucket[bucket].get(k)
                self.assertIsNone(prev, f"桶 {bucket} 关键词 '{k}' 同时出现在 {prev} 与 {pid}")
                seen_by_bucket[bucket][k] = pid

        # 21 种信息图版式全部存在于知识库
        comp = json.loads((KB_ROOT / "domains/poster/compositions_and_qa.json").read_text(encoding="utf-8"))
        valid_ids = {x["id"] for x in comp["baoyu_infographic_layouts_20"]}
        rule_ids = {r["id"] for r in cfg["infographic_layout_rules"]}
        self.assertEqual(len(rule_ids), 21)
        self.assertEqual(rule_ids - valid_ids, set())

    def test_02_three_tier_color_priority_and_routing(self):
        # Tier 1a: 品牌配色
        a1 = kb_router.match_and_activate("新品发布会海报，要求符合品牌配色")
        self.assertEqual(a1["color_policy"], "user_explicit_brand_palette_wins")
        self.assertEqual(a1["color_priority_tier"], 1)
        self.assertEqual(a1["selected_palettes"], [])

        # Tier 1b: 显式黑金 / 莫兰迪退让
        a2 = kb_router.match_and_activate("做一张黑金配色极简音乐会海报，午夜大提琴独奏会")
        self.assertEqual(a2["color_policy"], "user_explicit_color_or_lighting_wins")
        self.assertEqual(a2["color_priority_tier"], 1)
        self.assertEqual(a2["style_profile"]["profile_id"], "poster_editorial_clean")

        a_morandi = kb_router.match_and_activate("莫兰迪色系的周末读书会海报")
        self.assertEqual(a_morandi["color_policy"], "user_explicit_color_or_lighting_wins")
        self.assertEqual(a_morandi["color_priority_tier"], 1)

        # Tier 2: 点名扩展色板家族（和田三造 MIT）与 primary 特色色板（吉卜力 MIT）
        a_sanzo = kb_router.match_and_activate("和田三造复古印刷风格周末读书会海报")
        self.assertEqual(a_sanzo["color_policy"], "woken_extended_or_primary_matched")
        self.assertEqual(a_sanzo["color_priority_tier"], 2)
        self.assertTrue(any("dictionary-of-colour" in p["source_repo"] for p in a_sanzo["selected_palettes"]))

        a_ghibli = kb_router.match_and_activate("吉卜力配色夏日草坪市集海报")
        self.assertEqual(a_ghibli["color_policy"], "woken_extended_or_primary_matched")
        self.assertEqual(a_ghibli["color_priority_tier"], 2)
        self.assertTrue(any("ghibli" in p["source_repo"] for p in a_ghibli["selected_palettes"]))

        # Tier 3: 常规海报/PPT 直接用风格档案色板，跳过 _select_palettes
        a_t3 = kb_router.match_and_activate("晴屿里社区生活空间春季品牌招募海报，配色活泼")
        self.assertEqual(a_t3["color_policy"], "style_profile_palette")
        self.assertEqual(a_t3["color_priority_tier"], 3)
        self.assertEqual(a_t3["selected_palettes"], [])
        self.assertEqual(a_t3["style_profile"]["profile_id"], "poster_vibrant_print")

        # E09/E10/E11 PPT 路由区分 & 英文整词匹配防误伤
        p_corp = kb_router.match_and_activate("社区商业空间年度运营复盘与招商策略汇报，含活动排期", pptx_mode="editable_pptx", domain_override="ppt")
        self.assertEqual(p_corp["style_profile"]["profile_id"], "ppt_corporate_refined")
        p_warm = kb_router.match_and_activate("独立烘焙品牌麦田物语春季新品企划案，品牌故事，干净舒适活泼", pptx_mode="editable_pptx", domain_override="ppt")
        self.assertEqual(p_warm["style_profile"]["profile_id"], "ppt_warm_vector")
        p_tech = kb_router.match_and_activate("轻量级智能客服知识库检索架构原理解析", pptx_mode="visual_slide_pptx", domain_override="ppt")
        self.assertEqual(p_tech["style_profile"]["profile_id"], "ppt_blueprint_tech")
        # 带 "capital" 不应误匹配英文整词 "api"
        p_word = kb_router.match_and_activate("capital 年度合作计划", pptx_mode="editable_pptx", domain_override="ppt")
        self.assertEqual(p_word["style_profile_scores"]["ppt_blueprint_tech"], 0)

        # 显式指定 风格:xx 优先级最高且从 intent 剥离
        parsed_img = parse_intent("生图 海报 3:4 风格:丝网印 年度论坛公告")
        assert parsed_img is not None
        self.assertEqual(parsed_img.style_hint, "丝网印")
        self.assertNotIn("风格", parsed_img.prompt)
        a_exp = kb_router.match_and_activate(parsed_img.prompt, style_hint=parsed_img.style_hint)
        self.assertEqual(a_exp["style_profile"]["profile_id"], "poster_vibrant_print")

        parsed_ppt = parse_ppt_command_rest("生成PPT 5页 风格:蓝图 年度合作汇报")
        assert parsed_ppt is not None
        self.assertEqual(parsed_ppt.style_hint, "蓝图")
        self.assertEqual(parsed_ppt.ppt_pages, 5)
        self.assertNotIn("风格", parsed_ppt.prompt)

        # 动漫不套商业档案
        a_anime = kb_router.match_and_activate("动漫 暮色雨夜都市天台双人近景大透视交锋", has_reference_image=False)
        self.assertIsNone(a_anime["style_profile"])

    def test_03_infographic_dynamic_21_layouts(self):
        e04 = kb_router.match_and_activate("信息图 手冲咖啡与意式浓缩的区别对比图解")
        self.assertEqual(e04["style_profile"]["profile_id"], "infographic_morandi_journal")
        self.assertEqual(e04["domain_payload"]["recommended_infographic_layout"]["id"], "binary-comparison")

        e05 = kb_router.match_and_activate("信息图 软件需求从提出到上线复盘的五步闭环工作流原理解析")
        self.assertEqual(e05["style_profile"]["profile_id"], "infographic_schematic")
        self.assertEqual(e05["domain_payload"]["recommended_infographic_layout"]["id"], "circular-flow")

        e06 = kb_router.match_and_activate("信息图 电商用户从曝光到复购的五层增长漏斗图解")
        self.assertEqual(e06["domain_payload"]["recommended_infographic_layout"]["id"], "funnel")

    def test_04_shadow_critic_and_controlled_retry_anchor_guard(self):
        # 仅审美/风格偏离、无硬错时，即使 passed=False 也绝不触发 v1
        should, shadow = _should_retry_from_verdict(
            {"passed": False, "hard_fail_items": [], "taste_fail_items": ["留白略紧"], "style_drift_items": ["偏商务"]}
        )
        self.assertFalse(should)
        self.assertTrue(shadow)

        # 有硬错必触发 v1
        should2, _ = _should_retry_from_verdict(
            {"passed": True, "hard_fail_items": ["标题漏字"], "taste_fail_items": []}
        )
        self.assertTrue(should2)

        # 旧格式兼容
        should3, _ = _should_retry_from_verdict({"passed": "false", "failed_items": ["错字"]})
        self.assertTrue(should3)

        # retry_ops 规范化标点替换成功
        rp, strat, lost = _build_controlled_retry_prompt(
            orig_prompt="黑金配色音乐会海报，主标题：午夜大提琴，背景画了大门实景。",
            verdict={
                "hard_fail_items": ["背景错画大门"],
                "retry_ops": {
                    "replace": [{"find": "背景画了大门实景.", "with": "背景为深邃暗金光影舞台留白。"}],
                    "append": ["底部安静排版时间地点落款"],
                },
            },
            expected_texts=["午夜大提琴"],
            explicit_color_markers=["黑金"],
        )
        self.assertEqual(strat, "ops_applied")
        self.assertEqual(lost, [])
        self.assertIn("午夜大提琴", rp)
        self.assertIn("暗金光影舞台留白", rp)

        # retry_ops 替换意外丢失短硬锚点时自动回退原 prompt + 追加
        rp2, strat2, lost2 = _build_controlled_retry_prompt(
            orig_prompt="黑金配色音乐会海报，主标题：午夜大提琴，简约高端。",
            verdict={
                "hard_fail_items": ["字体偏糊"],
                "retry_ops": {
                    "replace": [{"find": "黑金配色音乐会海报，主标题：午夜大提琴", "with": "清新白底海报"}],
                    "append": ["字体清晰"],
                },
            },
            expected_texts=["午夜大提琴"],
            explicit_color_markers=["黑金"],
        )
        self.assertEqual(strat2, "fallback_append_anchor_guard")
        self.assertIn("午夜大提琴", lost2)
        self.assertIn("黑金", lost2)
        self.assertIn("午夜大提琴", rp2)
        self.assertIn("黑金", rp2)

    def test_05_v0_v1_compare_tie_fewer_and_degrade_plus_no_hex_in_prompts(self):
        class CompareStubClient:
            def __init__(self, mode: str):
                self.mode = mode
                self.image_prompts: list[str] = []
                self.planner_sys: list[str] = []
                self.compare_calls = 0

            async def generate_json(self, **kw):
                sys_p = kw.get("system_prompt", "")
                if "双图硬错对比裁判" in sys_p:
                    self.compare_calls += 1
                    if self.mode == "degrade":
                        raise GeminiAPIError("compare timeout")
                    if self.mode == "tie":
                        return JsonGenResult(
                            data={"image_a_hard_errors": ["轻微偏暗"], "image_b_hard_errors": ["轻微偏暗"], "summary": "平局"},
                            elapsed_sec=0.02, model="m", usage={},
                        )
                    # fewer: 图A 0错，图B 2错（由 order 决定赢家）
                    return JsonGenResult(
                        data={"image_a_hard_errors": [], "image_b_hard_errors": ["错字", "冒字"], "summary": "A更干净"},
                        elapsed_sec=0.02, model="m", usage={},
                    )
                if "视觉成品回检门禁" in sys_p:
                    return JsonGenResult(
                        data={
                            "passed": False,
                            "hard_fail_items": ["标题错字"],
                            "taste_fail_items": ["色块略密"],
                            "retry_ops": {"replace": [], "append": ["确保主标题星云市集清晰无误"]},
                        },
                        elapsed_sec=0.01, model="m", usage={},
                    )
                if "视觉大片演示文稿策划师" in sys_p:
                    self.planner_sys.append(sys_p)
                    return JsonGenResult(
                        data={
                            "safety_blocked": False,
                            "deck_title": "检索架构",
                            "slides": [
                                {"title": f"第{i}页", "image_prompt": f"第{i}页内容示意图", "speaker_notes": ""}
                                for i in range(1, 4)
                            ],
                        },
                        elapsed_sec=0.01, model="m", usage={},
                    )
                self.planner_sys.append(sys_p)
                return JsonGenResult(
                    data={
                        "safety_blocked": False,
                        "final_image_prompt": "星云市集海报，温润米黄纸底 #F5E6D0 配活力暖橙",
                        "expected_visible_texts": ["星云市集"],
                    },
                    elapsed_sec=0.01, model="m", usage={},
                )

            async def generate_image(self, **kw):
                self.image_prompts.append(kw.get("prompt", ""))
                return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                # 1. 平局留 v0，且 Planner / 画师 prompt 均不含 #HEX
                c_tie = CompareStubClient("tie")
                r_tie = await ImageHarnessEngine(client=c_tie, jobs_root=jobs).run(
                    HarnessRequest(prompt="星云市集秋季手作咖啡节海报", enable_v0_v1_compare=True, job_id="cmp_tie")
                )
                self.assertEqual(r_tie.selected_version, "v0")
                self.assertEqual(r_tie.compare_verdict["reason"], "tie_keep_v0")
                for sp in c_tie.planner_sys:
                    self.assertIsNone(HEX_RE.search(sp), f"Planner system_prompt 出现 #HEX: {sp}")
                for ip in c_tie.image_prompts:
                    self.assertIsNone(HEX_RE.search(ip), f"画师 prompt 出现 #HEX: {ip}")

                # 2. compare 异常自动降级交付 v1
                c_deg = CompareStubClient("degrade")
                r_deg = await ImageHarnessEngine(client=c_deg, jobs_root=jobs).run(
                    HarnessRequest(prompt="星云市集秋季手作咖啡节海报", enable_v0_v1_compare=True, job_id="cmp_deg")
                )
                self.assertEqual(r_deg.selected_version, "v1")
                self.assertTrue(r_deg.compare_verdict["compare_degraded"])

                # 3. 整图版 PPT 注入全局风格锁，且逐页自动关闭 v0/v1 二选一
                c_vis = CompareStubClient("tie")
                r_vis = await ImageHarnessEngine(client=c_vis, jobs_root=jobs).run(
                    HarnessRequest(
                        prompt="智能客服知识库检索架构原理解析 3页 整图版",
                        mode="ppt", ppt_mode="visual_slide_pptx", ppt_pages=3,
                        enable_v0_v1_compare=True, job_id="vis_lock",
                    )
                )
                self.assertEqual(r_vis.style_profile_id, "ppt_blueprint_tech")
                self.assertEqual(c_vis.compare_calls, 0)
                self.assertTrue(any("整套共享视觉风格" in p for p in c_vis.image_prompts))

        asyncio.run(_run())

    def test_06_pptx_overflow_shrink_and_notes_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            bg = Path(tmp) / "bg.png"
            bg.write_bytes(_png((245, 240, 230), (960, 1280)))
            long_title = "2026年度城市青年可持续生活方式共创论坛暨春季设计展览"
            long_sub = "探索低碳出行、循环材料、绿色建筑与社区公共美学的新可能与长期实践"
            out_p = Path(tmp) / "long_poster.pptx"
            roles = resolve_palette_roles(None, style_profile_roles={
                "bg_hex": "#FFFFFF", "card_hex": "#FFFFFF", "title_hex": "#1E3A5F",
                "body_hex": "#4A5568", "accent_hex": "#C9A227", "secondary_accent_hex": "#059669", "border_hex": "#E2E8F0",
            })
            build_editable_poster_pptx(
                out_p,
                bg_image_path=bg,
                spec={"eyebrow": "年度论坛", "title": long_title, "subtitle": long_sub, "highlights": ["免费预约"], "footer_lines": ["云杉艺术中心"]},
                palette_roles=roles,
            )
            prs_p = Presentation(str(out_p))
            all_txt = " ".join(s.text_frame.text for s in prs_p.slides[0].shapes if s.has_text_frame)
            # 底线：主副标题绝不截断
            self.assertIn(long_title, all_txt)
            self.assertIn(long_sub, all_txt)

            # 超长模型要点截断并把完整原文写入 speaker_notes
            bg_d = Path(tmp) / "bg_d.png"
            bg_d.write_bytes(_png((248, 250, 252), (1280, 720)))
            huge_desc = "这是一段由模型生成的非常冗长的商业要点描述用于验证溢出自动截断并保留原文至演讲者备注。" * 10
            out_d = Path(tmp) / "deck.pptx"
            build_editable_deck_pptx(
                out_d,
                cover_bg_path=bg_d,
                content_bg_path=bg_d,
                deck_spec={
                    "slides": [
                        {"layout": "title_cover", "title": long_title, "subtitle": long_sub, "items": []},
                        {"layout": "agenda_overview", "title": "超长要点测试", "items": [{"heading": "模块一", "desc": huge_desc} for _ in range(6)], "speaker_notes": "原有备注"},
                    ]
                },
                palette_roles=roles,
                layout_params={"use_secondary_accent": True},
            )
            prs_d = Presentation(str(out_d))
            s1_txt = " ".join(s.text_frame.text for s in prs_d.slides[0].shapes if s.has_text_frame)
            self.assertIn(long_title, s1_txt)
            s2_notes = prs_d.slides[1].notes_slide.notes_text_frame.text
            self.assertIn("原有备注", s2_notes)
            self.assertIn(huge_desc, s2_notes)
            s2_shapes_txt = " ".join(s.text_frame.text for s in prs_d.slides[1].shapes if s.has_text_frame)
            self.assertIn("…", s2_shapes_txt)

    def test_07_ppt_route_a_split_image_text_bullets_footer_and_prefix_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            cov = Path(tmp) / "cov.png"
            vis = Path(tmp) / "vis1.png"
            cov.write_bytes(_png((30, 60, 95), (1280, 720)))
            vis.write_bytes(_png((215, 165, 90), (1024, 768)))
            out_d = Path(tmp) / "route_a.pptx"
            roles = resolve_palette_roles(None, style_profile_roles={
                "bg_hex": "#F3F5F8", "card_hex": "#FFFFFF", "cover_panel_hex": "#162C46",
                "title_hex": "#162C46", "body_hex": "#3E4C5E", "accent_hex": "#D49B27",
                "secondary_accent_hex": "#0D9488", "accent_soft_hex": "#E7F4F2",
                "watermark_hex": "#E1E6EE", "border_hex": "#DCE3EC",
            })
            build_editable_deck_pptx(
                out_d,
                cover_bg_path=cov,
                deck_spec={
                    "slides": [
                        {"layout": "title_cover", "section_tag": "2026 年度汇报", "title": "社区商业升级方案", "subtitle": "空间与体验双轮驱动", "items": [], "footer": "示例项目"},
                        {
                            "layout": "split_image_text",
                            "section_tag": "01 · 空间体验",
                            "title": "打造全天候邻里会客厅",
                            "image_id": "img_1",
                            "image_caption": "阳光中庭与轻餐外摆示意图",
                            "items": [
                                {"tag": "高频", "heading": "早午轻餐补位", "bullets": ["引入现烤烘焙与精品咖啡", "延长工作日早晚营业时段"]},
                                {"tag": "体验", "heading": "亲子手作聚场", "bullets": ["周末开放公共草坪工作坊", "提升家庭客群停留时长"]},
                            ],
                            "footer": "结论：先补高频刚需，再放大周末停留价值",
                        },
                        {
                            "layout": "two_column_split",
                            "section_tag": "02 · 业态对比",
                            "title": "存量优化与增量引入",
                            "items": [
                                {"tag": "基本盘", "heading": "左栏｜日常便民服务", "bullets": ["稳定工作日高频客流", "保障租金现金流"]},
                                {"tag": "增长极", "heading": "右栏｜快闪体验试营", "bullets": ["低门槛验证新业态复购", "季度优胜劣汰"]},
                            ],
                            "footer": "结论：双轨并行控制招商试错成本",
                        },
                    ]
                },
                palette_roles=roles,
                slide_visuals={"img_1": vis},
            )
            prs = Presentation(str(out_d))
            self.assertEqual(len(prs.slides), 3)
            p2_txt = " ".join(s.text_frame.text for s in prs.slides[1].shapes if s.has_text_frame)
            self.assertIn("阳光中庭与轻餐外摆示意图", p2_txt)
            self.assertIn("结论：先补高频刚需", p2_txt)
            self.assertIn("引入现烤烘焙与精品咖啡", p2_txt)
            p3_txt = " ".join(s.text_frame.text for s in prs.slides[2].shapes if s.has_text_frame)
            self.assertNotIn("左栏｜", p3_txt)
            self.assertNotIn("右栏｜", p3_txt)
            self.assertIn("日常便民服务", p3_txt)
            self.assertIn("结论：双轨并行控制招商试错成本", p3_txt)

    def test_anime_planner_prompt_subtractive_and_contrast(self) -> None:
        act = kb_router.match_and_activate("动漫 暮色雨夜都市天台双人近景大透视交锋", has_reference_image=False)
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]
        sys_p = engine._build_image_planner_sys(
            act,
            has_refs=False,
            enable_color_rules=True,
            editable_poster=False,
        )
        self.assertIn("【结构化分段输出】", sys_p)
        self.assertIn("【显式排除】", sys_p)
        self.assertIn("clean deep shadow values", sys_p)
        self.assertIn("washed-out milky grey haze", sys_p)
        self.assertIn("不额外堆砌雕花暗纹", sys_p)
        self.assertNotIn("现代高精度日系动画厚涂", sys_p)
        self.assertNotIn("二阶赛璐璐", sys_p)
        self.assertNotIn("严格两阶硬边", sys_p)

    def test_oss_defaults_and_no_gpl_or_wechat_native(self) -> None:
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertFalse(schema["enable_v0_v1_compare"]["default"])
        meta = (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 3.0.0", meta)
        self.assertIn("weixin_oc", meta)
        self.assertIn(">=4.0.0,<5", meta)
        self.assertNotIn("wechat_native", meta)
        kb_code = (KB_ROOT / "kb_router.py").read_text(encoding="utf-8")
        self.assertNotIn("zhongguo-traditional-colors", kb_code)

    def test_general_route_planner_and_critic_no_poster_hijack(self) -> None:
        # 1. 普通角色/动物图默认进 general，不套商业档案、不乱套色板
        g1 = kb_router.match_and_activate("生成一个胖胖的蜘蛛 旁边是胖胖的小丑", has_reference_image=False)
        self.assertEqual(g1["domain"], "general")
        self.assertIsNone(g1["style_profile"])
        self.assertEqual(g1["style_selection_reason"], "skipped_general_freeform")
        self.assertEqual(g1["color_policy"], "none_matched_keep_user_brief_clean")
        self.assertEqual(g1["color_priority_tier"], 0)
        self.assertEqual(g1["selected_palettes"], [])
        self.assertEqual(g1["domain_payload"]["matched_templates"], [])

        # 2. Tier 1 显色与 Tier 2 点名 MIT 色板（ghibli）正常生效
        g_t1 = kb_router.match_and_activate("暮色雨夜的空旷街道，一只黑猫蹲在路灯下")
        self.assertEqual(g_t1["domain"], "general")
        self.assertEqual(g_t1["color_policy"], "user_explicit_color_or_lighting_wins")
        self.assertEqual(g_t1["color_priority_tier"], 1)

        g_t2 = kb_router.match_and_activate("吉卜力配色 夏日乡间小路上的白色小狗")
        self.assertEqual(g_t2["domain"], "general")
        self.assertEqual(g_t2["color_policy"], "woken_extended_or_primary_matched")
        self.assertEqual(g_t2["color_priority_tier"], 2)
        self.assertTrue(any("ghibli" in p["source_repo"] for p in g_t2["selected_palettes"]))

        # 3. 自由画风 风格:水彩 / 风格:插画 保持 general，不误切 ppt 或 poster
        g_wc = kb_router.match_and_activate("风格:水彩 一只橘猫趴在窗台打盹")
        self.assertEqual(g_wc["domain"], "general")
        self.assertIsNone(g_wc["style_profile"])
        self.assertEqual(g_wc["explicit_style_requested"], "水彩")

        g_ill = kb_router.match_and_activate("风格:插画 森林里的木屋")
        self.assertEqual(g_ill["domain"], "general")
        self.assertIsNone(g_ill["style_profile"])

        # 4. 显式点名商业档案或排版词切入 poster
        p_silk = kb_router.match_and_activate("风格:丝网印 夏日咖啡馆")
        self.assertEqual(p_silk["domain"], "poster")
        self.assertEqual(p_silk["style_profile"]["profile_id"], "poster_vibrant_print")

        p_journal = kb_router.match_and_activate("风格:手账 周末咖啡冲煮笔记")
        self.assertEqual(p_journal["domain"], "poster")
        self.assertEqual(p_journal["style_profile"]["profile_id"], "infographic_morandi_journal")

        self.assertEqual(kb_router.match_and_activate("手冲咖啡与意式浓缩对比图")["domain"], "poster")
        self.assertEqual(kb_router.match_and_activate("秋季音乐会邀请函")["domain"], "poster")

        # 5. 默认画幅、Planner/Critic 提示词与 editable_poster 兜底
        engine = ImageHarnessEngine(client=None, jobs_root=Path(tempfile.gettempdir()))  # type: ignore[arg-type]
        self.assertEqual(engine._infer_aspect_ratio(HarnessRequest(prompt="一只胖橘猫"), "general"), "1:1")
        self.assertEqual(engine._infer_aspect_ratio(HarnessRequest(prompt="秋季音乐节海报"), "poster"), "3:4")
        self.assertEqual(engine._infer_aspect_ratio(HarnessRequest(prompt="动漫少女"), "anime"), "16:9")

        sys_p = engine._build_image_planner_sys(g1, has_refs=False, enable_color_rules=True, editable_poster=False)
        self.assertIn("通用视觉提示词规划专家", sys_p)
        self.assertIn("严禁擅自改成海报或编造文字", sys_p)
        self.assertNotIn("【海报结构与落款】", sys_p)

        sys_wc = engine._build_image_planner_sys(g_wc, has_refs=False, enable_color_rules=True, editable_poster=False)
        self.assertIn("水彩", sys_wc)

        critic_p = engine._build_image_critic_sys(g1, has_refs=False, text_free=False, shadow_taste=True)
        self.assertIn("【通用纯图硬错核验】", critic_p)
        self.assertNotIn("【影子记录项", critic_p)

        req_ed = HarnessRequest(prompt="一只胖橘猫", editable_poster=True)
        dom_ov = req_ed.category_hint if req_ed.category_hint in ("poster", "anime", "ppt", "general") else None
        if req_ed.editable_poster and dom_ov is None:
            dom_ov = "poster"
        self.assertEqual(kb_router.match_and_activate(req_ed.prompt, domain_override=dom_ov)["domain"], "poster")


if __name__ == "__main__":
    unittest.main(verbosity=2)
