"""Phase 3.5（A1 续改不重画）完整离线测试：口令防误伤、安全闭环、冷却/锁隔离、路径穿越与参数继承。"""
from __future__ import annotations

import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from pptx import Presentation

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.followup import (  # noqa: E402
    load_resume_manifest,
    parse_deterministic_text_edits,
    rebuild_parsed_intent_from_manifest,
    resolve_manifest_ref_files,
    write_resume_manifest,
)
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.intent import parse_followup_intent  # noqa: E402
from astrbot_plugin_image_studio.policy import PolicyConfig, PolicyDenied, SharedPolicyStore  # noqa: E402


def _png(color=(230, 225, 220), size=(600, 800)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FollowupResumeTests(unittest.TestCase):
    def test_intent_parsing_and_exact_regen_anchor(self) -> None:
        self.assertIsNone(parse_followup_intent("改字"))
        self.assertIsNone(parse_followup_intent("换色"))
        self.assertIsNone(parse_followup_intent("我想再来一张咖啡券"))
        r1 = parse_followup_intent("再来一张")
        self.assertIsNotNone(r1)
        assert r1 is not None
        self.assertEqual(r1.kind, "followup")
        self.assertEqual(r1.followup_action, "regen")

        r2 = parse_followup_intent("改字 标题=秋季音乐节 副标题=周六晚见")
        assert r2 is not None
        self.assertEqual(r2.followup_action, "edit_text")

        r3 = parse_followup_intent("换色 暖金")
        assert r3 is not None
        self.assertEqual(r3.followup_action, "recolor")

    def test_policy_isolation_cooldown_and_lock_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SharedPolicyStore(Path(tmp) / "state.db")
            cfg = PolicyConfig(owner_only=False, allowed_groups=["g1"], user_cooldown_sec=45, max_concurrency=1)

            # 群聊 A/B 严格隔离
            store.record_last_job(scope_key="qq:g1:uA", job_id="job_a", job_dir_name="job_a", render_track="editable_poster_pptx", ttl_sec=1800, now=1000.0)
            self.assertIsNotNone(store.get_last_job("qq:g1:uA", now=1500.0))
            self.assertIsNone(store.get_last_job("qq:g1:uB", now=1500.0))
            self.assertIsNone(store.get_last_job("qq:g1:uA", now=3000.0))  # TTL 过期

            # 5 秒续改冷却绝不覆盖 45 秒生图冷却
            lid = store.reserve(cfg, platform="qq", user_id="uA", group_id="g1", is_admin=False, now=1000.0)
            store.release(lid, refund=False, platform="qq", user_id="uA", group_id="g1", api_failed=False, cfg=cfg)
            store.check_and_touch_followup_cooldown(platform="qq", user_id="uA", is_admin=False, cooldown_sec=5, now=1001.0)
            # 生图冷却在 1020s 依然生效（未被 5 秒覆盖）
            with self.assertRaises(PolicyDenied):
                store.preflight_check(cfg, platform="qq", user_id="uA", group_id="g1", is_admin=False, now=1020.0)

            # 独立续改锁不占用 active_leases
            tok = store.acquire_followup_lock("qq:g1:uA", ttl_sec=60, now=1000.0)
            with self.assertRaises(PolicyDenied):
                store.acquire_followup_lock("qq:g1:uA", ttl_sec=60, now=1010.0)
            store.release_followup_lock("qq:g1:uA", tok)

            # followup_text 配额扣减与失败退回
            day = store.reserve_followup_text_quota(platform="qq", user_id="uA", is_admin=False, daily_limit=1, now=1000.0)
            with self.assertRaises(PolicyDenied):
                store.reserve_followup_text_quota(platform="qq", user_id="uA", is_admin=False, daily_limit=1, now=1001.0)
            store.refund_followup_text_quota(platform="qq", user_id="uA", day=day)
            store.reserve_followup_text_quota(platform="qq", user_id="uA", is_admin=False, daily_limit=1, now=1002.0)

    def test_followup_edit_text_safety_fail_closed_and_recolor_zero_image_calls(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                img_calls = 0
                vlm_calls = 0
                block_next = False

                class _FollowupClient:
                    async def generate_json(self, **kw):
                        nonlocal vlm_calls
                        vlm_calls += 1
                        sys_p = str(kw.get("system_prompt") or "")
                        if "文本内容安全复核员" in sys_p:
                            if block_next:
                                return JsonGenResult(data={"safety_blocked": True, "safety_reason": "违规文本"}, elapsed_sec=0.01, model="m", usage={})
                            return JsonGenResult(data={"safety_blocked": False, "safety_reason": ""}, elapsed_sec=0.01, model="m", usage={})
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净展馆", "poster_spec": {"title": "原标题", "subtitle": "原副标题"}},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_FollowupClient(), jobs_root=jobs)
                res0 = await eng.run(HarnessRequest(prompt="城市设计展海报 可编辑", editable_poster=True))
                self.assertEqual(img_calls, 1)
                self.assertTrue((res0.job_dir / "resume_manifest.json").is_file())

                # 1. 管理员确定性改字：0 生图、0 VLM
                vlm_before = vlm_calls
                res_adm = await eng.run_followup_edit_text(job_dir_name=res0.job_dir.name, instruction="标题=新秋艺术季", is_admin=True)
                self.assertEqual(img_calls, 1)
                self.assertEqual(vlm_calls, vlm_before)
                prs = Presentation(str(res_adm.final_pptx_path))
                all_txt = "\n".join(s.text_frame.text for s in prs.slides[0].shapes if s.has_text_frame)
                self.assertIn("新秋艺术季", all_txt)

                # 2. 非管理员确定性改字：必须过安全复核（fail-closed）
                block_next = True
                res_blk = await eng.run_followup_edit_text(job_dir_name=res_adm.job_dir.name, instruction="标题=违规词测试", is_admin=False)
                self.assertEqual(res_blk.status, "SAFETY_BLOCKED")
                self.assertIsNone(res_blk.final_pptx_path)

                # 3. 换色：0 生图调用，回复注明底图不变
                res_rc = await eng.run_followup_recolor(job_dir_name=res_adm.job_dir.name, color_query="黑金")
                self.assertEqual(img_calls, 1)
                self.assertIn("底图不变", res_rc.user_notice)

                # 4. 路径穿越拦截
                self.assertIsNone(load_resume_manifest(jobs, "../escape"))

        asyncio.run(_run())

    def test_regen_manifest_inherits_refs_and_gif_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / "job_123"
            jdir.mkdir()
            (jdir / "ref_1.png").write_bytes(_png())
            mf = {
                "job_id": "job_123",
                "render_track": "gif",
                "original_prompt": "小猫眨眼",
                "request": {"kind": "edit", "mode": "edit", "output_gif": True, "aspect_ratio": "1:1"},
                "files": {"ref_files": ["ref_1.png"]},
            }
            write_resume_manifest(jdir, mf)
            refs, missing = resolve_manifest_ref_files(jdir, mf)
            self.assertFalse(missing)
            self.assertEqual(len(refs), 1)
            rebuilt = rebuild_parsed_intent_from_manifest(mf, tweak="加快节奏")
            self.assertEqual(rebuilt.kind, "edit")
            self.assertTrue(rebuilt.output_gif)
            self.assertIn("加快节奏", rebuilt.prompt)

    def test_p1_1_multifield_space_edit_and_p1_2_palette_lookup_and_p2_6_ref_carry(self) -> None:
        from astrbot_plugin_image_studio.followup import apply_text_patch
        from astrbot_plugin_image_studio.visual_kb.kb_router import resolve_palette_by_name

        # P1-1：空格分隔多字段不再被吞并
        p_poster = parse_deterministic_text_edits("标题=秋季音乐节 副标题=周六晚见", "editable_poster_pptx")
        self.assertEqual(p_poster, {"title": "秋季音乐节", "subtitle": "周六晚见"})

        p_ppt = parse_deterministic_text_edits("P2 标题=核心指标 结论=增长30% P3 标题=未来展望", "editable_pptx")
        self.assertEqual(
            p_ppt,
            {"slides": {1: {"title": "核心指标", "footer": "增长30%"}, 2: {"title": "未来展望"}}},
        )

        # P2-7：apply_text_patch 统一截断超长标题
        patched = apply_text_patch({"title": "旧"}, "editable_poster_pptx", {"title": "这是一段超过十六个字的超长主标题测试文本"})
        self.assertEqual(len(patched["title"]), 16)

        # P1-2：非预设色板（entries 键 + 中文别名）可命中，单字符拒绝
        for q in ("吉卜力", "和田三造", "cool"):
            mat, lbl = resolve_palette_by_name(q)
            self.assertIsNotNone(mat, f"换色查询 {q} 应命中内置色板")
            self.assertTrue(bool(lbl))
        self.assertEqual(resolve_palette_by_name("a"), (None, ""))

        # P2-6 & P2-7：带参考图生成可编辑海报 -> 改字保留 ref_files -> 空补丁抛 ValueError -> 吉卜力换色 0 生图
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                ref_p = Path(tmp) / "orig_ref.png"
                ref_p.write_bytes(_png(color=(120, 160, 200)))
                img_calls = 0

                class _RefFollowupClient:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "文案精修与安全复核助手" in sys_p:
                            return JsonGenResult(data={"safety_blocked": False, "patch": {}}, elapsed_sec=0.01, model="m", usage={})
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净展馆", "poster_spec": {"title": "原标题", "subtitle": "原副标题"}},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_RefFollowupClient(), jobs_root=jobs)
                res0 = await eng.run(
                    HarnessRequest(prompt="城市展海报 可编辑", editable_poster=True, reference_images=[ref_p])
                )
                self.assertEqual(img_calls, 1)

                res1 = await eng.run_followup_edit_text(
                    job_dir_name=res0.job_dir.name, instruction="标题=新秋艺术季 副标题=周六见", is_admin=True
                )
                loaded = load_resume_manifest(jobs, res1.job_dir.name)
                assert loaded is not None
                refs_after, missing_after = resolve_manifest_ref_files(loaded[0], loaded[1])
                self.assertFalse(missing_after)
                self.assertEqual(len(refs_after), 1)

                # 空补丁必须抛 ValueError（便于退配额）
                with self.assertRaises(ValueError):
                    await eng.run_followup_edit_text(job_dir_name=res1.job_dir.name, instruction="帮我随便润色一下", is_admin=False)

                # 非预设换色：吉卜力，0 生图调用
                res2 = await eng.run_followup_recolor(job_dir_name=res1.job_dir.name, color_query="吉卜力")
                self.assertEqual(img_calls, 1)
                self.assertTrue(res2.final_pptx_path and res2.final_pptx_path.is_file())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
