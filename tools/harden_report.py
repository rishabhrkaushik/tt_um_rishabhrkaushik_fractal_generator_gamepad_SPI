#!/usr/bin/env python3
"""Run Tiny Tapeout hardening and retain a Markdown history of its results."""

import argparse
import fcntl
import html
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"
RUN_DIR = ROOT / "runs" / "wokwi"
TT = ROOT / "tt" / "tt_tool.py"
SEVERITY = re.compile(r"^\s*(?:\[[^\]]+\]\s*)?(WARNING|ERROR|FATAL):?(?:\s|$)", re.IGNORECASE)


def git(*args):
    try:
        result = subprocess.run(["git", *args], cwd=ROOT, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    return result.stdout.rstrip("\r\n") if result.returncode == 0 else None


def run_command(flag, pdk, log):
    command = [str(TT), "--pdk", pdk, flag]
    log.write(f"\n--- {flag} ---\n")
    log.flush()
    print(f"\n=== {flag} ===", flush=True)
    output = []
    try:
        process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace",
                                   bufsize=1)
        try:
            for line in process.stdout:
                output.append(line)
                log.write(line)
                log.flush()
                print(line, end="", flush=True)
            return process.wait(), "".join(output)
        except KeyboardInterrupt:
            process.terminate()
            process.wait()
            raise
    except OSError as exc:
        message = f"ERROR: Could not run {flag}: {exc}\n"
        log.write(message)
        print(message, end="", file=sys.stderr)
        return 127, message


def directory_identity(path):
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_ctime_ns
    except OSError:
        return None


def tiles_targeted():
    try:
        import yaml
    except ImportError:
        return "Unavailable"
    try:
        with (ROOT / "info.yaml").open(encoding="utf-8") as source:
            tiles = str(yaml.safe_load(source)["project"]["tiles"])
        match = re.fullmatch(r"(\d+)x(\d+)", tiles)
        return f"{tiles} ({int(match[1]) * int(match[2])} tiles)" if match else tiles
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        return "Unavailable"


def instance_area():
    try:
        with (RUN_DIR / "final" / "metrics.json").open(encoding="utf-8") as source:
            metrics = json.load(source)
        area = float(metrics["design__instance__area__stdcell"])
        if not math.isfinite(area) or area < 0:
            return "Unavailable"
        result = f"{area:,.2f} µm² (standard cells, excluding fill and tap cells)"
        try:
            core_area = float(metrics["design__core__area"])
            if math.isfinite(core_area) and core_area > 0:
                result += f"; {area / core_area * 100:.2f}% of core area ({core_area:,.2f} µm²)"
            else:
                result += "; core area percentage unavailable"
        except (KeyError, TypeError, ValueError, OverflowError):
            result += "; core area percentage unavailable"
        return result
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return "Unavailable"


def cell_categories(output):
    categories = []
    in_table = False
    for line in output.splitlines():
        if line.strip() == "# Cell usage by Category":
            in_table = True
        elif in_table and line.startswith("## "):
            break
        elif in_table and line.startswith("|"):
            columns = [column.strip() for column in line.strip("|").split("|")]
            if len(columns) >= 3 and columns[2].isdigit():
                categories.append((columns[0], int(columns[2])))
    return categories


def format_duration(seconds):
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours} hr {minutes:02d} min {seconds:02d} sec"


def format_category_table(categories):
    if not categories:
        return "  Unavailable"
    width = max(len("Category"), *(len(name) for name, _ in categories))
    count_width = max(len("Cells"), *(len(f"{count:,}") for _, count in categories))
    border = f"  +{'-' * (width + 2)}+{'-' * (count_width + 2)}+"
    lines = [border, f"  | {'Category':<{width}} | {'Cells':>{count_width}} |", border]
    lines.extend(f"  | {name:<{width}} | {count:>{count_width},} |" for name, count in categories)
    lines.append(border)
    lines.append("  Counts are standard-cell instances, including physical-only cells where listed.")
    return "\n".join(lines)


def diagnostics(outputs, fresh_run, log):
    errors, warnings = [], []
    for output in outputs:
        for line in output.splitlines():
            match = SEVERITY.match(line)
            if match:
                (warnings if match[1].lower().startswith("warning") else errors).append(line.strip())
    if fresh_run:
        for filename, target in (("error.log", errors), ("warning.log", warnings)):
            try:
                content = (RUN_DIR / filename).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            log.write(f"\n--- LibreLane {filename} ---\n{content}\n")
            target.extend(line.strip() for line in content.splitlines() if line.strip())
    # Identical messages can appear both in the console and LibreLane logs.
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


