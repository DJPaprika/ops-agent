"""Linux `/proc` 指标采集单元测试（使用 tempfile 模拟 `/proc`，跨平台可运行）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.tools import local_ops


class LinuxMetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.proc = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_fake_proc(self) -> None:
        # 第一次与第二次 /proc/stat：总增量 100，空闲增量 25 => CPU 使用率 75.0%
        (self.proc / "stat").write_text(
            "cpu  100 0 50 300 50 0 0 0 0 0\n",
            encoding="utf-8",
        )
        (self.proc / "meminfo").write_text(
            "MemTotal:       16384000 kB\n"
            "MemFree:         2048000 kB\n"
            "MemAvailable:    8192000 kB\n",
            encoding="utf-8",
        )

        # 进程 1：常规进程
        p1 = self.proc / "101"
        p1.mkdir()
        (p1 / "comm").write_text("python3\n", encoding="utf-8")
        (p1 / "status").write_text("Name:\tpython3\nVmRSS:\t204800 kB\n", encoding="utf-8")
        # 字段：pid (comm) state ppid pgrp session tty_nr tpgid flags minflt cminflt majflt cmajflt utime stime
        (p1 / "stat").write_text(
            "101 (python3) S 1 1 1 0 -1 4194304 0 0 0 0 350 150 0 0 20 0 1 0 0 0 0\n",
            encoding="utf-8",
        )

        # 进程 2：进程名包含空格与括号，检验最后一个 ')' 切分
        p2 = self.proc / "202"
        p2.mkdir()
        (p2 / "comm").write_text("worker (gpu) 1\n", encoding="utf-8")
        (p2 / "status").write_text("Name:\tworker\nVmRSS:\t512000 kB\n", encoding="utf-8")
        (p2 / "stat").write_text(
            "202 (worker (gpu) 1) R 1 1 1 0 -1 4194304 0 0 0 0 800 400 0 0 20 0 1 0 0 0 0\n",
            encoding="utf-8",
        )

        # 非 PID 目录应被忽略
        (self.proc / "net").mkdir()

    def test_collect_linux_metrics_parses_mem_cpu_and_processes(self) -> None:
        self._write_fake_proc()
        seq = [(500, 350), (600, 375)]
        with mock.patch.object(local_ops, "_read_linux_cpu_times", side_effect=seq), mock.patch.object(
            local_ops.time, "sleep"
        ):
            metrics = local_ops._collect_linux_metrics(top_n=2, proc_root=self.proc, sample_interval=0.01)

        self.assertEqual(metrics["cpu_load_percent"], 75.0)
        self.assertEqual(metrics["memory"]["total_mb"], 16000.0)
        self.assertEqual(metrics["memory"]["free_mb"], 8000.0)
        self.assertEqual(metrics["memory"]["used_mb"], 8000.0)
        self.assertEqual(metrics["memory"]["used_percent"], 50.0)

        procs = metrics["top_processes"]
        self.assertEqual(len(procs), 2)
        # 应按内存降序排列，且进程名含括号与空格能正确解析 CPU 秒数
        self.assertEqual(procs[0]["pid"], 202)
        self.assertEqual(procs[0]["name"], "worker (gpu) 1")
        self.assertEqual(procs[0]["working_set_mb"], 500.0)
        self.assertEqual(procs[0]["cpu_seconds"], 12.0)
        self.assertEqual(procs[1]["pid"], 101)
        self.assertEqual(procs[1]["working_set_mb"], 200.0)
        self.assertEqual(procs[1]["cpu_seconds"], 5.0)

    def test_meminfo_fallback_without_mem_available(self) -> None:
        (self.proc / "meminfo").write_text(
            "MemTotal:       4096 kB\n"
            "MemFree:        1024 kB\n"
            "Buffers:         512 kB\n"
            "Cached:          512 kB\n",
            encoding="utf-8",
        )
        mem = local_ops._parse_linux_meminfo(self.proc)
        self.assertIsNotNone(mem)
        assert mem is not None
        self.assertEqual(mem["used_percent"], 50.0)

    def test_collect_linux_metrics_handles_empty_proc(self) -> None:
        metrics = local_ops._collect_linux_metrics(top_n=5, proc_root=self.proc, sample_interval=0.0)
        self.assertEqual(metrics, {})

    def test_inspect_system_health_dispatches_linux_branch(self) -> None:
        fake_metrics = {
            "cpu_load_percent": 12.3,
            "memory": {"total_mb": 8192.0, "free_mb": 4096.0, "used_mb": 4096.0, "used_percent": 50.0},
            "top_processes": [{"name": "python3", "pid": 1, "working_set_mb": 42.0, "cpu_seconds": 1.2}],
        }
        with mock.patch.object(local_ops.sys, "platform", "linux"), mock.patch.object(
            local_ops, "_collect_linux_metrics", return_value=fake_metrics
        ) as mock_collect:
            info = local_ops.inspect_system_health(top_n=3)

        mock_collect.assert_called_once_with(3)
        self.assertEqual(info["cpu_load_percent"], 12.3)
        self.assertIn("Linux /proc", info["note"])


if __name__ == "__main__":
    unittest.main()
