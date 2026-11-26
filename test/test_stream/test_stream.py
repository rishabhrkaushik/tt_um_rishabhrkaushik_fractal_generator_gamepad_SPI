#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Test 4: full-size views recorded from the SPI pixel stream.

Each job is one Verilator simulation of tt_um_example driven only through
its pins (harness.cpp): gamepad presses for pans/zooms/iteration changes and
Start, or SPI register writes for exact coordinates, then the whole frame is
read over the SPI stream. For every frame:
  - registers 0..5 are read back and compared with mandel_model.Regs
    (checks the gamepad navigation arithmetic over hundreds of presses),
  - every pixel is compared with the bit-exact model (render_np),
  - the stream must finish within a few hundred cycles of the model's frame
    time (from every pixel's run length, which early exit makes depend on
    the point). Where pixels finish faster than the harness reads them
    (READ_CYCLES), the FIFO can fill and hold the frame back, so the
    allowed lateness grows by that read deficit.
The frames are saved in the format view_frames.py reads, one .npz per frame
size (out/mandelbrot_frames.npz for 800x480, out/mandelbrot_frames_1920x1080
.npz), and view_frames.py --save writes out/frame_N.png for all of them.

Jobs run in parallel, longest first; the whole set (~31 G cycles at ~11 M
cycles/s per job) takes ~15 min of wall time on an 8+ core machine, most of
it the seahorse 16x N=1024 frame (10 G cycles: 84% of its pixels are inside
the set and run all 1024 iterations). With early exit a pixel takes 30
cycles per iteration up to its escape, so frame time depends on the image;
--list shows the model's cycles per job. Run from test/:

    python test_stream/test_stream.py                 # all jobs (make full_views)
    python test_stream/test_stream.py --list
    python test_stream/test_stream.py --only seahorse --jobs 4
    python test_stream/view_frames.py test_stream/out/mandelbrot_frames.npz
    pytest test_stream/test_stream.py                 # same as no arguments

