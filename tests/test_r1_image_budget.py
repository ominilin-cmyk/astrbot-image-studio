"""R1 专项回归测试：全局每日预算按实际生图/GIF 提交请求计数（临时 SQLite + 模拟出口）。"""
from __future__ import annotations

import asyncio
from contextlib import closing
import io
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot.api.message_components import Plain  # noqa: E402
from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import HarnessRequest, ImageHarnessEngine  # noqa: E402
from astrbot_plugin_image_studio.main import ImageHarnessFilter, ImageHarnessPlugin  # noqa: E402
from astrbot_plugin_image_studio.policy import PolicyConfig, PolicyDenied, SharedPolicyStore  # noqa: E402


def _png_bytes(color=(180, 200, 220)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


def _gif_bytes() -> bytes:
    buf = io.BytesIO()
    f1 = PILImage.new("RGB", (16, 16), (255, 0, 0))
    f2 = PILImage.new("RGB", (16, 16), (0, 255, 0))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=120, loop=0)
    return buf.getvalue()


class _FakeEvent:
    def __init__(self, platform: str, text: str, sender_id: str = "u1", group_id: str = "", is_admin: bool = True):
        self._platform = platform
        self._text = text
        self._sender = sender_id
        self._group = group_id
        self._is_admin = is_admin
        self.is_at_or_wake_command = True
        self._messages = [Plain(text)]
        self.message_obj = SimpleNamespace(raw_message={})
        self._extras = {}
        self.stopped = False
        self.sent = []

    def get_platform_name(self): return self._platform
    def get_sender_id(self): return self._sender
    def get_self_id(self): return "bot_1"
    def get_group_id(self): return self._group
    def is_private_chat(self): return not bool(self._group)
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


class _VisualPptFakeClient:
    def __init__(self, *, pages: int = 6, retry_pages: set[int] | None = None, fail_after_submits: int | None = None):
        self.pages = pages
        self.retry_pages = retry_pages or set()
        self.fail_after_submits = fail_after_submits
        self.image_submits = 0
        self.critic_seen: set[int] = set()

    def min_image_timeout_sec(self) -> float:
        return 1.0

    async def generate_json(self, **kw):
        sys_p = str(kw.get("system_prompt") or "")
        usr_p = str(kw.get("user_prompt") or "")
        if "视觉成品回检门禁" in sys_p:
            for pno in self.retry_pages:
                if f"第{pno}页" in usr_p and pno not in self.critic_seen:
                    self.critic_seen.add(pno)
                    return JsonGenResult(
                        data={"passed": False, "hard_fail_items": [{"item": "文字不清", "scope": "global", "fix": "重画"}]},
                        elapsed_sec=0.01, model="m", usage={},
                    )
            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
        return JsonGenResult(
            data={
                "safety_blocked": False,
                "deck_title": "预算验证",
                "slides": [{"title": f"第{i}页", "image_prompt": f"第{i}页画面", "speaker_notes": f"备注{i}"} for i in range(1, self.pages + 1)],
            },
            elapsed_sec=0.01, model="m", usage={},
        )

    async def generate_image(self, **kw):
        self.image_submits += 1
        if self.fail_after_submits is not None and self.image_submits >= self.fail_after_submits:
            raise asyncio.TimeoutError("simulated upstream timeout after submit")
        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})


