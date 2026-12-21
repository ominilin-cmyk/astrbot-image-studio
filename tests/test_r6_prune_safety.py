"""R6 专项回归测试：自动清理 _prune_old_jobs 仅删除确认归属的自有目录（仅使用专用临时目录）。"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image as PILImage

try:
    from ._loader import ensure_plugin_package
except ImportError:
    from _loader import ensure_plugin_package

ensure_plugin_package()

from astrbot_plugin_image_studio.gemini_client import ImageGenResult, JsonGenResult  # noqa: E402
from astrbot_plugin_image_studio.harness import (  # noqa: E402
    HarnessRequest,
    ImageHarnessEngine,
    _prune_old_jobs,
)


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (32, 32), (180, 200, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _write_marker(d: Path, *, schema_version=1, plugin_id="astrbot_image_studio", job_id=None) -> Path:
    m = d / ".image_studio_job_owner.json"
    m.write_text(
        json.dumps(
            {
                "schema_version": schema_version,
                "plugin_id": plugin_id,
                "job_id": d.name if job_id is None else job_id,
                "created_at": 1_700_000_000.0,
            }
        ),
        encoding="utf-8",
    )
    return m


def _set_mtime(p: Path, ts: float) -> None:
    os.utime(p, (ts, ts))


class _FakeClient:
    def __init__(self, fail_plan: bool = False):
        self.fail_plan = fail_plan

    async def generate_json(self, **kw):
        if self.fail_plan:
            raise RuntimeError("mock failure after mkdir")
        sys_p = str(kw.get("system_prompt") or "")
        if "视觉成品回检门禁" in sys_p:
            return JsonGenResult(data={"passed": True, "hard_fail_items": []}, elapsed_sec=0.01, model="m", usage={})
        if "可编辑海报 .pptx 模式" in sys_p:
            return JsonGenResult(
                data={
                    "safety_blocked": False,
                    "bg_image_prompt": "干净背景",
                    "poster_spec": {"title": "测试海报", "subtitle": "副标题"},
                },
                elapsed_sec=0.01,
                model="m",
                usage={},
            )
        return JsonGenResult(
            data={"safety_blocked": False, "final_image_prompt": "蓝色天空", "expected_visible_texts": []},
            elapsed_sec=0.01,
            model="m",
            usage={},
        )

    async def generate_image(self, **kw):
        return ImageGenResult(image_bytes=_png_bytes(), mime_type="image/png", elapsed_sec=0.01, model="m", usage={})


class TestR6PruneSafety(unittest.TestCase):
    def test_01_marker_written_on_auto_new_and_followup_and_failed_jobs_not_existing(self):
        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                jobs = Path(tmp) / "jobs"
                eng = ImageHarnessEngine(client=_FakeClient(), jobs_root=jobs)

                # 1a. 正常新建自动编号目录带标记
                r1 = await eng.run(HarnessRequest(prompt="测试海报 可编辑", editable_poster=True))
                mf1 = r1.job_dir / ".image_studio_job_owner.json"
                self.assertTrue(mf1.is_file())
                d1 = json.loads(mf1.read_text(encoding="utf-8"))
                self.assertEqual(d1["schema_version"], 1)
                self.assertEqual(d1["plugin_id"], "astrbot_image_studio")
                self.assertEqual(d1["job_id"], r1.job_dir.name)

                # 1b. 续改重打包新建目录带标记
                r2 = await eng.run_followup_edit_text(
                    job_dir_name=r1.job_dir.name, instruction="标题=新标题", is_admin=True
                )
                mf2 = r2.job_dir / ".image_studio_job_owner.json"
                self.assertTrue(mf2.is_file())
                self.assertEqual(json.loads(mf2.read_text(encoding="utf-8"))["job_id"], r2.job_dir.name)

                # 1c. 失败任务目录同样已写入标记（独立于 resume_manifest.json）
                eng_fail = ImageHarnessEngine(client=_FakeClient(fail_plan=True), jobs_root=jobs)
                before = {p.name for p in jobs.iterdir()}
                with self.assertRaises(RuntimeError):
                    await eng_fail.run(HarnessRequest(prompt="会失败的任务"))
                after = {p.name for p in jobs.iterdir()}
                new_dirs = list(after - before)
                self.assertEqual(len(new_dirs), 1)
                fail_dir = jobs / new_dirs[0]
                self.assertFalse((fail_dir / "resume_manifest.json").exists())
                self.assertTrue((fail_dir / ".image_studio_job_owner.json").is_file())

                # 1d. 已存在目录不补标
                existing = jobs / "job_1700000000_deadbe"
                existing.mkdir(parents=True)
                sentinel = existing / "keep.txt"
                sentinel.write_text("external-sentinel", encoding="utf-8")
                h_before = _sha256(sentinel)
                await eng.run(HarnessRequest(prompt="测试复用外部目录", job_id="job_1700000000_deadbe"))
                self.assertFalse((existing / ".image_studio_job_owner.json").exists())
                self.assertEqual(_sha256(sentinel), h_before)

        asyncio.run(_run())

    def test_02_prune_skips_unmarked_forged_and_keeps_recent_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs"
            jobs.mkdir()
            old_ts = time.time() - 10 * 86400
            recent_ts = time.time() - 60

            # 过期自有目录 -> 应删除
            owned_old = jobs / "job_1700000001_aa11bb"
            owned_old.mkdir()
            _write_marker(owned_old)
            _set_mtime(owned_old, old_ts)

            # 近期自有目录 -> 保留
            owned_recent = jobs / "job_1799999999_cc22dd"
            owned_recent.mkdir()
            _write_marker(owned_recent)
            _set_mtime(owned_recent, recent_ts)

            # 无标记同名旧目录 -> 必须保留且哨兵哈希不变
            unmarked = jobs / "job_1700000002_ee33ff"
            unmarked.mkdir()
            s_unmarked = unmarked / "sentinel.bin"
            s_unmarked.write_bytes(b"unmarked-important-data")
            h_unmarked = _sha256(s_unmarked)
            _set_mtime(unmarked, old_ts)

            # 损坏 JSON 标记 -> 保留
            corrupt = jobs / "job_1700000003_112233"
            corrupt.mkdir()
            (corrupt / ".image_studio_job_owner.json").write_text("{not json", encoding="utf-8")
            s_corrupt = corrupt / "sentinel.bin"
            s_corrupt.write_bytes(b"corrupt-data")
            h_corrupt = _sha256(s_corrupt)
            _set_mtime(corrupt, old_ts)

            # 伪造 plugin_id / schema_version / job_id 不匹配 -> 全部保留
            for idx, kw in enumerate(
                (
                    {"plugin_id": "other_plugin"},
                    {"schema_version": 999},
                    {"job_id": "job_1700000099_ffffff"},
                ),
                start=4,
            ):
                fd = jobs / f"job_170000000{idx}_44556{idx}"
                fd.mkdir()
                _write_marker(fd, **kw)
                sf = fd / "sentinel.bin"
                sf.write_bytes(f"forged-{idx}".encode())
                _set_mtime(fd, old_ts)

            # 命名格式不严格匹配的目录（即使带标记）-> 保留
            bad_name = jobs / "job_custom_name"
            bad_name.mkdir()
            _write_marker(bad_name)
            _set_mtime(bad_name, old_ts)

            _prune_old_jobs(jobs, max_age_days=7, max_dirs=100, min_protect_sec=3600)

            self.assertFalse(owned_old.exists(), "过期自有目录应被清理")
            self.assertTrue(owned_recent.exists(), "近期自有目录应保留")
            self.assertTrue(unmarked.exists(), "无标记同名旧目录必须保留")
            self.assertEqual(_sha256(s_unmarked), h_unmarked)
            self.assertTrue(corrupt.exists(), "损坏标记目录必须保留")
            self.assertEqual(_sha256(s_corrupt), h_corrupt)
            for idx in (4, 5, 6):
                self.assertTrue((jobs / f"job_170000000{idx}_44556{idx}").exists())
            self.assertTrue(bad_name.exists())

    def test_03_max_dirs_counts_only_owned_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs"
            jobs.mkdir()
            base_ts = time.time() - 3 * 86400  # 未满 7 天但已超保护期

            # 20 个无标记外部目录（比自有目录更旧）
            ext_sentinels = []
            for i in range(20):
                ed = jobs / f"job_{1_700_000_100 + i}_aaa{i:03x}"
                ed.mkdir()
                sf = ed / "ext.txt"
                sf.write_text(f"ext-{i}", encoding="utf-8")
                ext_sentinels.append((sf, _sha256(sf)))
                _set_mtime(ed, base_ts - 1000 + i)

            # 105 个自有目录（mtime 按序递增）
            owned = []
            for i in range(105):
                od = jobs / f"job_{1_700_001_000 + i}_bbb{i:03x}"
                od.mkdir()
                _write_marker(od)
                _set_mtime(od, base_ts + i)
                owned.append(od)

            _prune_old_jobs(jobs, max_age_days=7, max_dirs=100, min_protect_sec=3600)

            for sf, h in ext_sentinels:
                self.assertTrue(sf.is_file(), f"外部目录不应计入或被删: {sf}")
                self.assertEqual(_sha256(sf), h)
            # 最旧 5 个自有目录应被清理，其余 100 个保留
            for od in owned[:5]:
                self.assertFalse(od.exists(), f"超出上限最旧自有目录应删除: {od.name}")
            for od in owned[5:]:
                self.assertTrue(od.exists(), f"上限内自有目录应保留: {od.name}")

    def test_04_reparse_point_and_simulated_symlink_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            jobs = tp / "jobs"
            jobs.mkdir()
            target_dir = tp / "external_target"
            target_dir.mkdir()
            target_sentinel = target_dir / "keep_me.txt"
            target_sentinel.write_text("do-not-delete", encoding="utf-8")
            h_target = _sha256(target_sentinel)
            old_ts = time.time() - 10 * 86400

            # 模拟目录属性含 FILE_ATTRIBUTE_REPARSE_POINT (0x400) 与 S_IFLNK
            fake_lnk = jobs / "job_1700000010_abcdef"
            fake_lnk.mkdir()
            _write_marker(fake_lnk)
            _set_mtime(fake_lnk, old_ts)
            real_lstat = os.lstat

            def _mock_lstat_reparse(path, *args, **kwargs):
                st = real_lstat(path, *args, **kwargs)
                if Path(path) == fake_lnk:
                    return type(
                        "_FakeStat",
                        (),
                        {
                            "st_mode": stat.S_IFDIR | 0o755,
                            "st_mtime": old_ts,
                            "st_size": st.st_size,
                            "st_file_attributes": 0x400,
                        },
                    )()
                return st

            with patch("os.lstat", side_effect=_mock_lstat_reparse):
                _prune_old_jobs(jobs, max_age_days=7, max_dirs=100, min_protect_sec=3600)
            self.assertTrue(fake_lnk.exists(), "模拟重解析点目录必须跳过")

            def _mock_lstat_symlink(path, *args, **kwargs):
                st = real_lstat(path, *args, **kwargs)
                if Path(path) == fake_lnk:
                    return type(
                        "_FakeStat",
                        (),
                        {
                            "st_mode": stat.S_IFLNK | 0o777,
                            "st_mtime": old_ts,
                            "st_size": st.st_size,
                            "st_file_attributes": 0,
                        },
                    )()
                return st

            with patch("os.lstat", side_effect=_mock_lstat_symlink):
                _prune_old_jobs(jobs, max_age_days=7, max_dirs=100, min_protect_sec=3600)
            self.assertTrue(fake_lnk.exists(), "模拟符号链接目录必须跳过")

            # 若系统支持创建真实 Windows 目录联接，也验证真实联接
            if os.name == "nt":
                junction = jobs / "job_1700000011_fedcba"
                _write_marker(target_dir, job_id=junction.name)
                proc = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junction), str(target_dir)],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode == 0:
                    try:
                        _prune_old_jobs(jobs, max_age_days=7, max_dirs=100, min_protect_sec=3600)
                        self.assertTrue(junction.exists(), "真实目录联接必须跳过")
                        self.assertTrue(target_sentinel.is_file())
                        self.assertEqual(_sha256(target_sentinel), h_target)
                    finally:
                        subprocess.run(["cmd", "/c", "rmdir", str(junction)], capture_output=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
