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

    def test_r3_punctuation_currency_equals_truncation_and_strict_rejection(self) -> None:
        """R3：保留正文逗号/千位分隔/分号/等号、全角符号与换行、超长截断告知、非法结构化拒绝不部分写入。"""
        import hashlib

        def _sha(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()

        def _slide_text(prs: Presentation, idx: int) -> str:
            return "\n".join(s.text_frame.text for s in prs.slides[idx].shapes if s.has_text_frame)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                img_calls = 0

                class _R3Client:
                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        if "PPT" in sys_p or "演示" in sys_p:
                            return JsonGenResult(
                                data={
                                    "safety_blocked": False,
                                    "deck_title": "R3多页",
                                    "cover_bg_prompt": "封面",
                                    "content_images": [],
                                    "slides": [
                                        {"layout": "title_cover", "title": "首页原题", "subtitle": "首页副题"},
                                        {"layout": "metrics_big_numbers", "title": "二页原题", "footer": "二页原结论", "items": []},
                                        {"layout": "timeline_or_closing", "title": "三页原题", "footer": "三页原结论", "items": []},
                                    ],
                                },
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净展馆", "poster_spec": {"title": "原标题", "subtitle": "原副标题"}},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal img_calls
                        img_calls += 1
                        return ImageGenResult(image_bytes=_png(color=(150 + img_calls, 180, 200)), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                eng = ImageHarnessEngine(client=_R3Client(), jobs_root=jobs)

                # --- 单页海报：全部涉及任务书表格用例 ---
                poster0 = await eng.run(HarnessRequest(prompt="测试海报 可编辑", editable_poster=True))
                poster_bg_sha = _sha(poster0.final_image_path)
                calls_after_init = img_calls

                for instr, expected_parts in [
                    ("标题=春天，你好 副标题=周六见", ("春天，你好", "周六见")),
                    ("标题=秋季音乐节，副标题=周六见", ("秋季音乐节", "周六见")),
                    ("标题=春风；又绿江南岸", ("春风；又绿江南岸",)),
                    ("落款=时间：2026年12月5日；地点：展厅A", ("时间：2026年12月5日", "地点：展厅A")),
                    ("落款=2026年12月5日；地点：展厅A", ("2026年12月5日", "地点：展厅A")),
                    ("副标题=时间：周六晚8点 地点：艺术馆", ("时间：周六晚8点 地点：艺术馆",)),
                    ("标题=春季大促，时间：周六", ("春季大促，时间：周六",)),
                ]:
                    res_p = await eng.run_followup_edit_text(job_dir_name=poster0.job_dir.name, instruction=instr, is_admin=True)
                    prs = Presentation(str(res_p.final_pptx_path))
                    txt = _slide_text(prs, 0)
                    for part in expected_parts:
                        self.assertIn(part, txt, f"{instr} 实开 PPTX 未保留 {part!r}: {txt!r}")
                    self.assertEqual(_sha(res_p.final_image_path), poster_bg_sha)
                    self.assertEqual(img_calls, calls_after_init)

                # 超长截断必须告知用户
                res_trunc = await eng.run_followup_edit_text(
                    job_dir_name=poster0.job_dir.name,
                    instruction="标题=这是一段明显超过十六个字上限的超长海报标题",
                    is_admin=True,
                )
                self.assertIn("截断", res_trunc.user_notice)
                self.assertIn("16", res_trunc.user_notice)

                # --- 多页可编辑 PPT：任务书表格 + 正文等号 + 全角符号换行 ---
                ppt0 = await eng.run(HarnessRequest(prompt="R3多页 3页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=3))
                ppt_cov_sha = _sha(ppt0.final_image_path)
                calls_after_ppt = img_calls

                # 1. P2 结论含千位逗号
                r_cur = await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction="P2 结论=营收1,200万元", is_admin=True)
                prs_cur = Presentation(str(r_cur.final_pptx_path))
                self.assertIn("营收1,200万元", _slide_text(prs_cur, 1))
                self.assertIn("首页原题", _slide_text(prs_cur, 0))
                self.assertIn("三页原题", _slide_text(prs_cur, 2))
                self.assertEqual(_sha(r_cur.final_image_path), ppt_cov_sha)

                # 2. P2 结论含逗号
                r_com = await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction="P2 结论=营收增长，利润下降", is_admin=True)
                prs_com = Presentation(str(r_com.final_pptx_path))
                self.assertIn("营收增长，利润下降", _slide_text(prs_com, 1))

                # 3. 跨页与同页继承
                r_multi = await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction="P2 标题=回顾 结论=稳中有进；P3 标题=展望", is_admin=True)
                prs_multi = Presentation(str(r_multi.final_pptx_path))
                t2 = _slide_text(prs_multi, 1)
                t3 = _slide_text(prs_multi, 2)
                self.assertIn("回顾", t2)
                self.assertIn("稳中有进", t2)
                self.assertIn("展望", t3)
                self.assertIn("三页原结论", t3)
                self.assertNotIn("稳中有进", t3)

                # 4. 正文等号
                r_eq = await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction="P2 结论=ROI=3.5，客流=1,200人", is_admin=True)
                self.assertIn("ROI=3.5，客流=1,200人", _slide_text(Presentation(str(r_eq.final_pptx_path)), 1))

                # 5. 全角符号 + 换行
                r_fw = await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction="P2 标题＝春雨，初晴\n结论：稳步增长；P3 标题：未来可期", is_admin=True)
                prs_fw = Presentation(str(r_fw.final_pptx_path))
                self.assertIn("春雨，初晴", _slide_text(prs_fw, 1))
                self.assertIn("稳步增长", _slide_text(prs_fw, 1))
                self.assertIn("未来可期", _slide_text(prs_fw, 2))
                self.assertEqual(img_calls, calls_after_ppt)

                # --- 非法结构化指令：必须报错拒绝、不部分写入 ---
                for bad_poster in (
                    "标题=正常 未知字段=丢弃",
                    "标题=正常 配色=蓝色",
                    "正文=新内容",
                    "标题=正常 结论=无效",
                    "P2 标题=越界",
                    "标题= 副标题=周六见",
                ):
                    with self.assertRaises(ValueError, msg=f"海报非法结构化应拒绝: {bad_poster}"):
                        await eng.run_followup_edit_text(job_dir_name=poster0.job_dir.name, instruction=bad_poster, is_admin=True)

                for bad_ppt in (
                    "P2 正文=新内容",
                    "P2 标题=正常 眉标=无效",
                    "P0 标题=非法",
                    "P2 标题=正常 P9 标题=越界",
                ):
                    with self.assertRaises(ValueError, msg=f"PPT非法结构化应拒绝: {bad_ppt}"):
                        await eng.run_followup_edit_text(job_dir_name=ppt0.job_dir.name, instruction=bad_ppt, is_admin=True)

        asyncio.run(_run())

    def test_r3_main_entry_nonadmin_bad_structured_zero_vlm_no_quota_and_truncation_notice(self) -> None:
        """经 main.py 入口验证：非管理员非法结构化 0 VLM/不扣配额，以及超长截断明确告知。"""
        import sqlite3
        from contextlib import closing
        from types import SimpleNamespace

        from astrbot.api.message_components import Plain
        from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin

        class _FakeEvent:
            def __init__(self, text: str, sender_id: str, is_admin: bool = False):
                self._text = text
                self._sender = sender_id
                self._is_admin = is_admin
                self.is_at_or_wake_command = True
                self._messages = [Plain(text)]
                self.message_obj = SimpleNamespace(raw_message={})
                self._extras = {}
                self.stopped = False
                self.sent = []

            def get_platform_name(self): return "qq_official"
            def get_sender_id(self): return self._sender
            def get_self_id(self): return "bot_1"
            def get_group_id(self): return ""
            def is_private_chat(self): return True
            def is_admin(self): return self._is_admin
            def get_messages(self): return self._messages
            def get_message_str(self): return self._text
            def set_extra(self, k, v): self._extras[k] = v
            def get_extra(self, k, default=None): return self._extras.get(k, default)
            def stop_event(self): self.stopped = True
            def plain_result(self, t): return t
            async def send(self, payload): self.sent.append(payload)

        def _sent_texts(ev: _FakeEvent) -> list[str]:
            out = []
            for m in ev.sent:
                chain = getattr(m, "chain", None)
                if chain:
                    for c in chain:
                        if hasattr(c, "text"):
                            out.append(str(c.text))
                elif isinstance(m, str):
                    out.append(m)
            return out

        def _has_file(ev: _FakeEvent) -> bool:
            for m in ev.sent:
                for c in (getattr(m, "chain", None) or []):
                    if hasattr(c, "file") or hasattr(c, "path"):
                        return True
            return False

        def _quota_used(db_path: Path, uid: str) -> int:
            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT used_count FROM daily_usage WHERE scope_type='followup_text' AND scope_id=?",
                    (f"qq_official:{uid}",),
                ).fetchone()
                return int(row[0]) if row else 0

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                jobs = tp / "jobs"
                db_path = tp / "state.db"
                counts = {"vlm": 0, "img": 0}

                class _MainR3Client:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        counts["vlm"] += 1
                        sys_p = str(kw.get("system_prompt") or "")
                        if "文本内容安全复核员" in sys_p:
                            return JsonGenResult(data={"safety_blocked": False, "safety_reason": ""}, elapsed_sec=0.01, model="m", usage={})
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        if "PPT" in sys_p or "演示" in sys_p:
                            return JsonGenResult(
                                data={
                                    "safety_blocked": False,
                                    "deck_title": "R3入口多页",
                                    "cover_bg_prompt": "封面",
                                    "content_images": [],
                                    "slides": [
                                        {"layout": "title_cover", "title": "首页原题", "subtitle": "首页副题"},
                                        {"layout": "metrics_big_numbers", "title": "二页原题", "footer": "二页原结论", "items": []},
                                        {"layout": "timeline_or_closing", "title": "三页原题", "footer": "三页原结论", "items": []},
                                    ],
                                },
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        return JsonGenResult(
                            data={"safety_blocked": False, "bg_image_prompt": "干净展馆", "poster_spec": {"title": "原标题", "subtitle": "原副标题"}},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        counts["img"] += 1
                        return ImageGenResult(image_bytes=_png(color=(160, 185, 210)), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin = ImageHarnessPlugin(
                    SimpleNamespace(),
                    config={
                        "enabled": True,
                        "owner_only": False,
                        "allowed_users": ["*"],
                        "allowed_groups": ["*"],
                        "user_cooldown_sec": 0,
                        "shared_state_db": str(db_path),
                        "jobs_root": str(jobs),
                    },
                )
                eng = ImageHarnessEngine(client=_MainR3Client(), jobs_root=jobs)
                poster0 = await eng.run(HarnessRequest(prompt="入口测试海报 可编辑", editable_poster=True))
                ppt0 = await eng.run(HarnessRequest(prompt="R3入口多页 3页", mode="ppt", ppt_mode="editable_pptx", ppt_pages=3))
                plugin._engine = eng

                for uid in ("u_bad1", "u_bad2", "u_trunc"):
                    plugin.policy_store.record_last_job(
                        scope_key=f"qq_official:dm:{uid}",
                        job_id=poster0.job_id,
                        job_dir_name=poster0.job_dir.name,
                        render_track="editable_poster_pptx",
                        ttl_sec=1800,
                    )
                plugin.policy_store.record_last_job(
                    scope_key="qq_official:dm:u_oob",
                    job_id=ppt0.job_id,
                    job_dir_name=ppt0.job_dir.name,
                    render_track="editable_pptx",
                    ttl_sec=1800,
                )

                flt = ImageHarnessFilter()

                # 1. 非管理员非法结构化字段：0 VLM、0 生图、不扣配额、不发文件、指针不变
                for uid, text in (
                    ("u_bad1", "改字 标题=正常 未知字段=丢弃"),
                    ("u_bad2", "改字 标题=正常 配色=蓝色"),
                ):
                    v0, i0 = counts["vlm"], counts["img"]
                    ev = _FakeEvent(text, sender_id=uid, is_admin=False)
                    self.assertTrue(flt.filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                    self.assertEqual(counts["vlm"], v0)
                    self.assertEqual(counts["img"], i0)
                    self.assertEqual(_quota_used(db_path, uid), 0)
                    self.assertFalse(_has_file(ev))
                    self.assertIn("已拒绝执行", "\n".join(_sent_texts(ev)))
                    last = plugin.policy_store.get_last_job(f"qq_official:dm:{uid}")
                    assert last is not None
                    self.assertEqual(last["job_dir_name"], poster0.job_dir.name)

                # 2. 非管理员越界页码：0 VLM、0 生图、净扣配额 0、不发文件、指针不变
                v0, i0 = counts["vlm"], counts["img"]
                ev_oob = _FakeEvent("改字 P9 标题=越界", sender_id="u_oob", is_admin=False)
                self.assertTrue(flt.filter(ev_oob, {}))
                await plugin.handle_image_harness(ev_oob)
                self.assertEqual(counts["vlm"], v0)
                self.assertEqual(counts["img"], i0)
                self.assertEqual(_quota_used(db_path, "u_oob"), 0)
                self.assertFalse(_has_file(ev_oob))
                self.assertIn("超出范围", "\n".join(_sent_texts(ev_oob)))
                last_oob = plugin.policy_store.get_last_job("qq_official:dm:u_oob")
                assert last_oob is not None
                self.assertEqual(last_oob["job_dir_name"], ppt0.job_dir.name)

                # 3. 非管理员超长截断：0 生图、发文件、告知截断与 16、更新指针且实开 PPTX 为前 16 字
                i0 = counts["img"]
                ev_tr = _FakeEvent("改字 标题=这是一段明显超过十六个字上限的超长海报标题", sender_id="u_trunc", is_admin=False)
                self.assertTrue(flt.filter(ev_tr, {}))
                await plugin.handle_image_harness(ev_tr)
                self.assertEqual(counts["img"], i0)
                self.assertTrue(_has_file(ev_tr))
                joined = "\n".join(_sent_texts(ev_tr))
                self.assertIn("截断", joined)
                self.assertIn("16", joined)
                last_tr = plugin.policy_store.get_last_job("qq_official:dm:u_trunc")
                assert last_tr is not None
                self.assertNotEqual(last_tr["job_dir_name"], poster0.job_dir.name)
                new_pptx = next((jobs / last_tr["job_dir_name"]).glob("*.pptx"))
                prs = Presentation(str(new_pptx))
                txt = "\n".join(s.text_frame.text for s in prs.slides[0].shapes if s.has_text_frame)
                self.assertIn("这是一段明显超过十六个字上限的超", txt)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