class TestR1ImageBudget(unittest.TestCase):
    def _make_plugin(self, tmp_path: Path, global_limit: int, max_conc: int = 1) -> ImageHarnessPlugin:
        return ImageHarnessPlugin(
            SimpleNamespace(),
            config={
                "enabled": True,
                "owner_only": False,
                "allowed_users": ["*"],
                "allowed_groups": ["*"],
                "user_cooldown_sec": 0,
                "per_user_daily_limit": 20,
                "per_group_daily_limit": 50,
                "global_daily_limit": global_limit,
                "max_concurrency": max_conc,
                "shared_state_db": str(tmp_path / "state.db"),
                "jobs_root": str(tmp_path / "jobs"),
                "visual_ppt_max_deck_retries": 2,
            },
        )

    def _attempt_used(self, db_path: Path) -> int:
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT used_count FROM daily_usage WHERE scope_type='image_attempt' AND scope_id='all'"
            ).fetchone()
            return int(row[0]) if row else 0

    def test_01_limit_5_rejects_6_page_visual_ppt_zero_requests(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=5)
                client = _VisualPptFakeClient(pages=6)
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()
                ev = _FakeEvent("qq_official", "@bot 生成PPT 测试主题 6页 整图版", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)

                self.assertEqual(client.image_submits, 0, "余量 5 不够 6 页整图时必须 0 次生图请求")
                self.assertEqual(self._attempt_used(tp / "state.db"), 0)
                txts = "\n".join(_sent_texts(ev))
                self.assertIn("6", txts)
                self.assertIn("5", txts)

        asyncio.run(_run())

    def test_02_limit_6_preserves_all_6_drafts_skips_retry(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=6)
                client = _VisualPptFakeClient(pages=6, retry_pages={1})
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()
                ev = _FakeEvent("qq_official", "@bot 生成PPT 测试主题 6页 整图版", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)

                self.assertEqual(client.image_submits, 6, "余量 6 应保证 6 张初稿并跳过第 1 页重画")
                self.assertEqual(self._attempt_used(tp / "state.db"), 6)

        asyncio.run(_run())

    def test_03_limit_8_allows_6_plus_2_retries_then_blocks_9th(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=8)
                client = _VisualPptFakeClient(pages=6, retry_pages={1, 2})
                plugin._engine = ImageHarnessEngine(client=client, jobs_root=tp / "jobs")
                flt = ImageHarnessFilter()
                ev1 = _FakeEvent("qq_official", "@bot 生成PPT 测试主题 6页 整图版", sender_id="u1")
                self.assertTrue(flt.filter(ev1, {}))
                await plugin.handle_image_harness(ev1)
                self.assertEqual(client.image_submits, 8)
                self.assertEqual(self._attempt_used(tp / "state.db"), 8)

                # 第 9 次新请求被拒绝
                c2 = _VisualPptFakeClient(pages=1)
                plugin._engine = ImageHarnessEngine(client=c2, jobs_root=tp / "jobs")
                ev2 = _FakeEvent("qq_official", "生图 蓝天白云", sender_id="u1")
                self.assertTrue(flt.filter(ev2, {}))
                await plugin.handle_image_harness(ev2)
                self.assertEqual(c2.image_submits, 0)
                self.assertEqual(self._attempt_used(tp / "state.db"), 8)

        asyncio.run(_run())

    def test_04_qq_and_wechat_independent_connections_race_for_last_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.db"
            cfg = PolicyConfig(
                owner_only=False,
                allowed_users=("*",),
                allowed_groups=("*",),
                max_concurrency=4,
                user_cooldown_sec=0,
                per_user_daily_limit=10,
                per_group_daily_limit=10,
                global_daily_limit=1,
            )
            barrier = threading.Barrier(2)
            winners = []
            denied = []

            # 先初始化数据库，再让两个独立数据库连接同时争抢最后 1 次
            SharedPolicyStore(db_path)
            def worker(plat: str, uid: str):
                store = SharedPolicyStore(db_path)
                barrier.wait()
                try:
                    lid = store.reserve(cfg, platform=plat, user_id=uid, group_id="", is_admin=False)
                    store.consume_image_attempt(lease_id=lid, op_id=f"{plat}:op1", limit=1, use_reserved=False)
                    winners.append(plat)
                    store.release(lid, refund=False, platform=plat, user_id=uid, group_id="", cfg=cfg)
                except PolicyDenied:
                    denied.append(plat)

            t_qq = threading.Thread(target=worker, args=("qq_official", "u_qq"))
            t_wx = threading.Thread(target=worker, args=("weixin_oc", "u_wx"))
            t_qq.start()
            t_wx.start()
            t_qq.join()
            t_wx.join()

            self.assertEqual(len(winners), 1, f"仅一端应争抢到最后 1 次: winners={winners}, denied={denied}")
            self.assertEqual(len(denied), 1)
            self.assertEqual(self._attempt_used(db_path), 1)

    def test_05_partial_submit_then_timeout_keeps_used_releases_reserved_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            store = SharedPolicyStore(db_path)
            cfg = PolicyConfig(owner_only=False, allowed_users=("*",), global_daily_limit=10, user_cooldown_sec=0)
            lid = store.reserve(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=False)
            store.reserve_image_attempts(lease_id=lid, count=6, limit=10)
            store.consume_image_attempt(lease_id=lid, op_id="op_1", limit=10, use_reserved=True)
            store.consume_image_attempt(lease_id=lid, op_id="op_2", limit=10, use_reserved=True)
            # 重复 op_id 不重复记账
            store.consume_image_attempt(lease_id=lid, op_id="op_2", limit=10, use_reserved=True)
            # 超时释放：退个人任务次数，但已用 2 次生图保留，未用 4 次释放
            store.release(lid, refund=True, platform="qq_official", user_id="u1", group_id="", cfg=cfg)
            store.release(lid, refund=True, platform="qq_official", user_id="u1", group_id="", cfg=cfg)
            store.release_image_reservations(lid)
            self.assertEqual(self._attempt_used(db_path), 2)
            usage = store.get_image_attempt_usage()
            self.assertEqual(usage["reserved"], 0)
            self.assertEqual(usage["used"], 2)

    def test_06_legacy_db_upgrade_midnight_and_expired_lease_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # 构造仅有旧版 5 张表的存量库
            with closing(sqlite3.connect(db_path)) as conn:
                conn.executescript(
                    """
                    CREATE TABLE active_leases (lease_id TEXT PRIMARY KEY, platform TEXT NOT NULL, user_id TEXT NOT NULL, expires_at REAL NOT NULL);
                    CREATE TABLE daily_usage (day TEXT NOT NULL, scope_type TEXT NOT NULL, scope_id TEXT NOT NULL, used_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, scope_type, scope_id));
                    CREATE TABLE user_cooldowns (user_key TEXT PRIMARY KEY, until_ts REAL NOT NULL);
                    CREATE TABLE circuit_state (id INTEGER PRIMARY KEY CHECK (id = 1), consecutive_failures INTEGER NOT NULL DEFAULT 0, open_until REAL NOT NULL DEFAULT 0);
                    CREATE TABLE user_last_jobs (scope_key TEXT PRIMARY KEY, job_id TEXT NOT NULL, job_dir_name TEXT NOT NULL, render_track TEXT NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL);
                    INSERT INTO circuit_state (id, consecutive_failures, open_until) VALUES (1, 0, 0);
                    INSERT INTO daily_usage (day, scope_type, scope_id, used_count) VALUES ('2026-12-20', 'global', 'all', 99);
                    """
                )
                future_ts = time.time() + 86400 * 365
                conn.execute(
                    "INSERT INTO user_last_jobs VALUES ('qq:dm:u1', 'j_old', 'job_old', 'poster', 1000.0, ?)",
                    (future_ts,),
                )
                conn.commit()

            store = SharedPolicyStore(db_path)
            self.assertIsNotNone(store.get_last_job("qq:dm:u1", now=2000.0))
            # 旧 ('global','all') 99 次不能误算成今日 image_attempt
            t_day1 = time.mktime((2026, 12, 20, 23, 59, 0, 0, 0, -1))
            t_day2 = time.mktime((2026, 12, 21, 0, 1, 0, 0, 0, -1))
            cfg = PolicyConfig(owner_only=False, allowed_users=("*",), global_daily_limit=5, user_cooldown_sec=0)
            lid = store.reserve(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=True, now=t_day1)
            store.reserve_image_attempts(lease_id=lid, count=4, limit=5, now=t_day1, expires_at=t_day1 + 600)
            store.consume_image_attempt(lease_id=lid, op_id="m_1", limit=5, use_reserved=True, now=t_day1)
            # 跨午夜：第 1 天留 1，未用 3 释放；第 2 天重新申请当日剩余需求并消费 1
            store.consume_image_attempt(lease_id=lid, op_id="m_2", limit=5, use_reserved=True, now=t_day2)
            self.assertEqual(store.get_image_attempt_usage(day="2026-12-20", now=t_day2)["used"], 1)
            self.assertEqual(store.get_image_attempt_usage(day="2026-12-20", now=t_day2)["reserved"], 0)
            self.assertEqual(store.get_image_attempt_usage(day="2026-12-21", now=t_day2)["used"], 1)
            # 模拟进程崩溃重启后租约过期回收
            store2 = SharedPolicyStore(db_path)
            expired_usage = store2.get_image_attempt_usage(day="2026-12-21", now=t_day1 + 700)
            self.assertEqual(expired_usage["reserved"], 0)
            self.assertEqual(expired_usage["used"], 1)

    def test_07_all_modes_accounting_and_followup(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=50)
                flt = ImageHarnessFilter()
                ref_png = tp / "ref.png"
                ref_png.write_bytes(_png_bytes((100, 150, 200)))

                counts = {"gen": 0, "gif": 0, "before_submit": 0}

                class _AllModeClient:
                    def __init__(self, gif_backend: str = ""):
                        self.config = SimpleNamespace(
                            image=SimpleNamespace(provider="openai_images"),
                            gif=SimpleNamespace(backend=gif_backend),
                            gif_backend=gif_backend,
                        )
                        self.gif_backend = gif_backend

                    def resolve_gif_backend(self) -> str:
                        return self.gif_backend or "codex_sandbox"

                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        sys_p = str(kw.get("system_prompt") or "")
                        if "视觉成品回检门禁" in sys_p:
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        if "循环 GIF" in sys_p:
                            return JsonGenResult(
                                data={"safety_blocked": False, "strategy": "layered_motion", "gif_prompt": "眨眼", "base_image_prompt": "小猫"},
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        if "PPT" in sys_p or "演示" in sys_p:
                            return JsonGenResult(
                                data={
                                    "safety_blocked": False,
                                    "deck_title": "全模式",
                                    "cover_bg_prompt": "封面场景",
                                    "content_images": [{"id": "img_1", "caption": "图1", "prompt": "内页场景1"}],
                                    "slides": [
                                        {"layout": "title_cover", "title": "封面"},
                                        {"layout": "split_image_text", "title": "第2页", "image_id": "img_1"},
                                        {"layout": "timeline_or_closing", "title": "总结"},
                                    ],
                                },
                                elapsed_sec=0.01, model="m", usage={},
                            )
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "image_prompt": "干净海报",
                                "bg_image_prompt": "干净底图",
                                "poster_spec": {"title": "原标题", "subtitle": "原副标题"},
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, *args, before_submit=None, **kw):
                        if before_submit is not None:
                            await before_submit()
                            counts["before_submit"] += 1
                        counts["gen"] += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                    async def generate_gif(self, *args, before_submit=None, **kw):
                        if before_submit is not None:
                            await before_submit()
                            counts["before_submit"] += 1
                        counts["gif"] += 1
                        return ImageGenResult(image_bytes=_gif_bytes(), mime_type="image/gif", elapsed_sec=0.01, model="gif", usage={})

                def _total() -> int:
                    return counts["gen"] + counts["gif"]

                # 1. 普通生图（1 次）
                plugin._engine = ImageHarnessEngine(client=_AllModeClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 蓝天海报", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 1)
                self.assertEqual(self._attempt_used(tp / "state.db"), 1)

                # 2. 参考图改图（1 次）
                with patch("astrbot_plugin_image_studio.main.extract_reference_images", return_value=[ref_png]):
                    ev = _FakeEvent("qq_official", "改图 更明亮", sender_id="u1")
                    self.assertTrue(flt.filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 2)
                self.assertEqual(self._attempt_used(tp / "state.db"), 2)

                # 3. 原生 GIF（1 次）
                plugin._engine = ImageHarnessEngine(client=_AllModeClient("openai_images_26"), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 小猫眨眼 gif", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 3)
                self.assertEqual(self._attempt_used(tp / "state.db"), 3)

                # 4. 兼容 Codex GIF 无参考图（底图 1 + 合成 1 = 2 次）
                plugin._engine = ImageHarnessEngine(client=_AllModeClient("codex_sandbox"), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 小猫眨眼 gif", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 5)
                self.assertEqual(self._attempt_used(tp / "state.db"), 5)

                # 5. 兼容 Codex GIF 有参考图（1 次）
                with patch("astrbot_plugin_image_studio.main.extract_reference_images", return_value=[ref_png]):
                    ev = _FakeEvent("qq_official", "改图 眨眼 gif", sender_id="u1")
                    self.assertTrue(flt.filter(ev, {}))
                    await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 6)
                self.assertEqual(self._attempt_used(tp / "state.db"), 6)

                # 6. 可编辑海报（1 次）
                plugin._engine = ImageHarnessEngine(client=_AllModeClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "生图 设计展海报 可编辑", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 7)
                self.assertEqual(self._attempt_used(tp / "state.db"), 7)

                # 7. 改字与换色（0 次）
                ev = _FakeEvent("qq_official", "改字 标题=新标题", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                ev = _FakeEvent("qq_official", "换色 暖金", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 7)
                self.assertEqual(self._attempt_used(tp / "state.db"), 7)

                # 8. 再来一张（1 次）
                ev = _FakeEvent("qq_official", "再来一张", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 8)
                self.assertEqual(self._attempt_used(tp / "state.db"), 8)

                # 9. 可编辑 PPT（封面 1 + 有效内页配图 1 = 2 次）
                ev = _FakeEvent("qq_official", "@bot 生成PPT 季度总结 3页", sender_id="u1")
                self.assertTrue(flt.filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(_total(), 10)
                self.assertEqual(self._attempt_used(tp / "state.db"), 10)
                self.assertEqual(counts["before_submit"], _total())

        asyncio.run(_run())

    def test_08_precheck_failure_zero_accounting_and_db_failure_zero_network(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=10)
                flt = ImageHarnessFilter()
                calls = 0

                class _CountingClient:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={"safety_blocked": False, "image_prompt": "海边日落"},
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, **kw):
                        nonlocal calls
                        calls += 1
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_CountingClient(), jobs_root=tp / "jobs")

                # 前置校验失败（缺参考图改图）-> 0 记账 0 调用
                with patch("astrbot_plugin_image_studio.main.extract_reference_images", return_value=[]):
                    ev_miss = _FakeEvent("qq_official", "改图 调亮一点", sender_id="u1")
                    self.assertTrue(flt.filter(ev_miss, {}))
                    await plugin.handle_image_harness(ev_miss)
                self.assertEqual(calls, 0)
                self.assertEqual(self._attempt_used(tp / "state.db"), 0)

                # 提交前记账 DB 故障 -> 0 次生图调用
                with patch.object(plugin.policy_store, "consume_image_attempt", side_effect=sqlite3.OperationalError("disk full")):
                    ev_db = _FakeEvent("qq_official", "生图 海边日落", sender_id="u1")
                    self.assertTrue(flt.filter(ev_db, {}))
                    await plugin.handle_image_harness(ev_db)
                self.assertEqual(calls, 0)
                self.assertEqual(self._attempt_used(tp / "state.db"), 0)

        asyncio.run(_run())

    def test_09_midnight_commit_release_and_preserve_draft_reservation_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            t_d1 = time.mktime((2026, 12, 20, 23, 59, 0, 0, 0, -1))
            t_d2 = time.mktime((2026, 12, 21, 0, 1, 0, 0, 0, -1))
            cfg = PolicyConfig(owner_only=False, allowed_users=("*",), global_daily_limit=3, user_cooldown_sec=0, max_concurrency=4)

            # 场景 A：昨天预留 3 份，跨午夜后新一天已用 1 仅剩 2 份 -> 拒单且旧预留必须真落盘清 0
            db_a = Path(tmp) / "mid_a.db"
            sa = SharedPolicyStore(db_a)
            lid_old = sa.reserve(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=True, now=t_d1)
            sa.reserve_image_attempts(lease_id=lid_old, count=3, limit=3, now=t_d1, expires_at=t_d1 + 600)
            lid_other = sa.reserve(cfg, platform="qq_official", user_id="u2", group_id="", is_admin=True, now=t_d2)
            sa.consume_image_attempt(lease_id=lid_other, op_id="d2_1", limit=3, use_reserved=False, now=t_d2)
            with self.assertRaises(PolicyDenied):
                sa.consume_image_attempt(lease_id=lid_old, op_id="old_op1", limit=3, use_reserved=True, now=t_d2)
            with closing(sqlite3.connect(db_a)) as conn:
                rem = conn.execute("SELECT reserved_remaining FROM image_budget_reservations WHERE lease_id = ?", (lid_old,)).fetchone()[0]
            self.assertEqual(int(rem), 0, "跨午夜拒单后旧预留必须真正 COMMIT 清零")
            # 新租约仍可完整预留剩余 2 份
            sa.reserve_image_attempts(lease_id=lid_other, count=2, limit=3, now=t_d2, expires_at=t_d2 + 600)

            # 场景 B：昨天预留 2 份并消费 1 份（剩 1 份），跨午夜今天恰好仅剩 1 份时请求重画 -> 重画被拒且初稿预留 1 份完好保留
            db_b = Path(tmp) / "mid_b.db"
            sb = SharedPolicyStore(db_b)
            cfg_b = PolicyConfig(owner_only=False, allowed_users=("*",), global_daily_limit=1, user_cooldown_sec=0, max_concurrency=4)
            lid_b = sb.reserve(cfg_b, platform="qq_official", user_id="u1", group_id="", is_admin=True, now=t_d1)
            sb.reserve_image_attempts(lease_id=lid_b, count=2, limit=2, now=t_d1, expires_at=t_d1 + 600)
            sb.consume_image_attempt(lease_id=lid_b, op_id="b_d1_1", limit=2, use_reserved=True, now=t_d1)
            with self.assertRaises(PolicyDenied):
                sb.consume_image_attempt(lease_id=lid_b, op_id="b_retry", limit=1, use_reserved=False, now=t_d2)
            with closing(sqlite3.connect(db_b)) as conn:
                row_b = conn.execute("SELECT day, reserved_remaining FROM image_budget_reservations WHERE lease_id = ?", (lid_b,)).fetchone()
            self.assertEqual((row_b[0], int(row_b[1])), ("2026-12-21", 1))
            sb.consume_image_attempt(lease_id=lid_b, op_id="b_d2_draft", limit=1, use_reserved=True, now=t_d2)
            self.assertEqual(sb.get_image_attempt_usage(day="2026-12-21", now=t_d2)["used"], 1)

    def test_10_main_failure_message_distinguishes_submitted_attempts(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=10)
                flt = ImageHarnessFilter()

                class _TimeoutAfter2Client:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "超时",
                                "slides": [{"title": f"P{i}", "image_prompt": f"画面{i}"} for i in range(1, 4)],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    def __init__(self):
                        self.cnt = 0

                    async def generate_image(self, **kw):
                        self.cnt += 1
                        if self.cnt == 1:
                            return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                        # 模拟第 1 张完成后、第 2 张提交后阻塞超时；若并发有第 3 张也先等事件
                        await asyncio.sleep(5)
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_TimeoutAfter2Client(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 测试 2页 整图版", sender_id="u1", is_admin=False)
                self.assertTrue(flt.filter(ev, {}))

                real_wait_for = asyncio.wait_for
                async def _short_wait(coro, timeout=None):
                    return await real_wait_for(coro, timeout=0.4)

                with patch("astrbot_plugin_image_studio.main.asyncio.wait_for", side_effect=_short_wait):
                    await plugin.handle_image_harness(ev)

                self.assertEqual(self._attempt_used(tp / "state.db"), 2)
                joined = "\n".join(_sent_texts(ev))
                self.assertIn("已退回", joined)
                self.assertIn("2 次", joined)
                self.assertIn("可能产生服务商费用", joined)
                self.assertIn("保留", joined)

        asyncio.run(_run())

    def test_11_asset_id_collision_parallel_accounting_and_duplicate_op_blocked(self):
        """R1 二轮专项：清洗重名(img.1/img1)并行独立记账与互不覆盖、原始重名去重、duplicate=True 严禁提交。"""
        import hashlib
        from pptx import Presentation

        def _slide_pic_shas(pptx_path: Path, slide_idx: int) -> set[str]:
            prs = Presentation(str(pptx_path))
            out: set[str] = set()
            for sh in prs.slides[slide_idx].shapes:
                if sh.shape_type == 13:  # PICTURE
                    out.add(hashlib.sha256(sh.image.blob).hexdigest())
            return out

        async def _run():
            # 1. 清洗后重名 img.1 与 img1 并行生成：3 次提交 = 3 次记账，文件与 PPTX 嵌入图均互不覆盖
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=10)
                started_two = asyncio.Event()
                in_flight = 0
                raw_calls: list[str] = []
                img_bytes_by_tag = {
                    "COVER": _png_bytes((20, 40, 80)),
                    "IMG_DOT": _png_bytes((220, 60, 60)),
                    "IMG_PLAIN": _png_bytes((60, 200, 90)),
                }

                class _CollidingAssetClient:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "碰撞去重",
                                "cover_bg_prompt": "COVER_SCENE",
                                "content_images": [
                                    {"id": "img.1", "caption": "点号图", "prompt": "IMG_DOT_SCENE"},
                                    {"id": "img1", "caption": "纯字图", "prompt": "IMG_PLAIN_SCENE"},
                                ],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "左图A", "image_id": "img.1", "items": []},
                                    {"layout": "bento_grid", "title": "中间页", "items": []},
                                    {"layout": "split_image_text", "title": "左图B", "image_id": "img1", "items": []},
                                    {"layout": "timeline_or_closing", "title": "总结", "items": []},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, *args, before_submit=None, **kw):
                        nonlocal in_flight
                        p = str(kw.get("prompt") or "")
                        if before_submit is not None:
                            await before_submit()
                        raw_calls.append(p)
                        if "IMG_DOT_SCENE" in p or "IMG_PLAIN_SCENE" in p:
                            in_flight += 1
                            if in_flight >= 2:
                                started_two.set()
                            try:
                                await asyncio.wait_for(started_two.wait(), timeout=2.0)
                            except asyncio.TimeoutError:
                                pass
                            key = "IMG_DOT" if "IMG_DOT_SCENE" in p else "IMG_PLAIN"
                            return ImageGenResult(image_bytes=img_bytes_by_tag[key], mime_type="image/png", elapsed_sec=0.01, model="img", usage={})
                        return ImageGenResult(image_bytes=img_bytes_by_tag["COVER"], mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_CollidingAssetClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 碰撞去重 5页", sender_id="u1")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)

                self.assertEqual(len(raw_calls), 3)
                self.assertEqual(self._attempt_used(tp / "state.db"), 3)
                with closing(sqlite3.connect(tp / "state.db")) as conn:
                    op_ids = [r[0] for r in conn.execute("SELECT op_id FROM image_attempt_ops").fetchall()]
                self.assertEqual(len(set(op_ids)), 3)
                pptx_files = list((tp / "jobs").rglob("*.pptx"))
                self.assertEqual(len(pptx_files), 1)
                job_dir = pptx_files[0].parent
                self.assertTrue((job_dir / "visual_asset_1_v0.png").is_file())
                self.assertTrue((job_dir / "visual_asset_2_v0.png").is_file())
                self.assertNotEqual(
                    (job_dir / "visual_asset_1_v0.png").read_bytes(),
                    (job_dir / "visual_asset_2_v0.png").read_bytes(),
                )
                p2_shas = _slide_pic_shas(pptx_files[0], 1)
                p4_shas = _slide_pic_shas(pptx_files[0], 3)
                self.assertEqual(len(p2_shas), 1)
                self.assertEqual(len(p4_shas), 1)
                self.assertNotEqual(p2_shas, p4_shas, "两张独立配图在导出的 PPTX 中不能互相覆盖")

            # 2. 原始编号重复（两条 id="img_1"）：提前去重只发起 1 次内页生图（总计 2 次）
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                plugin = self._make_plugin(tp, global_limit=10)
                dup_calls: list[str] = []

                class _DupIdClient:
                    def min_image_timeout_sec(self) -> float:
                        return 1.0

                    async def generate_json(self, **kw):
                        if "视觉成品回检门禁" in str(kw.get("system_prompt") or ""):
                            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
                        return JsonGenResult(
                            data={
                                "safety_blocked": False,
                                "deck_title": "重复编号",
                                "cover_bg_prompt": "COVER_DUP",
                                "content_images": [
                                    {"id": "img_1", "caption": "空项", "prompt": ""},
                                    {"id": "img_1", "caption": "有效项", "prompt": "VALID_DUP_PROMPT"},
                                    {"id": "img_1", "caption": "重复丢弃", "prompt": "SHOULD_SKIP_DUP"},
                                ],
                                "slides": [
                                    {"layout": "title_cover", "title": "封面"},
                                    {"layout": "split_image_text", "title": "配图页", "image_id": "img_1", "items": []},
                                    {"layout": "timeline_or_closing", "title": "总结", "items": []},
                                ],
                            },
                            elapsed_sec=0.01, model="m", usage={},
                        )

                    async def generate_image(self, *args, before_submit=None, **kw):
                        if before_submit is not None:
                            await before_submit()
                        dup_calls.append(str(kw.get("prompt") or ""))
                        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="img", usage={})

                plugin._engine = ImageHarnessEngine(client=_DupIdClient(), jobs_root=tp / "jobs")
                ev = _FakeEvent("qq_official", "@bot 生成PPT 重复编号 3页", sender_id="u1")
                self.assertTrue(ImageHarnessFilter().filter(ev, {}))
                await plugin.handle_image_harness(ev)
                self.assertEqual(len(dup_calls), 2)
                self.assertEqual(self._attempt_used(tp / "state.db"), 2)
                self.assertTrue(any("VALID_DUP_PROMPT" in c for c in dup_calls))
                self.assertFalse(any("SHOULD_SKIP_DUP" in c for c in dup_calls))

            # 3. 记账返回 duplicate=True 时严禁再次发起付费请求
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                store = SharedPolicyStore(tp / "state.db")
                cfg = PolicyConfig(owner_only=False, allowed_users=("*",), global_daily_limit=10, user_cooldown_sec=0)
                lid = store.reserve(cfg, platform="qq_official", user_id="u1", group_id="", is_admin=True)
                from astrbot_plugin_image_studio.policy import ImageBudgetContext

                bctx = ImageBudgetContext(store=store, lease_id=lid, global_daily_limit=10, expires_at=time.time() + 600)
                eng = ImageHarnessEngine(client=SimpleNamespace(), jobs_root=tp / "jobs")
                paid_calls = 0

                async def _paid_fn(*args, before_submit=None, **kw):
                    nonlocal paid_calls
                    if before_submit is not None:
                        await before_submit()
                    paid_calls += 1
                    return "ok"

                # 3a. 同一显式 op_id 第二次必须抛 PolicyDenied，出口调用仍为 1
                await eng._invoke_billable_generation(fn=_paid_fn, kwargs={}, budget_ctx=bctx, op_id="same_op_1", use_reserved=False)
                with self.assertRaises(PolicyDenied):
                    await eng._invoke_billable_generation(fn=_paid_fn, kwargs={}, budget_ctx=bctx, op_id="same_op_1", use_reserved=False)
                self.assertEqual(paid_calls, 1)

                # 3b. 自定义 consume_attempt 直接返回 {"duplicate": True} 时必须抛 PolicyDenied 且出口调用为 0
                paid_calls_b = 0

                async def _paid_fn_b(*args, before_submit=None, **kw):
                    nonlocal paid_calls_b
                    if before_submit is not None:
                        await before_submit()
                    paid_calls_b += 1
                    return "ok"

                class _DupCtx:
                    def consume_attempt(self, op_id: str, *, use_reserved: bool = True):
                        return {"duplicate": True}

                with self.assertRaises(PolicyDenied):
                    await eng._invoke_billable_generation(fn=_paid_fn_b, kwargs={}, budget_ctx=_DupCtx(), op_id="dup_mock", use_reserved=False)
                self.assertEqual(paid_calls_b, 0)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
