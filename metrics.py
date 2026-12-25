"""轻量隐私安全遥测日志（仅记录枚举与数值，严禁写入提示词、账号或群号）。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

ALLOWED_METRIC_KEYS: frozenset[str] = frozenset(
    {
        "ts",
        "mode",
        "domain",
        "route_confidence",
        "veto_triggered",
        "style_profile_id",
        "color_policy",
        "optics_cards",
        "creative_single_shot",
        "paid_image_calls",
        "retry_strategy",
        "compare_winner",
        "degraded_flags",
        "budget_skipped_steps",
        "wall_elapsed_sec",
        "step_timings",
        "status",
    }
)


class MetricsLogger:
    """追加写入插件数据目录 `metrics.jsonl`（独立于 jobs 清理，超限滚动 fail-open）。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        enabled: bool = True,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.enabled = bool(enabled)
        self.max_bytes = max(int(max_bytes), 64 * 1024)
        self.file_path = self.data_dir / "metrics.jsonl"

    def _rotate_if_needed(self) -> None:
        try:
            if self.file_path.is_file() and self.file_path.stat().st_size >= self.max_bytes:
                backup = self.data_dir / "metrics.jsonl.1"
                try:
                    if backup.exists():
                        backup.unlink()
                except OSError:
                    pass
                self.file_path.replace(backup)
        except OSError:
            # Windows 多进程占用时 fail-open，绝不阻塞主流程
            pass

    @staticmethod
    def sanitize_entry(entry: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in entry.items():
            if k not in ALLOWED_METRIC_KEYS:
                continue
            out[k] = v
        out.setdefault("ts", round(time.time(), 3))
        return out

    def record(self, entry: dict[str, Any]) -> None:
        if not self.enabled or not isinstance(entry, dict):
            return
        safe = self.sanitize_entry(entry)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            line = json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self.file_path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        except OSError:
            pass
