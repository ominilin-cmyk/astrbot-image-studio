"""共享 SQLite 并发锁、日预算、熔断与自定义随机话术防线。

统一管理：
1. 跨进程全局并发租约（含崩溃/超时自动过期回收）；
2. 单用户冷却 + 三层日预算（每人每日、每群每日、全局每日）；
3. 连续上游故障自动熔断（保护 API 余额与账号安全）；
4. 权限准入检查（默认 owner_only=True，可按群/私聊白名单放开）；
5. 可配置多句随机话术池（繁忙拒单 / 冷却提示 / 超限拒单，方便贴合机器人自身人格）。
"""

from __future__ import annotations

from contextlib import closing
import random
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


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


class SharedPolicyStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lease_days: dict[str, str] = {}
        self._followup_locks: dict[str, tuple[str, float]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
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

        # 4. 三层日预算检查
        def _get_used(stype: str, sid: str) -> int:
            r = conn.execute(
                "SELECT used_count FROM daily_usage WHERE day = ? AND scope_type = ? AND scope_id = ?",
                (day, stype, sid),
            ).fetchone()
            return int(r[0]) if r else 0

        if _get_used("global", "all") >= max(cfg.global_daily_limit, 1):
            raise PolicyDenied(_pick_reply(cfg.quota_lines, DEFAULT_QUOTA_LINES))
        if not effective_admin:
            if _get_used("user", user_key) >= max(cfg.per_user_daily_limit, 1):
                raise PolicyDenied(_pick_reply(cfg.quota_lines, DEFAULT_QUOTA_LINES))
            if group_key and _get_used("group", group_key) >= max(cfg.per_group_daily_limit, 1):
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

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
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

                # 5. 原子记账与加锁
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
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        self._lease_days[lease_id] = day
        return lease_id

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
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO user_last_jobs (scope_key, job_id, job_dir_name, render_track, updated_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(scope_key) DO UPDATE SET "
                    "job_id=excluded.job_id, job_dir_name=excluded.job_dir_name, "
                    "render_track=excluded.render_track, updated_at=excluded.updated_at, expires_at=excluded.expires_at",
                    (scope_key, job_id, job_dir_name, render_track, ts, ts + eff_ttl),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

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
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT until_ts FROM user_cooldowns WHERE user_key = ?", (fkey,)).fetchone()
                if row and float(row[0]) > ts:
                    left = max(int(float(row[0]) - ts), 1)
                    raise PolicyDenied(f"续改操作太频繁啦，请 {left} 秒后再试。")
                conn.execute(
                    "INSERT INTO user_cooldowns (user_key, until_ts) VALUES (?, ?) "
                    "ON CONFLICT(user_key) DO UPDATE SET until_ts = MAX(user_cooldowns.until_ts, excluded.until_ts)",
                    (fkey, ts + cooldown_sec),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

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
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return day

    def refund_followup_text_quota(self, *, platform: str, user_id: str, day: str) -> None:
        ukey = f"{platform}:{user_id}"
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE daily_usage SET used_count = MAX(used_count - 1, 0) "
                    "WHERE day = ? AND scope_type = 'followup_text' AND scope_id = ?",
                    (day, ukey),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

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

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM active_leases WHERE lease_id = ?", (lease_id,))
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
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