Set STREAM_DIR to write somewhere else than test_stream/out. Needs
verilator (any 5.x), numpy and matplotlib (see requirements.txt).
"""

import argparse
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
TEST = os.path.dirname(HERE)
sys.path.insert(0, TEST)  # mandel_model.py

from mandel_model import (CTRL_START, PAD_BITS, REG_CTRL,  # noqa: E402
                          REG_HEIGHT, REG_WIDTH, Regs,
                          frame_cycles, q4_28, render_np, u32)

SRC = os.path.join(TEST, "..", "src")
SOURCES = ["tt_um_example.v", "mandelbrot_core.v", "gamepad_pmod.v",
           "spi_slave.v"]
BUILD = os.path.join(HERE, "build")
OUT = os.environ.get("STREAM_DIR", os.path.join(HERE, "out"))
VIEWER = os.path.join(HERE, "view_frames.py")
# The stream is timed from the end of the start command (an SPI write or
# the gamepad release report, < 400 cycles after the frame started) to the
# last pixel read (a few slots of 32 cycles after it was pushed).
STREAM_EARLY = 400
STREAM_LATE = 400
# Harness stream read time per pixel: 16 bits at SCK = clk / 2, plus the
# command/dummy bytes and CS gap of each 256-slot transaction.
READ_CYCLES = 33

_frames = {}


def frame_model(r):
    """(expected pixels, per-pixel busy cycles) of the frame registers r,
    both (height, width); cached, as it is used for the job list, the
    progress estimate and the check."""
    key = (r.cx, r.cy, r.step, r.max_iter, r.width, r.height)
    if key not in _frames:
        _frames[key] = render_np(*key, with_cycles=True)
    return _frames[key]


# --------------------------------------------------------------------------
# Script builder: harness commands + the register model they imply.
# --------------------------------------------------------------------------

class Script:
    def __init__(self):
        self.lines = []
        self.regs = Regs()
        self.spi_mode = False  # The harness resets in gamepad mode.
        self.shots = []

    def mode(self, spi):
        self.lines.append(f"mode {int(spi)}")
        self.spi_mode = spi
        return self

    def press(self, *buttons, times=1):
        bits = 0
        for b in buttons:
            bits |= 1 << PAD_BITS[b]
        for _ in range(times):
            self.lines += [f"pad {bits:03x}", "pad 000"]
            if not self.spi_mode:
                self.regs.press(set(buttons))
        return self

    def spi(self, addr, value):
        assert self.spi_mode, "SPI writes need SPI mode"
        self.lines.append(f"w {addr} {u32(value):08x}")
        self.regs.spi_write(addr, value)
        return self

    def size(self, width, height):
        """Frame size (SPI only), returning to the current mode."""
        back = self.spi_mode
        self.mode(True).spi(REG_WIDTH, width).spi(REG_HEIGHT, height)
        return self.mode(back)

    def zoom(self, presses):
        """X presses (zoom in), or B presses for a negative count."""
        return self.press("x" if presses > 0 else "b", times=abs(presses))

    def iterations(self, n):
        """A/Y presses until N = max_iter + 1 = n (a power of two)."""
        while self.regs.max_iter + 1 < n:
            self.press("a")
        while self.regs.max_iter + 1 > n:
            self.press("y")
        assert self.regs.max_iter + 1 == n
        return self

    def pan_to(self, x, y):
        """D-pad presses (diagonals first) to the centre nearest (x, y),
        one step per press at the current step."""
        step = self.regs.step
        dx = round((q4_28(x) - self.regs.cx) / step)
        dy = round((q4_28(y) - self.regs.cy) / step)
        h = "right" if dx > 0 else "left"
        v = "up" if dy > 0 else "down"
        diag = min(abs(dx), abs(dy))
        if diag:
            self.press(h, v, times=diag)
        if abs(dx) > diag:
            self.press(h, times=abs(dx) - diag)
        if abs(dy) > diag:
            self.press(v, times=abs(dy) - diag)
        return self

    def pan(self, dx, dy):
        """Pan by whole pixels (one press = one pixel)."""
        if dx:
            self.press("right" if dx > 0 else "left", times=abs(dx))
        if dy:
            self.press("up" if dy > 0 else "down", times=abs(dy))
        return self

    def goto(self, x, y, step, max_iter):
        """Exact view over SPI (SPI mode)."""
        if not self.spi_mode:
            self.mode(True)
        self.spi(0, q4_28(x)).spi(1, q4_28(y)).spi(2, step)
        return self.spi(3, max_iter)

    def shot(self, name, label):
        """Read back the registers, start the frame, stream it."""
        r = self.regs.copy()
        self.lines += [f"r {a}" for a in range(6)]
        if self.spi_mode:
            self.lines.append(f"w {REG_CTRL} {CTRL_START:08x}")
        else:
            self.lines += [f"pad {1 << PAD_BITS['start']:03x}", "pad 000"]
        self.lines.append(f"stream {r.width * r.height} {{OUT}}/{name}.bin")
        self.lines.append(f"r {REG_CTRL}")
        self.shots.append((name, label, r))
        return self

    def cycles(self):
        return sum(frame_cycles(r.width, r.height, r.max_iter,
                                frame_model(r)[1].ravel())
                   for _, _, r in self.shots)


# --------------------------------------------------------------------------
# Jobs. Each job is one simulation process (from reset); shots in a job run
# one after the other in that process.
# --------------------------------------------------------------------------

SEAHORSE = (-0.7453, 0.1127)
ELEPHANT = (0.2925, 0.0149)
TRIPLE_SPIRAL = (-0.0880, 0.6543)
MINI_BROT = (-1.7685, 0.0)
# Seahorse valley spiral centre, detailed down to the Q4.24 limit.
SPIRAL = (-0.743643887037151, 0.131825904205330)
S0 = 0x147000  # Reset step: 1x zoom. S0 >> k is 2^k x zoom.


def jobs():
    j = []

    # i. Default location (centre 0 + 0i, 1x) with the gamepad: the reset
    # view at N = 16, then A presses for N = 64, 256 and 1024.
    j.append(("default", Script()
              .shot("01_default_1x_n16", "default 1x, N=16 (reset view)")))
    for i, n in enumerate((64, 256, 1024), 2):
        j.append((f"default_n{n}", Script()
                  .iterations(n)
                  .shot(f"0{i}_default_1x_n{n}", f"default 1x, N={n}")))

    # ii. Seahorse valley: gamepad pans at 1x, zoom 8x, fine pans, then a
    # pan of a quarter screen right and up and a frame there.
    j.append(("seahorse_pad", Script()
              .pan_to(*SEAHORSE).zoom(3).pan_to(*SEAHORSE).iterations(64)
              .shot("05_seahorse_8x_n64", "seahorse valley 8x, N=64 "
                    "(gamepad pans + zoom)")
              .pan(200, 120)
              .shot("06_seahorse_8x_n64_pan", "seahorse valley 8x, N=64, "
                    "panned +200, +120 px")))
    # Exact coordinates over SPI: deeper zoom / more iterations.
    j.append(("seahorse_16x_n1024", Script()
              .goto(*SEAHORSE, S0 >> 4, 1023)
              .shot("07_seahorse_16x_n1024", "seahorse valley 16x, N=1024")))
    j.append(("seahorse_128x_n256", Script()
              .goto(-0.74364, 0.13188, S0 >> 7, 255)
              .shot("08_seahorse_128x_n256", "seahorse valley 128x, N=256")))
    j.append(("elephant", Script()
              .goto(*ELEPHANT, S0 >> 4, 255)
              .shot("09_elephant_16x_n256", "elephant valley 16x, N=256")))
    j.append(("triple_spiral", Script()
              .goto(*TRIPLE_SPIRAL, S0 >> 4, 127)
              .shot("10_triple_spiral_16x_n128",
                    "triple spiral valley 16x, N=128")))
    j.append(("mini_brot", Script()
              .goto(*MINI_BROT, S0 >> 4, 255)
              .shot("11_minibrot_16x_n256", "mini Mandelbrot 16x, N=256")))

    # Full HD: default centre with one X press (fits the set), and the
    # seahorse valley at 8x, reached with the gamepad.
    j.append(("fullhd_default", Script()
              .size(1920, 1080).zoom(1).iterations(64)
              .shot("12_fullhd_default_2x_n64", "1920x1080 default 2x, N=64")))
    j.append(("fullhd_seahorse", Script()
              .size(1920, 1080).pan_to(*SEAHORSE).zoom(3).pan_to(*SEAHORSE)
              .iterations(128)
              .shot("13_fullhd_seahorse_8x_n128",
                    "1920x1080 seahorse valley 8x, N=128")))

    # Deep zooms that need the Q4.24 core. At 4096x the pixel spacing is
    # 327 Q4.28 units = 20.4 Q4.24 LSBs, the same ratio the reset view had
    # with the old Q4.12 core. 4096x is reached with 12 gamepad X presses
    # from the reset step (exact halvings, step 327). At 65536x the spacing
    # is 20 units = 1.25 LSBs: past the core's resolution, pixels repeat.
    j.append(("spiral_1024x_n512", Script()
              .goto(*SPIRAL, S0 >> 10, 511)
              .shot("14_spiral_1024x_n512",
                    "seahorse spiral 1024x, N=512")))
    j.append(("spiral_4096x_n1024_pad", Script()
              .goto(*SPIRAL, S0, 1023).mode(False).zoom(12)
              .shot("15_spiral_4096x_n1024",
                    "seahorse spiral 4096x, N=1024 (12 X presses)")))
    j.append(("elephant_4096x_n512", Script()
              .goto(*ELEPHANT, S0 >> 12, 511)
              .shot("16_elephant_4096x_n512",
                    "elephant valley 4096x, N=512")))
    j.append(("spiral_65536x_n512", Script()
              .goto(*SPIRAL, S0 >> 16, 511)
              .shot("17_spiral_65536x_n512", "seahorse spiral 65536x, N=512 "
                    "(below Q4.24 pixel resolution)")))
    return j


# --------------------------------------------------------------------------
# Build, run, check
# --------------------------------------------------------------------------

def build():
    os.makedirs(BUILD, exist_ok=True)
    exe = os.path.join(BUILD, "Vharness")
    cmd = ["verilator", "--cc", "--exe", "--build", "-j", "8", "-O3",
           "--x-assign", "fast", "--x-initial", "fast", "--noassert",
           "-Wno-fatal", "-Wno-lint", "-Wno-style",
           "--top-module", "tt_um_example", "-Mdir", BUILD,
           "-o", "Vharness", "-CFLAGS", "-O2"]
    cmd += [os.path.join(SRC, s) for s in SOURCES]
    cmd += [os.path.join(HERE, "harness.cpp")]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    return exe


def run_job(exe, name, script, log):
    text = "\n".join(script.lines).replace("{OUT}", OUT) + "\n"
    total = script.cycles()
    t0 = time.time()
    proc = subprocess.Popen([exe], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)
    last = [0]

    def progress():
        done_cycles = 0
        for line in proc.stderr:
            if line.startswith("progress"):
                done_cycles = int(line.split()[3])
                pct = min(100, 100 * done_cycles // max(total, 1))
                if pct >= last[0] + 25:
                    last[0] = pct - pct % 25
                    log(f"  [{name}] {pct}% ({time.time() - t0:.0f} s)")
            else:
                log(f"  [{name}] {line.rstrip()}")

    th = threading.Thread(target=progress, daemon=True)
    th.start()
    out, _ = proc.communicate(text)
    th.join()
    if proc.returncode:
        raise RuntimeError(f"{name}: harness exit {proc.returncode}")
    return out.splitlines(), time.time() - t0


def check_job(name, script, out_lines, log):
    """Compare register reads, pixels and stream timing. Returns the errors
    and one record per frame: (shot, label, regs, pixels, ok)."""
    reads = [line.split() for line in out_lines if line.startswith("r ")]
    streams = [int(line.split()[2]) for line in out_lines
               if line.startswith("stream ")]
    errors = []
    results = []
    for i, (shot, label, r) in enumerate(script.shots):
        regs = reads[7 * i:7 * i + 6]
        got = [int(v, 16) for _, _, v in regs]
        exp = [r.read(a) for a in range(6)]
        if got != exp:
            errors.append(f"{shot}: registers {[hex(g) for g in got]} != "
                          f"{[hex(e) for e in exp]}")
        status = int(reads[7 * i + 6][2], 16)
        raw = os.path.join(OUT, f"{shot}.bin")
        px = np.fromfile(raw, dtype="<u2").reshape(r.height, r.width)
        os.remove(raw)
        exp_px, busy = frame_model(r)
        bad = np.argwhere(px != exp_px)
        if len(bad):
            errors.append(f"{shot}: {len(bad)} pixels differ, first (row, "
                          f"col) {bad[:5].tolist()}")
        fc = frame_cycles(r.width, r.height, r.max_iter, busy.ravel())
        # Upper bound on how far a slower reader can hold the frame back.
        deficit = int(np.maximum(0, READ_CYCLES - (busy + 1)).sum())
        if not (fc - STREAM_EARLY <= streams[i]
                <= fc + STREAM_LATE + deficit):
            errors.append(f"{shot}: stream took {streams[i]} cycles, frame "
                          f"model {fc} (+ up to {deficit} read deficit)")
        if status & 1:
            errors.append(f"{shot}: still busy after the last pixel")
        results.append((shot, label, r, px, not len(bad)))
        log(f"  [{name}] {shot}: {r.width}x{r.height} N={r.max_iter + 1} "
            f"{'pixels ok' if not len(bad) else 'PIXELS DIFFER'}, "
            f"{fc / 1e6:.0f} M cycles, {100 * float((px == 0).mean()):.0f}% "
            f"inside")
    return errors, results


def npz_path(width, height):
    name = "mandelbrot_frames" if (width, height) == (800, 480) else \
        f"mandelbrot_frames_{width}x{height}"
    return os.path.join(OUT, name + ".npz")


def save(results):
    """One .npz per frame size, in view_frames.py's format, frames sorted by
    name; returns the paths. Called after every job, so partial runs are
    kept."""
    by_size = {}
    for rec in sorted(results, key=lambda x: x[0]):
        r = rec[2]
        by_size.setdefault((r.width, r.height), []).append(rec)
    paths = []
    for (w, h), recs in sorted(by_size.items()):
        path = npz_path(w, h)
        np.savez_compressed(
            path,
            frames=np.stack([px for _, _, _, px, _ in recs]),  # (n, h, w)
            centres=np.array([(r.cx, r.cy) for _, _, r, _, _ in recs])
            / (1 << 28),                                   # (n, 2) floats
            steps=np.array([r.step for _, _, r, _, _ in recs]) / (1 << 28),
            labels=np.array([label for _, label, _, _, _ in recs]),
            max_iterations=np.array([r.max_iter + 1
                                     for _, _, r, _, _ in recs]),  # N
        )
        paths.append((path, len(recs)))
    return paths


def save_pngs(paths, log):
    """view_frames.py --save: frame_1.png, frame_2.png, ... across files."""
    n = 1
    for path, count in paths:
        subprocess.run([sys.executable, VIEWER, path, "--save", OUT,
                        "-n", str(n)], check=True, stdout=subprocess.DEVNULL)
        log(f"{os.path.basename(path)}: frame_{n}.png .. "
            f"frame_{n + count - 1}.png")
        n += count


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--only", help="run jobs whose name contains this")
    ap.add_argument("--jobs", type=int,
                    default=max(1, min(14, (os.cpu_count() or 2) // 2)))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--no-png", action="store_true",
                    help="only save the .npz files (no view_frames.py)")
    args = ap.parse_args(argv)

    todo = [(n, s) for n, s in jobs() if not args.only or args.only in n]
    todo.sort(key=lambda js: -js[1].cycles())  # Longest first.
    if args.list:
        for n, s in todo:
            print(f"{n:22s} {s.cycles() / 1e9:6.2f} G cycles, "
                  f"{len(s.lines)} commands")
        return 0
    lock = threading.Lock()

    def log(msg):
        with lock:
            print(msg, flush=True)

    os.makedirs(OUT, exist_ok=True)
    t0 = time.time()
    exe = build()
    log(f"built {exe}; {len(todo)} jobs, {args.jobs} in parallel, "
        f"{sum(s.cycles() for _, s in todo) / 1e9:.1f} G cycles in total")

    def one(js):
        n, s = js
        out, dt = run_job(exe, n, s, log)
        log(f"  [{n}] simulated in {dt:.0f} s "
            f"({s.cycles() / dt / 1e6:.1f} M cycles/s)")
        return check_job(n, s, out, log)

    errors, results, paths = [], [], []
    with ThreadPoolExecutor(args.jobs) as pool:
        for fut in as_completed([pool.submit(one, js) for js in todo]):
            e, r = fut.result()
            errors += e
            results += r
            paths = save(results)
    log(f"{len(results)} frames in {(time.time() - t0) / 60:.1f} min")
    for path, count in paths:
        log(f"saved {count} frame(s) to {path}")
    if not args.no_png:
        save_pngs(paths, log)
    for e in errors:
        log("FAIL " + e)
    return 1 if errors else 0


def test_full_views():
    assert main([]) == 0


if __name__ == "__main__":
    sys.exit(main())
