import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("harden_report", Path(__file__).resolve().parent / "harden_report.py")
report = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report)


class HardenReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.logs = self.root / "logs"
        self.run_dir = self.root / "runs" / "wokwi"
        for name, value in (("ROOT", self.root), ("LOG_DIR", self.logs), ("RUN_DIR", self.run_dir)):
            patcher = patch.object(report, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "info.yaml").write_text('project:\n  tiles: "8x2"\n')

    def invoke(self, fake_run):
        def fake_git(*args):
            return {"rev-parse": "abc123" if args[1] == "HEAD" else "main",
                    "log": "message | with markup",
                    "status": " M src/example.v\n?? new.v"}[args[0]]

        output = io.StringIO()
        with patch.object(report, "git", side_effect=fake_git), \
             patch.object(report, "run_command", side_effect=fake_run), \
             patch("sys.argv", ["harden_report.py", "--comment", "build | note\nsecond line"]), \
             contextlib.redirect_stdout(output):
            status = report.main()
        return status, output.getvalue()

    def test_success_and_history(self):
        def run(flag, pdk, log):
            if flag == "--harden":
                (self.run_dir / "final").mkdir(parents=True)
                (self.run_dir / "final" / "metrics.json").write_text(json.dumps({
                    "design__instance__area": 200,
                    "design__instance__area__stdcell": 123.5,
                    "design__core__area": 500,
                }))
                (self.run_dir / "warning.log").write_text("First warning\nSecond | warning\n")
                (self.run_dir / "error.log").write_text("")
                return 0, "[12:00:00] WARNING console warning\n"
            if flag == "--print-cell-category":
                return 0, "# Cell usage by Category\n| Category | Cells | Count |\n| Logic | xyz | 42 |\n## 42 total cells\n"
            return 0, ""

        status, output = self.invoke(run)
        self.assertEqual(status, 0)
        self.assertIn("Result:          Success", output)
        self.assertIn("8x2 (16 tiles)", output)
        self.assertIn("123.50 µm²", output)
        self.assertIn("24.70% of core area (500.00 µm²)", output)
        self.assertRegex(output, r"\| Logic\s+\|\s+42 \|")
        self.assertIn("Errors:        0 unique messages", output)
        self.assertIn("Warnings:      3 unique messages", output)
        self.assertIn("First warning", output)
        history = (self.logs / "build_logs.md").read_text()
        self.assertIn("build &#124; note<br>second line", history)
        self.assertIn("message &#124; with markup", history)
        self.assertIn("Second &#124; warning", history)
        self.assertIn("24.70% of core area", history)
        self.assertIn("3 unique messages", history)
        self.assertIn("Logic: 42", history)
        self.assertEqual(len(history.splitlines()), 5)
        log_file = next(self.logs.glob("*_abc123_harden.log"))
        self.assertRegex(log_file.name, r"^\d{8}T\d{6}Z_abc123_harden\.log$")
        self.assertIn(f"[Full log]({log_file.name})", history)
        self.assertIn("Second | warning", log_file.read_text())
        report.append_table(["second"] * 14, "second.log")
        self.assertEqual(len((self.logs / "build_logs.md").read_text().splitlines()), 6)

    def test_config_failure_does_not_read_old_run(self):
        (self.run_dir / "final").mkdir(parents=True)
        (self.run_dir / "final" / "metrics.json").write_text('{"design__instance__area": 999}')
        (self.run_dir / "warning.log").write_text("stale warning")
        calls = []

        def run(flag, pdk, log):
            calls.append(flag)
            return 2, "ERROR: configuration failed\n"

        status, output = self.invoke(run)
        self.assertEqual(status, 2)
        self.assertEqual(calls, ["--create-user-config"])
        self.assertIn("Failed (exit code 2)", output)
        history = (self.logs / "build_logs.md").read_text()
        self.assertIn("configuration failed", history)
        self.assertNotIn("stale warning", history)
        self.assertNotIn("999", history)

    def test_harden_failure_collects_new_run_diagnostics(self):
        def run(flag, pdk, log):
            if flag == "--harden":
                self.run_dir.mkdir(parents=True)
                (self.run_dir / "error.log").write_text("routing failed\n")
                (self.run_dir / "warning.log").write_text("routing warning\n")
                return 1, "ERROR: harden failed\n"
            return 0, ""

        status, output = self.invoke(run)
        self.assertEqual(status, 1)
        self.assertIn("routing failed", output)
        self.assertIn("routing warning", (self.logs / "build_logs.md").read_text())

    def test_report_failure_is_recorded_separately(self):
        def run(flag, pdk, log):
            if flag == "--harden":
                self.run_dir.mkdir(parents=True)
            if flag == "--print-cell-category":
                return 1, "report failed without a severity prefix\n"
            return 0, ""

        status, output = self.invoke(run)
        self.assertEqual(status, 0)
        self.assertIn("Result:          Success", output)
        self.assertIn("--print-cell-category report failed", output)
        self.assertIn("--print-cell-category report failed", (self.logs / "build_logs.md").read_text())

    def test_duration_and_missing_area_metrics(self):
        self.assertEqual(report.format_duration(0), "0 hr 00 min 00 sec")
        self.assertEqual(report.format_duration(3661.9), "1 hr 01 min 01 sec")
        self.assertEqual(report.format_duration(86461), "24 hr 01 min 01 sec")
        (self.run_dir / "final").mkdir(parents=True)
        metrics = self.run_dir / "final" / "metrics.json"
        metrics.write_text('{"design__instance__area": 999}')
        self.assertEqual(report.instance_area(), "Unavailable")
        metrics.write_text('{"design__instance__area__stdcell": 123.5, "design__core__area": 0}')
        self.assertEqual(report.instance_area(), "123.50 µm² (standard cells, excluding fill and tap cells); core area percentage unavailable")

    def test_shell_entry_point_with_fake_tool(self):
        source_dir = Path(__file__).resolve().parent
        tools_dir = self.root / "tools"
        tools_dir.mkdir()
        shutil.copy(source_dir / "harden.sh", tools_dir / "harden.sh")
        shutil.copy(source_dir / "harden_report.py", tools_dir / "harden_report.py")
        tool = self.root / "tt" / "tt_tool.py"
        tool.parent.mkdir()
        tool.write_text('''#!/usr/bin/env python3
import json
from pathlib import Path
import sys
flag = sys.argv[-1]
if flag == "--harden":
    run = Path("runs/wokwi")
    (run / "final").mkdir(parents=True)
    (run / "final/metrics.json").write_text(json.dumps({"design__instance__area__stdcell": 17, "design__core__area": 100}))
    (run / "warning.log").write_text("mock warning\\n")
    print("Hardening finished")
elif flag == "--print-cell-category":
    print("# Cell usage by Category\\n| Logic | cells | 3 |\\n## 3 total cells")
''')
        tool.chmod(0o755)
        result = subprocess.run(["bash", str(tools_dir / "harden.sh"), "--comment", "integration"],
                                cwd="/", text=True, capture_output=True,
                                env={**os.environ, "PDK": "sky130A"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Hardening finished", result.stdout)
        self.assertRegex(result.stdout, r"\| Logic\s+\|\s+3 \|")
        self.assertIn("17.00% of core area", result.stdout)
        self.assertIn("mock warning", (self.logs / "build_logs.md").read_text())


if __name__ == "__main__":
    unittest.main()