"""共享 SQLite 并发锁、日预算、熔断与自定义随机话术防线。

统一管理：
1. 跨进程全局并发租约（含崩溃/超时自动过期回收）；
2. 单用户冷却 + 任务层日预算（每人每日、每群每日）与实际生成请求层全局日预算（QQ/微信共享，管理员同样受限）；
3. 连续上游故障自动熔断（保护 API 余额与账号安全）；
4. 权限准入检查（默认 owner_only=True，可按群/私聊白名单放开）；
5. 可配置多句随机话术池（繁忙拒单 / 冷却提示 / 超限拒单，方便贴合机器人自身人格）。
"""

from __future__ import annotations

from contextlib import closing
import random
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_BUSY_LINES: tuple[str, ...] = (
    "上一张图还在绘制中，本次暂不排队，稍等片刻再发一次吧。",
    "当前画板正忙着处理上一张任务，等画完后再来呼叫我。",
    "正在专注完成上一张成图，这次先不接单，过一会儿再试吧。",
    "当前并发绘制任务已满，请稍后再重新发送你的需求。",
)

DEFAULT_COOLDOWN_LINES: tuple[str, ...] = (
    "刚画完一张，请稍等 {seconds} 秒后再继续。",
    "操作稍微有点频繁，还有 {seconds} 秒冷却结束。",
    "让我稍作休息，{seconds} 秒后再把下一张需求发我吧。",
    "冷却中，请等待 {seconds} 秒后再试。",
)

DEFAULT_QUOTA_LINES: tuple[str, ...] = (
    "今天的生图额度已经用完啦，明天再来继续吧。",
    "今日配额已达上限，这次先不画了，明天再试吧。",
    "今天的绘制名额已经用满，请明天再来。",
)

IMAGE_ATTEMPT_SCOPE_TYPE = "image_attempt"
IMAGE_ATTEMPT_SCOPE_ID = "all"


def _pick_reply(custom: tuple[str, ...], defaults: tuple[str, ...]) -> str:
    choices = [s.strip() for s in custom if isinstance(s, str) and s.strip()]
    return random.choice(choices or defaults)


def _format_cooldown_reply(custom: tuple[str, ...], left: int) -> str:
    tpl = _pick_reply(custom, DEFAULT_COOLDOWN_LINES)
    if "{seconds}" in tpl:
        return tpl.replace("{seconds}", str(left))
    return f"{tpl}（还需等待 {left} 秒）"


class PolicyDenied(RuntimeError):
    pass


@dataclass(slots=True)
class PolicyConfig:
    owner_only: bool = True
    admin_user_ids: tuple[str, ...] = ()
    allowed_groups: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()
    max_concurrency: int = 1
    user_cooldown_sec: int = 45
    per_user_daily_limit: int = 5
    per_group_daily_limit: int = 20
    global_daily_limit: int = 50
    lease_ttl_sec: int = 600
    circuit_fail_threshold: int = 3
    circuit_cooldown_sec: int = 300
    busy_lines: tuple[str, ...] = ()
    cooldown_lines: tuple[str, ...] = ()
    quota_lines: tuple[str, ...] = ()


@dataclass(slots=True)
class ImageBudgetContext:
    """绑定单次任务与租约的全局生图请求预算上下文（禁止挂载到共享引擎或客户端）。"""

    store: SharedPolicyStore
    lease_id: str
    global_daily_limit: int
    expires_at: float
    _op_seq: int = field(default=0, init=False, repr=False)
    _op_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def next_op_id(self, job_id: str, stage: str) -> str:
        with self._op_lock:
            self._op_seq += 1
            seq = self._op_seq
        safe_stage = re.sub(r"[^A-Za-z0-9_:-]", "", str(stage or "gen"))[:32] or "gen"
        return f"{self.lease_id}:{job_id}:op{seq:04d}:{safe_stage}"

    def reserve_initial(self, count: int) -> dict[str, Any]:
        return self.store.reserve_image_attempts(
            lease_id=self.lease_id,
            count=count,
            limit=self.global_daily_limit,
            expires_at=self.expires_at,
        )

    def consume_attempt(
        self,
        op_id: str,
        *,
        use_reserved: bool = True,
        reject_duplicate: bool = True,
    ) -> dict[str, Any]:
        return self.store.consume_image_attempt(
            lease_id=self.lease_id,
            op_id=op_id,
            limit=self.global_daily_limit,
            use_reserved=use_reserved,
            reject_duplicate=reject_duplicate,
        )

    def release_unused(self) -> int:
        return self.store.release_image_reservations(self.lease_id)

    def consumed_count(self) -> int:
        return self.store.get_lease_image_attempts(self.lease_id)


class SharedPolicyStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lease_days: dict[str, str] = {}
        self._followup_locks: dict[str, tuple[str, float]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _run_write_tx(self, fn):
        """对跨进程共享 SQLite 写事务提供短退避重试，避免偶发锁竞争打断请求。"""
        delays = (0.05, 0.15, 0.30)
        for attempt in range(len(delays) + 1):
            with closing(self._connect()) as conn:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < len(delays):
                        time.sleep(delays[attempt])
                        continue
                    raise
                try:
                    result = fn(conn)
                    conn.execute("COMMIT")
                    return result
                except sqlite3.OperationalError as exc:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < len(delays):
                        time.sleep(delays[attempt])
                        continue
                    raise
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS active_leases (
                    lease_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily_usage (
                    day TEXT NOT NULL,
                    scope_type TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (day, scope_type, scope_id)
                );
                CREATE TABLE IF NOT EXISTS image_budget_reservations (
                    lease_id TEXT PRIMARY KEY,
                    day TEXT NOT NULL,
                    reserved_remaining INTEGER NOT NULL DEFAULT 0,
                    consumed_count INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS image_attempt_ops (
                    op_id TEXT PRIMARY KEY,
                    lease_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_cooldowns (
                    user_key TEXT PRIMARY KEY,
                    until_ts REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS circuit_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    open_until REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS user_last_jobs (
                    scope_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    job_dir_name TEXT NOT NULL,
                    render_track TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                INSERT OR IGNORE INTO circuit_state (id, consecutive_failures, open_until)
                VALUES (1, 0, 0);
                """
            )

    @staticmethod
    def _today_str(now: float | None = None) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(now or time.time()))

    @staticmethod
    def _get_daily_used(conn: sqlite3.Connection, day: str, stype: str, sid: str) -> int:
        r = conn.execute(
            "SELECT used_count FROM daily_usage WHERE day = ? AND scope_type = ? AND scope_id = ?",
            (day, stype, sid),
        ).fetchone()
        return int(r[0]) if r else 0

    @staticmethod
    def _get_reserved_total(
        conn: sqlite3.Connection,
        day: str,
        ts: float,
        *,
        exclude_lease_id: str | None = None,
    ) -> int:
        if exclude_lease_id:
            r = conn.execute(
                "SELECT COALESCE(SUM(reserved_remaining), 0) FROM image_budget_reservations "
                "WHERE day = ? AND expires_at > ? AND lease_id != ?",
                (day, ts, exclude_lease_id),
            ).fetchone()
        else:
            r = conn.execute(
                "SELECT COALESCE(SUM(reserved_remaining), 0) FROM image_budget_reservations "
                "WHERE day = ? AND expires_at > ?",
                (day, ts),
            ).fetchone()
        return int(r[0] or 0) if r else 0

    def check_permission(
        self,
        cfg: PolicyConfig,
        *,
        is_admin: bool,
        user_id: str,
        group_id: str,
    ) -> None:
        effective_admin = is_admin or (user_id and user_id in cfg.admin_user_ids)
        if effective_admin:
            return
        if cfg.owner_only:
            raise PolicyDenied("当前插件已开启仅管理员模式，暂不对普通成员开放。")
        if group_id:
            if "*" in cfg.allowed_groups or group_id in cfg.allowed_groups:
                return
            if cfg.allowed_groups:
                raise PolicyDenied("当前群聊尚未加入生图白名单，请联系管理员配置。")
            raise PolicyDenied("当前尚未配置允许使用的群白名单。")
        if "*" in cfg.allowed_users or (user_id and user_id in cfg.allowed_users):
            return
        if cfg.allowed_users:
            raise PolicyDenied("你的账号暂未加入私聊生图白名单，请联系管理员配置。")
        raise PolicyDenied("当前未开放普通用户私聊生图，请由管理员配置私聊白名单。")

    def _evaluate_admission(
        self,
        conn: sqlite3.Connection,
        cfg: PolicyConfig,
        *,
        ts: float,
        day: str,
        user_key: str,
        group_key: str,
        effective_admin: bool,
        cleanup_expired: bool,
    ) -> None:
        # 1. 熔断检查
        row = conn.execute(
            "SELECT consecutive_failures, open_until FROM circuit_state WHERE id = 1"
        ).fetchone()
        if row and row[1] > ts:
            wait_sec = max(int(row[1] - ts), 1)
            raise PolicyDenied(f"上游生图服务刚刚连续报错，正在自动保护冷却（约 {wait_sec} 秒后恢复）。")

        # 2. 并发上限检查
        if cleanup_expired:
            conn.execute("DELETE FROM active_leases WHERE expires_at <= ?", (ts,))
            conn.execute("DELETE FROM image_budget_reservations WHERE expires_at <= ?", (ts,))
            active_cnt = conn.execute("SELECT COUNT(*) FROM active_leases").fetchone()[0]
        else:
            active_cnt = conn.execute(
                "SELECT COUNT(*) FROM active_leases WHERE expires_at > ?", (ts,)
            ).fetchone()[0]
        if active_cnt >= max(cfg.max_concurrency, 1):
            raise PolicyDenied(_pick_reply(cfg.busy_lines, DEFAULT_BUSY_LINES))

        # 3. 冷却检查（管理员豁免）
        if not effective_admin and cfg.user_cooldown_sec > 0:
            cd = conn.execute(
                "SELECT until_ts FROM user_cooldowns WHERE user_key = ?", (user_key,)
            ).fetchone()
            if cd and cd[0] > ts:
                left = max(int(cd[0] - ts), 1)
                raise PolicyDenied(_format_cooldown_reply(cfg.cooldown_lines, left))

        # 4. 全局生图请求日预算检查（仅检查新账本 image_attempt 与有效未用预留；管理员同样受限）
        img_used = self._get_daily_used(conn, day, IMAGE_ATTEMPT_SCOPE_TYPE, IMAGE_ATTEMPT_SCOPE_ID)
        img_reserved = self._get_reserved_total(conn, day, ts)
        if img_used + img_reserved >= max(cfg.global_daily_limit, 1):
            raise PolicyDenied(_pick_reply(cfg.quota_lines, DEFAULT_QUOTA_LINES))

        # 5. 个人与群任务日限额（延续原规则，管理员豁免）
        if not effective_admin:
            if self._get_daily_used(conn, day, "user", user_key) >= max(cfg.per_user_daily_limit, 1):
                raise PolicyDenied(_pick_reply(cfg.quota_lines, DEFAULT_QUOTA_LINES))
            if group_key and self._get_daily_used(conn, day, "group", group_key) >= max(cfg.per_group_daily_limit, 1):
                raise PolicyDenied(_pick_reply(cfg.quota_lines, DEFAULT_QUOTA_LINES))

    def preflight_check(
        self,
        cfg: PolicyConfig,
        *,
        platform: str,
        user_id: str,
        group_id: str,
        is_admin: bool,
        now: float | None = None,
    ) -> None:
        """只读准入预检（不落账、不写冷却、不占并发槽），用于在下载参考图前提前拦截。"""
        ts = now if now is not None else time.time()
        day = self._today_str(ts)
        effective_admin = is_admin or (user_id and user_id in cfg.admin_user_ids)
        self.check_permission(cfg, is_admin=effective_admin, user_id=user_id, group_id=group_id)

        user_key = f"{platform}:{user_id}"
        group_key = f"{platform}:{group_id}" if group_id else ""
        with closing(self._connect()) as conn:
            self._evaluate_admission(
                conn,
                cfg,
                ts=ts,
                day=day,
                user_key=user_key,
                group_key=group_key,
                effective_admin=effective_admin,
                cleanup_expired=False,
            )

    def reserve(
        self,
        cfg: PolicyConfig,
        *,
        platform: str,
        user_id: str,
        group_id: str,
        is_admin: bool,
        now: float | None = None,
        lease_ttl_sec: int | None = None,
    ) -> str:
        ts = now if now is not None else time.time()
        day = self._today_str(ts)
        effective_admin = is_admin or (user_id and user_id in cfg.admin_user_ids)
        self.check_permission(cfg, is_admin=effective_admin, user_id=user_id, group_id=group_id)

        lease_id = uuid.uuid4().hex
        user_key = f"{platform}:{user_id}"
        group_key = f"{platform}:{group_id}" if group_id else ""

        def _tx(conn: sqlite3.Connection) -> None:
            self._evaluate_admission(
                conn,
                cfg,
                ts=ts,
                day=day,
                user_key=user_key,
                group_key=group_key,
                effective_admin=effective_admin,
                cleanup_expired=True,
            )

            # 原子记账与加锁（保留原任务层 global/user/group 账与退款语义）
            effective_ttl = max(int(lease_ttl_sec if lease_ttl_sec is not None else cfg.lease_ttl_sec), 60)
            conn.execute(
                "INSERT INTO active_leases (lease_id, platform, user_id, expires_at) VALUES (?, ?, ?, ?)",
                (lease_id, platform, user_id, ts + effective_ttl),
            )
            if not effective_admin and cfg.user_cooldown_sec > 0:
                conn.execute(
                    "INSERT INTO user_cooldowns (user_key, until_ts) VALUES (?, ?) "
                    "ON CONFLICT(user_key) DO UPDATE SET until_ts = excluded.until_ts",
                    (user_key, ts + cfg.user_cooldown_sec),
                )
            for stype, sid in [("global", "all"), ("user", user_key)] + ([("group", group_key)] if group_key else []):
                conn.execute(
                    "INSERT INTO daily_usage (day, scope_type, scope_id, used_count) VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(day, scope_type, scope_id) DO UPDATE SET used_count = used_count + 1",
                    (day, stype, sid),
                )

        self._run_write_tx(_tx)
        self._lease_days[lease_id] = day
        return lease_id

    def reserve_image_attempts(
        self,
        *,
        lease_id: str,
        count: int,
        limit: int,
        expires_at: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """规划完成后、开始并发生图前，一次性原子预留本次初稿所需的生成请求份数。"""
        ts = now if now is not None else time.time()
        day = self._today_str(ts)
        need = max(0, int(count))
        cap = max(int(limit), 1)
        exp_ts = float(expires_at) if expires_at is not None else (ts + 900.0)

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute("DELETE FROM image_budget_reservations WHERE expires_at <= ?", (ts,))
            used = self._get_daily_used(conn, day, IMAGE_ATTEMPT_SCOPE_TYPE, IMAGE_ATTEMPT_SCOPE_ID)
            reserved_other = self._get_reserved_total(conn, day, ts, exclude_lease_id=lease_id)
            remaining = max(cap - used - reserved_other, 0)
            if need > remaining:
                raise PolicyDenied(
                    f"全局今日生图请求预算不足：本次任务需要 {need} 次生成请求，当前仅剩 {remaining} 次可用（每日上限 {cap} 次）。本次未发起生图，个人任务次数已退回。"
                )
            row = conn.execute(
                "SELECT day, consumed_count, expires_at FROM image_budget_reservations WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            prev_consumed = int(row[1]) if row else 0
            eff_exp = max(exp_ts, float(row[2])) if row else exp_ts
            conn.execute(
                "INSERT INTO image_budget_reservations (lease_id, day, reserved_remaining, consumed_count, expires_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(lease_id) DO UPDATE SET day=excluded.day, reserved_remaining=excluded.reserved_remaining, expires_at=excluded.expires_at",
                (lease_id, day, need, prev_consumed, eff_exp),
            )
            return {"day": day, "reserved": need, "remaining_after": remaining - need, "limit": cap}

        return self._run_write_tx(_tx)

    def consume_image_attempt(
        self,
        *,
        lease_id: str,
        op_id: str,
        limit: int,
        use_reserved: bool = True,
        reject_duplicate: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """每次实际提交前，在短写事务内把 1 份预留转为已用，或为重画直接从额外余量申请 1 份（幂等）。"""
        ts = now if now is not None else time.time()
        day = self._today_str(ts)
        cap = max(int(limit), 1)
        clean_op = str(op_id or "").strip() or uuid.uuid4().hex

        def _tx(conn: sqlite3.Connection) -> dict[str, Any]:
            dup = conn.execute("SELECT day FROM image_attempt_ops WHERE op_id = ?", (clean_op,)).fetchone()
            if dup is not None:
                return {"duplicate": True, "day": str(dup[0])}

            conn.execute("DELETE FROM image_budget_reservations WHERE expires_at <= ?", (ts,))
            row = conn.execute(
                "SELECT day, reserved_remaining, consumed_count, expires_at "
                "FROM image_budget_reservations WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()

            used_today = self._get_daily_used(conn, day, IMAGE_ATTEMPT_SCOPE_TYPE, IMAGE_ATTEMPT_SCOPE_ID)
            reserved_other = self._get_reserved_total(conn, day, ts, exclude_lease_id=lease_id)

            res_day = str(row[0]) if row else day
            res_rem = int(row[1]) if row else 0
            consumed = int(row[2]) if row else 0
            exp_ts = float(row[3]) if row else (ts + 900.0)

            # 跨午夜处理：自动释放前一天未用预留，并按新一天实际剩余重新校验申请
            if row and res_day != day:
                avail_today = max(cap - used_today - reserved_other, 0)
                if use_reserved and res_rem > 0:
                    need_today = res_rem
                    if need_today > avail_today:
                        conn.execute(
                            "UPDATE image_budget_reservations SET day = ?, reserved_remaining = 0 WHERE lease_id = ?",
                            (day, lease_id),
                        )
                        return {
                            "denied_msg": (
                                f"已跨午夜进入新预算日（{day}），新一天全局剩余生图请求预算不足"
                                f"（需要 {need_today} 次，剩余 {avail_today} 次），已停止继续提交。"
                            )
                        }
                    new_res_rem = res_rem - 1
                else:
                    if avail_today >= res_rem + 1:
                        new_res_rem = res_rem
                    elif res_rem > 0 and avail_today >= res_rem:
                        conn.execute(
                            "UPDATE image_budget_reservations SET day = ?, reserved_remaining = ?, expires_at = ? "
                            "WHERE lease_id = ?",
                            (day, res_rem, exp_ts, lease_id),
                        )
                        return {
                            "denied_msg": (
                                f"已跨午夜进入新预算日（{day}），新一天额外余量不足以执行重画"
                                f"（上限 {cap} 次），已保留其余初稿预留。"
                            )
                        }
                    else:
                        conn.execute(
                            "UPDATE image_budget_reservations SET day = ?, reserved_remaining = 0 WHERE lease_id = ?",
                            (day, lease_id),
                        )
                        return {"denied_msg": f"今日（{day}）全局生图请求预算已用尽（上限 {cap} 次）。"}
                conn.execute(
                    "UPDATE image_budget_reservations SET day = ?, reserved_remaining = ?, consumed_count = ?, expires_at = ? "
                    "WHERE lease_id = ?",
                    (day, new_res_rem, consumed + 1, exp_ts, lease_id),
                )
            elif use_reserved and row and res_rem > 0:
                if used_today + 1 > cap:
                    raise PolicyDenied(f"今日全局生图请求预算已达上限（{cap} 次）。")
                conn.execute(
                    "UPDATE image_budget_reservations SET reserved_remaining = ?, consumed_count = ? WHERE lease_id = ?",
                    (res_rem - 1, consumed + 1, lease_id),
                )
            else:
                # 额外重画或未预留场景：严禁动用本租约或其他租约的初稿预留
                my_rem_for_guard = res_rem if row and res_day == day else 0
                avail_extra = max(cap - used_today - reserved_other - my_rem_for_guard, 0)
                if avail_extra < 1:
                    raise PolicyDenied(f"今日全局生图请求额外余量不足（上限 {cap} 次）。")
                if row:
                    conn.execute(
                        "UPDATE image_budget_reservations SET consumed_count = ? WHERE lease_id = ?",
                        (consumed + 1, lease_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO image_budget_reservations (lease_id, day, reserved_remaining, consumed_count, expires_at) "
                        "VALUES (?, ?, 0, 1, ?)",
                        (lease_id, day, exp_ts),
                    )

            conn.execute(
                "INSERT INTO image_attempt_ops (op_id, lease_id, day, created_at) VALUES (?, ?, ?, ?)",
                (clean_op, lease_id, day, ts),
            )
            conn.execute(
                "INSERT INTO daily_usage (day, scope_type, scope_id, used_count) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(day, scope_type, scope_id) DO UPDATE SET used_count = used_count + 1",
                (day, IMAGE_ATTEMPT_SCOPE_TYPE, IMAGE_ATTEMPT_SCOPE_ID),
            )
            return {"duplicate": False, "day": day, "consumed_count": consumed + 1}

        res = self._run_write_tx(_tx)
        if res.get("denied_msg"):
            raise PolicyDenied(str(res["denied_msg"]))
        if res.get("duplicate") and reject_duplicate:
            raise PolicyDenied(f"检测到重复生图操作编号（{clean_op}），已阻止重复提交付费请求。")
        return res

    def release_image_reservations(self, lease_id: str, *, now: float | None = None) -> int:
        """幂等释放该租约尚未提交的预留份数，绝不扣减已提交的 image_attempt 计数。"""
        ts = now if now is not None else time.time()

        def _tx(conn: sqlite3.Connection) -> int:
            conn.execute("DELETE FROM image_budget_reservations WHERE expires_at <= ?", (ts,))
            row = conn.execute(
                "SELECT reserved_remaining FROM image_budget_reservations WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            released = int(row[0]) if row else 0
            if row and released > 0:
                conn.execute(
                    "UPDATE image_budget_reservations SET reserved_remaining = 0 WHERE lease_id = ?",
                    (lease_id,),
                )
            return released

        return self._run_write_tx(_tx)

    def get_image_attempt_usage(self, *, day: str | None = None, now: float | None = None) -> dict[str, int]:
        ts = now if now is not None else time.time()
        target_day = day or self._today_str(ts)
        with closing(self._connect()) as conn:
            used = self._get_daily_used(conn, target_day, IMAGE_ATTEMPT_SCOPE_TYPE, IMAGE_ATTEMPT_SCOPE_ID)
            reserved = self._get_reserved_total(conn, target_day, ts)
        return {"used": used, "reserved": reserved, "total_committed": used + reserved}

    def get_lease_image_attempts(self, lease_id: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM image_attempt_ops WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            return int(row[0] or 0) if row else 0

    def record_last_job(
        self,
        *,
        scope_key: str,
        job_id: str,
        job_dir_name: str,
        render_track: str,
        ttl_sec: int = 1800,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        eff_ttl = max(60, min(86400, int(ttl_sec or 1800)))

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO user_last_jobs (scope_key, job_id, job_dir_name, render_track, updated_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(scope_key) DO UPDATE SET "
                "job_id=excluded.job_id, job_dir_name=excluded.job_dir_name, "
                "render_track=excluded.render_track, updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                (scope_key, job_id, job_dir_name, render_track, ts, ts + eff_ttl),
            )

        self._run_write_tx(_tx)

    def get_last_job(self, scope_key: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = now if now is not None else time.time()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT job_id, job_dir_name, render_track, updated_at, expires_at "
                "FROM user_last_jobs WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
        if not row or float(row[4]) <= ts:
            return None
        return {
            "job_id": str(row[0]),
            "job_dir_name": str(row[1]),
            "render_track": str(row[2]),
            "updated_at": float(row[3]),
            "expires_at": float(row[4]),
        }

    def check_and_touch_followup_cooldown(
        self,
        *,
        platform: str,
        user_id: str,
        is_admin: bool,
        cooldown_sec: int = 5,
        now: float | None = None,
    ) -> None:
        """独立 5 秒防刷冷却（key 带 followup: 前缀，绝不覆盖生图 user_cooldowns）。"""
        if is_admin or cooldown_sec <= 0:
            return
        ts = now if now is not None else time.time()
        fkey = f"followup:{platform}:{user_id}"

        def _tx(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT until_ts FROM user_cooldowns WHERE user_key = ?", (fkey,)).fetchone()
            if row and float(row[0]) > ts:
                left = max(int(float(row[0]) - ts), 1)
                raise PolicyDenied(f"续改操作太频繁啦，请 {left} 秒后再试。")
            conn.execute(
                "INSERT INTO user_cooldowns (user_key, until_ts) VALUES (?, ?) "
                "ON CONFLICT(user_key) DO UPDATE SET until_ts = MAX(user_cooldowns.until_ts, excluded.until_ts)",
                (fkey, ts + cooldown_sec),
            )

        self._run_write_tx(_tx)

    def acquire_followup_lock(self, scope_key: str, *, ttl_sec: int = 60, now: float | None = None) -> str:
        """独立 scope_key 级轻量并发锁（不占用 active_leases，绝不与生图互相报繁忙）。"""
        ts = now if now is not None else time.time()
        cur = self._followup_locks.get(scope_key)
        if cur and cur[1] > ts:
            raise PolicyDenied("你的上一条续改还在处理中，请稍候几秒再试。")
        tok = uuid.uuid4().hex
        self._followup_locks[scope_key] = (tok, ts + max(10, int(ttl_sec)))
        return tok

    def release_followup_lock(self, scope_key: str, token: str) -> None:
        cur = self._followup_locks.get(scope_key)
        if cur and cur[0] == token:
            self._followup_locks.pop(scope_key, None)

    def reserve_followup_text_quota(
        self,
        *,
        platform: str,
        user_id: str,
        is_admin: bool,
        daily_limit: int = 20,
        now: float | None = None,
    ) -> str:
        """原子校验并扣减自然语言改字 VLM 每日轻量上限（不扣生图日额）。"""
        ts = now if now is not None else time.time()
        day = self._today_str(ts)
        if is_admin:
            return day
        ukey = f"{platform}:{user_id}"

        def _tx(conn: sqlite3.Connection) -> None:
            r = conn.execute(
                "SELECT used_count FROM daily_usage WHERE day = ? AND scope_type = 'followup_text' AND scope_id = ?",
                (day, ukey),
            ).fetchone()
            used = int(r[0]) if r else 0
            if used >= max(daily_limit, 1):
                raise PolicyDenied("今天的智能改字次数已用完，明天再来或直接使用「改字 标题=xxx」快捷语法吧。")
            conn.execute(
                "INSERT INTO daily_usage (day, scope_type, scope_id, used_count) VALUES (?, 'followup_text', ?, 1) "
                "ON CONFLICT(day, scope_type, scope_id) DO UPDATE SET used_count = used_count + 1",
                (day, ukey),
            )

        self._run_write_tx(_tx)
        return day

    def refund_followup_text_quota(self, *, platform: str, user_id: str, day: str) -> None:
        ukey = f"{platform}:{user_id}"

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE daily_usage SET used_count = MAX(used_count - 1, 0) "
                "WHERE day = ? AND scope_type = 'followup_text' AND scope_id = ?",
                (day, ukey),
            )

        self._run_write_tx(_tx)

    def release(
        self,
        lease_id: str,
        *,
        refund: bool = False,
        platform: str = "",
        user_id: str = "",
        group_id: str = "",
        api_failed: bool = False,
        cfg: PolicyConfig | None = None,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        day = self._lease_days.pop(lease_id, None) or self._today_str(ts)
        user_key = f"{platform}:{user_id}" if platform and user_id else ""
        group_key = f"{platform}:{group_id}" if platform and group_id else ""

        def _tx(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM active_leases WHERE lease_id = ?", (lease_id,))
            conn.execute(
                "UPDATE image_budget_reservations SET reserved_remaining = 0 WHERE lease_id = ?",
                (lease_id,),
            )
            if refund:
                scopes = [("global", "all")]
                if user_key:
                    scopes.append(("user", user_key))
                if group_key:
                    scopes.append(("group", group_key))
                for stype, sid in scopes:
                    conn.execute(
                        "UPDATE daily_usage SET used_count = MAX(used_count - 1, 0) "
                        "WHERE day = ? AND scope_type = ? AND scope_id = ?",
                        (day, stype, sid),
                    )
            if api_failed:
                thresh = cfg.circuit_fail_threshold if cfg else 3
                cool = cfg.circuit_cooldown_sec if cfg else 300
                row = conn.execute("SELECT consecutive_failures FROM circuit_state WHERE id = 1").fetchone()
                fails = (int(row[0]) if row else 0) + 1
                open_until = ts + cool if fails >= thresh else 0.0
                conn.execute(
                    "UPDATE circuit_state SET consecutive_failures = ?, open_until = ? WHERE id = 1",
                    (fails, open_until),
                )
            else:
                conn.execute(
                    "UPDATE circuit_state SET consecutive_failures = 0, open_until = 0 WHERE id = 1"
                )

        self._run_write_tx(_tx)
