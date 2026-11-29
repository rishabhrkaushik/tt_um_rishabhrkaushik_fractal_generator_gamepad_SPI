# SPDX-License-Identifier: Apache-2.0
"""Test 3: small views at different iteration levels and positions.

Each view is set up and started in one SPI burst (registers 0..5 + ctrl),
read back through the SPI pixel stream and compared pixel by pixel with the
bit-exact model (mandel_model.render). On RTL, the run of every pixel is
also checked at exact clock cycles: its start edge, the Q4.24 px/py and
max_iter the core reads, its done edge, and the edge the frame ends.
An ASCII rendering of each view is logged for manual inspection.

views_00 checks the core's own protocol on the testbench's second core
instance (tb.test_core): run length (early exit: 30 cycles per iteration,
ending 15 cycles into the escape iteration if y escapes, at its end if only
x does, after 30 * N cycles if the point does not escape, one cycle if a
Julia z0 is outside the escape box), last/done timing, results held until
the next start, max_iteration changes mid-run.

views_05/06 render Julia sets (z0 = pixel, c = jx + jy*i, selected by ctrl
bit 1) and check the dropped pixel when jx/jy or the fractal change during
a frame.
"""

import random

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly

from mandel_model import (CORE_MAX, CORE_MIN, CORE_SHIFT, CORE_TWO,
                          CTRL_JULIA, CTRL_START, ITER_CYCLES, REG_CTRL,
                          REG_CX, REG_JX, Y_CYCLES, ascii_view, core_cycles,
                          core_input, core_run, frame_points, pixel_period,
                          q4_28, render, u32)
from tt_drivers import CLK_NS, RTL, RtlMonitor, Spi, TT

# (label, cx, cy, step, max_iter, width, height). Floats are converted to
# Q4.28; ints are raw Q4.28 register values.
ITERATION_LEVELS = [
    ("whole set, N=1", -0.75, 0.0, 0.125, 0, 24, 18),
    ("whole set, N=2", -0.75, 0.0, 0.125, 1, 24, 18),
    ("whole set, N=4", -0.75, 0.0, 0.125, 3, 24, 18),
    ("whole set, N=8", -0.75, 0.0, 0.125, 7, 24, 18),
    ("whole set, N=16", -0.75, 0.0, 0.125, 15, 24, 18),
    ("whole set, N=32", -0.75, 0.0, 0.1875, 31, 16, 12),
    ("whole set, N=64", -0.75, 0.0, 0.25, 63, 12, 9),
]
INTERESTING_PLACES = [
    ("seahorse valley, N=64", -0.7453, 0.1127, 0.0015, 63, 12, 8),
    ("elephant valley, N=64", 0.2925, 0.0149, 0.0015, 63, 12, 8),
    ("triple spiral, N=64", -0.0880, 0.6543, 0.002, 63, 12, 8),
    ("period-3 bulb, N=32", -0.1225, 0.7449, 0.03, 31, 12, 8),
    ("mini Mandelbrot, N=128", -1.7685, 0.0, 0.0025, 127, 8, 6),
    ("cardioid cusp, N=128", 0.26, 0.0, 0.004, 127, 8, 6),
]
DEEP_ITERATIONS = [
    ("seahorse boundary, N=256", -0.7436, 0.1318, 0x10000, 255, 6, 4),
    ("seahorse boundary, N=512", -0.7436, 0.1318, 0x10000, 511, 4, 3),
    ("seahorse boundary, N=1024", -0.7436, 0.1318, 0x10000, 1023, 4, 2),
]
GEOMETRY = [
    ("single pixel", -0.5, 0.5, 0.1, 15, 1, 1),
    ("one row, odd width", -0.75, 0.1, 0.1, 15, 17, 1),
    ("one column, odd height", -0.75, 0.0, 0.1, 15, 1, 9),
    ("odd 5 x 3", -0.75, 0.1, 0.2, 15, 5, 3),
    ("max step 2^30 (4.0), wraps", 0.0, 0.0, 1 << 30, 7, 5, 3),
    ("straddles +8/-8 in x and y", 7.95, -7.95, 0.05, 3, 5, 5),
    ("min step 1 across a Q4.24 boundary", 0x00100000, 0x00100000, 1, 15,
     6, 2),
    ("step 1/4 of the Q4.24 LSB", -0.7436, 0.1318, 0x4, 63, 8, 2),
]