def markdown(value):
    # Escape HTML and table delimiters, and retain multiline content within a cell.
    return html.escape(str(value)).replace("|", "&#124;").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def append_table(fields, log_name):
    report = LOG_DIR / "build_logs.md"
    with report.open("a+", encoding="utf-8") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0, os.SEEK_END)
        if file.tell() == 0:
            file.write("# Hardening build history\n\n")
            file.write("| Start (UTC) | Duration | Result | PDK | Git status | Commit ID | Commit message | Uncommitted files | Build comment | Tiles targeted | Area used | Cells by category | Errors | Warnings | Full log |\n")
            file.write("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
        values = [markdown(value) for value in fields]
        values.append(f"[Full log]({log_name})")
        file.write("| " + " | ".join(values) + " |\n")
        file.flush()
        fcntl.flock(file, fcntl.LOCK_UN)


def diagnostic_summary(messages):
    if not messages:
        return "0 unique messages"
    preview = "; ".join(message[:200] for message in messages[:3])
    suffix = "; …" if len(messages) > 3 else ""
    return f"{len(messages)} unique messages: {preview}{suffix} (see full log and build history)"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comment", default="", help="optional description recorded with the build")
    args = parser.parse_args()
    started = datetime.now(timezone.utc)
    timer = time.monotonic()
    pdk = os.environ.get("PDK") or "sky130A"
    commit = git("rev-parse", "HEAD") or "unknown"
    message = git("log", "-1", "--pretty=%s") or "Unavailable"
    branch = git("rev-parse", "--abbrev-ref", "HEAD") or "Unavailable"
    changes = git("status", "--porcelain", "--untracked-files=all")
    git_status = "Unavailable" if changes is None else f"{branch} ({'dirty' if changes else 'clean'})"
    changes = changes if changes is not None else "Unavailable"
    changes = changes or "None"
    tiles = tiles_targeted()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_name = f"{started:%Y%m%dT%H%M%SZ}_{commit}_harden.log"
    log_path = LOG_DIR / log_name
    try:
        log = log_path.open("x", encoding="utf-8")
    except FileExistsError:
        print(f"A build log already exists for this second: {log_path}", file=sys.stderr)
        return 1
    print(f"Hardening started {started:%Y-%m-%d %H:%M:%S UTC} (PDK: {pdk}); log: {log_path}", flush=True)
    outputs = []
    categories = []
    status = 1
    build_attempted = False
    old_run = directory_identity(RUN_DIR)
    with log:
        log.write(f"Start: {started.isoformat()}\nPDK: {pdk}\nGit status: {git_status}\nCommit: {commit}\nCommit message: {message}\nUncommitted files:\n{changes}\nBuild comment: {args.comment or 'None'}\n")
        try:
            status, output = run_command("--create-user-config", pdk, log)
            outputs.append(output)
            if status == 0:
                build_attempted = True
                status, output = run_command("--harden", pdk, log)
                outputs.append(output)
            if status == 0:
                for flag in ("--print-warnings", "--print-cell-summary", "--print-cell-category", "--print-stats"):
                    report_status, output = run_command(flag, pdk, log)
                    outputs.append(output)
                    if report_status:
                        notice = f"ERROR: {flag} report failed (exit code {report_status})"
                        log.write(notice + "\n")
                        outputs.append(notice)
                    elif flag == "--print-cell-category":
                        categories = cell_categories(output)
        except KeyboardInterrupt:
            status = 130
            outputs.append("ERROR: Build interrupted")
            log.write("\nERROR: Build interrupted\n")
        fresh_run = build_attempted and directory_identity(RUN_DIR) is not None and directory_identity(RUN_DIR) != old_run
        area = instance_area() if status == 0 and fresh_run else "Unavailable"
        errors, warnings = diagnostics(outputs, fresh_run, log)
        duration = format_duration(time.monotonic() - timer)
        result = "Success" if status == 0 else f"Failed (exit code {status})"
        errors_text = f"{len(errors)} unique messages" + ("\n" + "\n".join(errors) if errors else "")
        warnings_text = f"{len(warnings)} unique messages" + ("\n" + "\n".join(warnings) if warnings else "")
        categories_text = "\n".join(f"{name}: {count:,}" for name, count in categories) or "Unavailable"
        fields = [started.strftime("%Y-%m-%d %H:%M:%S UTC"), duration, result, pdk,
                  git_status, commit, message, changes, args.comment or "None", tiles,
                  area, categories_text, errors_text, warnings_text]
        append_table(fields, log_name)
        summary = (
            "\n==================== Build summary ====================\n"
            f"Result:          {result}\n"
            f"Started (UTC):   {fields[0]}\n"
            f"Elapsed:         {duration}\n"
            f"PDK:             {pdk}\n"
            f"Build comment:   {args.comment or 'None'}\n"
            "\nGit\n"
            f"  Status:        {git_status}\n"
            f"  Commit:        {commit}\n"
            f"  Message:       {message}\n"
            f"  Uncommitted:   {changes.replace(chr(10), chr(10) + '                 ')}\n"
            "\nDesign\n"
            f"  Tiles:         {tiles}\n"
            f"  Area:          {area}\n"
            "\nCell counts by category\n"
            f"{format_category_table(categories)}\n"
            "\nDiagnostics\n"
            f"  Errors:        {diagnostic_summary(errors)}\n"
            f"  Warnings:      {diagnostic_summary(warnings)}\n"
            f"\nFull log:        {log_path}\n"
            f"Build history:   {LOG_DIR / 'build_logs.md'}\n"
            "=======================================================\n"
        )
        log.write(summary)
        print(summary, flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main())