# Julia views: (label, cx, cy, step, max_iter, width, height, (jx, jy)).
JULIA = [
    ("Julia c=0 (unit disk), N=16", 0.0, 0.0, 0.25, 15, 16, 12, (0.0, 0.0)),
    ("Julia basilica c=-1, N=32", 0.0, 0.0, 0.15, 31, 24, 12, (-1.0, 0.0)),
    ("Julia rabbit, N=64", 0.0, 0.0, 0.12, 63, 24, 16,
     (-0.123, 0.745)),
    ("Julia dendrite c=i, N=64", 0.0, 0.0, 0.12, 63, 24, 16, (0.0, 1.0)),
    ("Julia c=-0.8+0.156i zoomed, N=128", 0.3, -0.2, 0.004, 127, 8, 6,
     (-0.8, 0.156)),
    # z0 outside the box for most pixels: one-cycle runs, FIFO stalls.
    ("Julia, z0 mostly outside +/-2, N=8", 1.0, -1.0, 0.5, 7, 13, 9,
     (0.285, 0.01)),
    ("Julia, J with low bits (dropped), N=16", 0.0, 0.0, 0.2, 15, 9, 5,
     (0x0F0000FF, -0x0B00000F)),
    ("Julia, wraps at +/-8, N=4", 7.9, -7.9, 0.1, 3, 5, 5, (-0.5, 0.5)),
]


def q(v):
    return v if isinstance(v, int) else q4_28(v)


async def render_view(tt, mon, view):
    """Start one view in a single burst, read it, check pixels and timing.
    An 8th element (jx, jy) renders the Julia set (jx/jy written first)."""
    label, cx, cy, step, max_iter, w, h = view[:7]
    julia = None
    ctrl = CTRL_START
    if len(view) > 7:
        julia = (q(view[7][0]), q(view[7][1]))
        await tt.spi.write(REG_JX, u32(julia[0]), u32(julia[1]))
        ctrl |= CTRL_JULIA
    cx, cy, step = q(cx), q(cy), q(step)
    exp = render(cx, cy, step, max_iter, w, h, julia)
    if mon:
        mon.clear()
    await tt.spi.write(REG_CX, u32(cx), u32(cy), step, max_iter, w, h,
                       ctrl)
    # Fast reader (62.5 MHz SCK, long bursts); idle between bursts when the
    # pixels can be slow. With early exit a pixel can take as little as 16
    # cycles, so the 4-entry FIFO may fill and hold the frame back; the
    # monitor then checks run lengths exactly and start edges as bounds.
    fast = Spi(tt, half_ns=8)
    got = []
    period_ns = pixel_period(max_iter) * CLK_NS
    while len(got) < len(exp):
        px = [p for p in await fast.stream(min(32, len(exp) - len(got)))
              if p != 0xFFFF]
        got += px
        if not px and period_ns > 4000:
            await tt.cycles(pixel_period(max_iter) // 3)
    tt.dut._log.info("%s: %d x %d, N=%d\n%s", label, w, h, max_iter + 1,
                     ascii_view(got, w, max_iter))
    assert got == exp, f"{label}: pixels differ at " + str(
        [i for i, (g, e) in enumerate(zip(got, exp)) if g != e][:20])
    for _ in range(20):
        if not (await tt.spi.status())[0]:
            break
    assert (await tt.spi.status())[0] == 0, f"{label}: still busy"
    if mon:
        mon.check_frame(frame_points(cx, cy, step, w, h), w, h, max_iter,
                        julia=julia)


async def run_views(dut, views):
    tt = TT(dut)
    await tt.start(spi_mode=True)
    mon = RtlMonitor(tt) if RTL else None
    for view in views:
        await render_view(tt, mon, view)
    if mon:
        mon.stop()


# @cocotb.test(skip=not RTL)  # Disabled.
async def views_00_core_protocol(dut):
    """RTL, tb.test_core: exact run length, last/done, held results,
    start ignored while busy, max_iteration changed during a run."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    core_busy, core_done = dut.core_busy, dut.core_done

    async def run(cx, cy, max_iter, change=None, extra_start_at=None,
                  fast=False, z0=(0, 0)):
        """One core run; change = (cycle after start, new max_iteration).
        Returns (count, escaped, done edge - start edge). fast: only wait
        for done (no per-cycle checks). z0: start value, held only in the
        start cycle (garbage afterwards)."""
        await FallingEdge(dut.clk)
        dut.core_zx0.value = z0[0]
        dut.core_zy0.value = z0[1]
        dut.core_cx.value = cx
        dut.core_cy.value = cy
        dut.core_max_iteration.value = max_iter
        dut.core_start.value = 1
        await FallingEdge(dut.clk)
        s = tt.cycle  # Start sampled at edge s.
        dut.core_start.value = 0
        dut.core_zx0.value = CORE_MAX  # z0 is only read at start.
        dut.core_zy0.value = CORE_MIN
        assert int(core_busy.value) == 1
        lasts = []
        if fast:
            await core_done.rising_edge
            await FallingEdge(dut.clk)  # Same cycle as the loop's exit.
        else:
            while True:
                i = tt.cycle - s  # Cycle after edge s + i.
                if change and i == change[0]:
                    dut.core_max_iteration.value = change[1]
                if extra_start_at is not None:
                    dut.core_start.value = int(i == extra_start_at)
                await ReadOnly()
                if not int(core_busy.value):
                    break
                if int(dut.core_last.value):
                    lasts.append(i)
                assert not int(core_done.value)
                await FallingEdge(dut.clk)
        d = tt.cycle - s  # Busy fell and done rose after edge s + d.
        if not fast:
            assert lasts == [d - 1], f"last at {lasts}, run ended at {d}"
        assert int(core_done.value) == 1 and not int(core_busy.value)
        count = int(dut.core_iteration_count.value)
        esc = int(dut.core_escaped.value)
        await FallingEdge(dut.clk)
        dut.core_start.value = 0
        await ReadOnly()
        assert int(core_done.value) == 0, "done must pulse for one cycle"
        await tt.cycles(25)  # Results held while idle.
        assert int(dut.core_iteration_count.value) == count
        assert int(dut.core_escaped.value) == esc
        return count, esc, d

    # Run length: exactly the model's (early exit), for escaping and
    # non-escaping points. Coordinates are Q4.24: CORE_TWO is 2.0, the
    # escape bound.
    for cx, cy, mi in ((0, 0, 0), (0, 0, 1), (0, 0, 15),
                       (-3000 << 12, 0, 15),
                       (core_input(q4_28(-0.7453)),
                        core_input(q4_28(0.1127)), 63),
                       (CORE_MAX, CORE_MAX, 7), (CORE_MIN, CORE_MIN, 7),
                       (CORE_TWO, 0, 3), (CORE_TWO + 1, 0, 3),
                       (0, -CORE_TWO - 1, 3)):
        count, esc, d = await run(cx, cy, mi)
        assert (count, bool(esc), d) == core_run(cx, cy, mi), \
            f"({cx}, {cy}) N={mi + 1}: {count}/{esc}/{d} cycles, model " \
            f"{core_run(cx, cy, mi)}"
    # Early exit in iteration 1: y out ends at the y load (15 cycles), x out
    # (y inside) at the x load (30 cycles); bounded runs take all N.
    assert (await run(0, -CORE_TWO - 1, 3))[::2] == (1, Y_CYCLES)
    assert (await run(CORE_TWO + 1, 0, 3))[::2] == (1, ITER_CYCLES)
    assert (await run(0, 0, 3))[::2] == (4, core_cycles(3))

    # A start pulse while busy is ignored.
    assert (await run(0, 0, 3, extra_start_at=20))[2] == core_cycles(3)

    # max_iteration lowered during a run: the run ends after the first
    # iteration whose number exceeds it, checked at the iteration's last
    # cycle (cycle C * k - 1 after the start edge for iteration k, C =
    # ITER_CYCLES).
    C = ITER_CYCLES
    for at, new, exp_iters in ((5, 3, 4), (C * 10, 3, 11),
                               (C * 10 - 1, 3, 10), (C * 10 - 2, 3, 10),
                               (C * 9, 9, 10), (C * 9 - 1, 8, 9)):
        count, esc, d = await run(0, 0, 1023, change=(at, new))
        assert (count, esc, d) == (exp_iters, 0, C * exp_iters), \
            f"change to {new} at cycle {at}: {count} iters, {d} cycles"
    # Raised during a run: runs to the new N.
    count, esc, d = await run(0, 0, 3, change=(30, 7))
    assert (count, esc, d) == (8, 0, C * 8)

    # A coarse grid around the set at N = 16 (every 0.25), and random
    # points with all 24 fraction bits set at N = 64, against the model
    # (result and run length).
    step = 1 << (28 - CORE_SHIFT - 2)  # 0.25 in Q4.24.
    pts = [(x * step, y * step, 15) for x in range(-10, 5)
           for y in range(-8, 9)]
    rng = random.Random(24)
    pts += [(rng.randrange(-9 << 22, 3 << 22), rng.randrange(-6 << 22, 6 << 22),
             63) for _ in range(48)]
    for x, y, mi in pts:
        count, esc, d = await run(x, y, mi, fast=True)
        assert (count, bool(esc), d) == core_run(x, y, mi), (x, y, mi)
    dut._log.info("core grid + random: %d points ok", len(pts))

    # Julia start values z0. Inside the box (|zx0|, |zy0| <= 2.0, exactly
    # 2.0 included) they iterate like any point; outside it the run is one
    # busy cycle (last in it), escaped with count 1, whatever c and N are.
    for z0 in ((CORE_TWO, CORE_TWO), (-CORE_TWO, -CORE_TWO),
               (CORE_TWO, 0), (0, -CORE_TWO)):
        for cx, cy, mi in ((0, 0, 7), (-1 << 24, 0, 15), (0, 0, 0)):
            r = await run(cx, cy, mi, z0=z0)
            assert (r[0], bool(r[1]), r[2]) == core_run(cx, cy, mi, *z0)
            assert r[2] > 1, f"z0 {z0} is inside the box"
    for z0 in ((CORE_TWO + 1, 0), (0, CORE_TWO + 1), (-CORE_TWO - 1, 0),
               (0, -CORE_TWO - 1), (CORE_MAX, CORE_MAX),
               (CORE_MIN, CORE_MIN), (CORE_MIN, 0), (5, CORE_MAX)):
        for mi in (0, 1023):
            assert await run(0, 0, mi, z0=z0) == (1, 1, 1), z0
    # Random Julia points (z0 and c), against the model.
    jpts = [((rng.randrange(-9 << 22, 9 << 22),
              rng.randrange(-9 << 22, 9 << 22)),
             rng.randrange(-6 << 22, 3 << 22),
             rng.randrange(-5 << 22, 5 << 22), 63) for _ in range(64)]
    for z0, x, y, mi in jpts:
        count, esc, d = await run(x, y, mi, fast=True, z0=z0)
        assert (count, bool(esc), d) == core_run(x, y, mi, *z0), \
            (z0, x, y, mi)
    dut._log.info("core Julia z0: %d random points ok", len(jpts))


# @cocotb.test()  # Disabled.
async def views_01_iteration_levels(dut):
    """The whole set at N = 1, 2, 4, 8, 16, 32, 64."""
    await run_views(dut, ITERATION_LEVELS)


# @cocotb.test()  # Disabled.
async def views_02_interesting_places(dut):
    """Seahorse and elephant valleys, triple spiral, period-3 bulb, a mini
    Mandelbrot and the cardioid cusp."""
    await run_views(dut, INTERESTING_PLACES)


# @cocotb.test()  # Disabled.
async def views_03_deep_iterations(dut):
    """N = 256, 512 and 1024 on the seahorse valley boundary."""
    await run_views(dut, DEEP_ITERATIONS)


# @cocotb.test()  # Disabled.
async def views_04_geometry_edge_cases(dut):
    """1 x 1, single row/column, odd sizes (width/2 rounds down), the
    maximum step, frames wrapping across +/-8, the minimum step across a
    Q4.24 truncation boundary, sub-LSB steps."""
    await run_views(dut, GEOMETRY)


# @cocotb.test()  # Disabled.
async def views_05_julia(dut):
    """Julia sets: c = 0, basilica, rabbit, dendrite, a zoomed view, z0
    mostly outside the box (one-cycle pixels), jx/jy low bits, wrap."""
    await run_views(dut, JULIA)


# @cocotb.test()  # Disabled.
async def views_06_julia_changes(dut):
    """A jx/jy write or a change of the fractal during a frame stops it and
    drops the running pixel (it read the old c for part of its run): the
    stream is exactly a prefix of the old frame. Then Mandelbrot and Julia
    frames of the same view alternate with ctrl bit 1 alone."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    view = ("Julia rabbit", -0.1, 0.1, 0.05, 255, 6, 4, (-0.123, 0.745))
    _, cx, cy, step, mi, w, h, j = view
    cx, cy, step = q(cx), q(cy), q(step)
    j = (q(j[0]), q(j[1]))
    exp = render(cx, cy, step, mi, w, h, j)
    for change in ("jx", "jy", "mandelbrot"):
        await tt.spi.write(REG_JX, u32(j[0]), u32(j[1]))
        await tt.spi.write(REG_CX, u32(cx), u32(cy), step, mi, w, h,
                           CTRL_START | CTRL_JULIA)
        got = await tt.spi.collect(3)
        if change == "jx":
            await tt.spi.write(REG_JX, u32(q4_28(0.3)))
        elif change == "jy":
            await tt.spi.write(REG_JX + 1, u32(q4_28(-0.3)))
        else:
            await tt.spi.write(REG_CTRL, 0)  # Stop, Mandelbrot.
        await tt.cycles(3 * pixel_period(mi))
        got += [p for p in await tt.spi.stream(24) if p != 0xFFFF]
        assert got == exp[:len(got)] and len(got) < len(exp), \
            f"{change}: {got} vs {exp}"
        assert (await tt.spi.status())[0] == 0
        dut._log.info("%s change after %d pixels ok", change, len(got))

    for julia in (False, True, False, True):
        await tt.spi.write(REG_JX, u32(j[0]), u32(j[1]))
        await tt.spi.write(REG_CTRL, CTRL_START |
                           (CTRL_JULIA if julia else 0))
        assert await tt.spi.julia() == int(julia)
        got = await tt.spi.collect(w * h)
        assert got == render(cx, cy, step, mi, w, h, j if julia else None)
