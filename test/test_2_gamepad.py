# SPDX-License-Identifier: Apache-2.0
"""Test 2: gamepad Pmod receiver and every gamepad control.

Written from src/gamepad_pmod.v and the press rules in src/tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v.
Register effects are read back over SPI (reads work in gamepad mode) and
compared with mandel_model.Regs; (RTL) the decoded buttons are checked on
the testbench's second receiver, and press effects at exact clock cycles.
"""

import random

import cocotb
from cocotb.triggers import ReadOnly

from mandel_model import (PAD_BITS, PAD_ORDER, REG_CX, REG_CY, REG_ITER,
                          REG_JX, REG_STEP, STEP_MAX, STEP_RESET, Regs,
                          frame_points, pad_report, q4_28, render, u32)
from tt_drivers import RTL, CLK_NS, RtlMonitor, TT

ALL = 0xFFF


async def check_regs(tt, regs, busy=None):
    """Registers 0..5, jx/jy and the status mode bits against the model."""
    got = await tt.spi.read(REG_CX, 7)
    exp = [regs.read(a) for a in range(6)]
    assert got[:6] == exp, "registers " + ", ".join(
        f"{a}: {g:#x}/{e:#x}" for a, (g, e) in enumerate(zip(got, exp))
        if g != e)
    assert (got[6] >> 1) & 1 == 0, "must be in gamepad mode"
    assert (got[6] >> 2) & 1 == int(regs.julia), \
        f"julia {(got[6] >> 2) & 1}, expected {int(regs.julia)}"
    j = await tt.spi.read(REG_JX, 2)
    assert j == [u32(regs.jx), u32(regs.jy)], \
        f"jx/jy {[hex(v) for v in j]}, expected {regs.jx:#x}/{regs.jy:#x}"
    if busy is not None:
        assert got[6] & 1 == busy, f"busy {got[6] & 1}, expected {busy}"


def decoded(dut):
    """Buttons of the testbench's receiver as a 12-bit report value."""
    v = 0
    for name in PAD_ORDER:
        v = (v << 1) | int(getattr(dut, f"pad_{name}").value)
    return v


async def spi_set(tt, regs, addr, value):
    """Set a register over SPI (switching to SPI mode and back)."""
    await tt.set_mode(True)
    await tt.spi.write(addr, value)
    regs.spi_write(addr, value)
    await tt.set_mode(False)


async def report(tt, regs, bits, check=True):
    """Send a report, apply the 0 -> 1 changes to the model, check."""
    if bits == ALL:  # Absent controller: reads as no buttons.
        pressed = set()
    else:
        pressed = {b for b in PAD_ORDER if (bits >> PAD_BITS[b]) & 1
                   and not (tt.pad.held >> PAD_BITS[b]) & 1}
    await tt.pad.report(bits)
    if bits == ALL:
        tt.pad.held = 0
    starts = regs.press(pressed)
    if check:
        await check_regs(tt, regs)
    return starts


# @cocotb.test(skip=not RTL)  # Disabled.
async def pad_01_receiver_decode(dut):
    """RTL: every button alone, absent/present, 12- and 24-bit reports,
    partial reports, outputs change only on latch, 100 kHz Pmod clock."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    assert int(dut.pad_is_present.value) == 0 and decoded(dut) == 0

    async def send(bits, nbits=12, expect=None):
        before = decoded(dut)
        await tt.pad.shift(bits, nbits)
        await tt.cycles(4)
        assert decoded(dut) == before, "outputs changed before the latch"
        await tt.pad.latch()
        await tt.cycles(4)
        exp = bits & ALL if expect is None else expect
        present = exp != ALL
        assert int(dut.pad_is_present.value) == present
        assert decoded(dut) == (exp if present else 0), \
            f"report {bits:#05x}: decoded {decoded(dut):#05x}"

    for name in PAD_ORDER:
        await send(1 << PAD_BITS[name])
        assert int(getattr(dut, f"pad_{name}").value) == 1, name
    await send(0)
    await send(ALL)  # Absent: everything reads 0.
    for v in (0x555, 0xAAA, 0xFFE, 0x7FF, 0x001, 0x800):
        await send(v)
    # Two controller ports: only the last 12 bits (controller 1) count.
    for c1, c2 in ((0x123, 0xFFF), (0x000, 0xFFF), (0xABC, 0x555)):
        await send((c2 << 12) | c1, 24, expect=c1)
    # Fewer than 12 bits: the shift register keeps its older bits.
    await send(0xABC)
    shift = 0xABC
    for nbits in (1, 5, 11):
        bits = random.getrandbits(nbits)
        shift = ((shift << nbits) | bits) & ALL
        await send(bits, nbits, expect=shift)
    # Latch twice without new bits: same report.
    await tt.pad.latch()
    await tt.cycles(4)
    assert decoded(dut) == shift
    # Real Pmod timing: 100 kHz clock (5 us half period).
    tt.pad.half_ns = 5000
    await send(0x5A5)
    tt.pad.half_ns = 3 * CLK_NS
    # Slowest allowed edge rate: every Pmod level lasts 2 clocks.
    tt.pad.half_ns = 2 * CLK_NS
    await send(0x3C3)
    await send(0x0F0)
    tt.pad.half_ns = 3 * CLK_NS


# @cocotb.test()  # Disabled.
async def pad_02_dpad_moves(dut):
    """Each D-pad press moves the centre one step; holding acts once;
    opposite presses cancel; diagonals; wrap-around at +/-8; absent pad."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()
    await check_regs(tt, regs)

    for b in ("right", "left", "up", "down"):
        await report(tt, regs, pad_report(b))
        await report(tt, regs, pad_report(b))  # Still held: no move.
        await report(tt, regs, 0)
    # Repeated presses.
    for b, n in (("right", 5), ("up", 3), ("left", 9), ("down", 1)):
        for _ in range(n):
            await report(tt, regs, pad_report(b), check=False)
            await report(tt, regs, 0, check=False)
        await check_regs(tt, regs)
    # Opposites in one report cancel; diagonals move both axes.
    for combo in (("up", "down"), ("left", "right"),
                  ("up", "down", "left", "right"), ("up", "right"),
                  ("down", "left"), ("up", "left"), ("down", "right"),
                  ("up", "down", "right")):
        await report(tt, regs, pad_report(*combo))
        await report(tt, regs, 0)
    # A second button joining a held one acts alone.
    await report(tt, regs, pad_report("up"))
    await report(tt, regs, pad_report("up", "right"))
    await report(tt, regs, 0)
    # Absent controller (all ones) is a release, not up+down+...
    await report(tt, regs, pad_report("left"))
    await report(tt, regs, ALL)
    await report(tt, regs, pad_report("left"))
    await report(tt, regs, 0)

    # Wrap-around: the plane is modulo 16 (Q4.28 two's complement).
    await spi_set(tt, regs, REG_STEP, 0x01000000)        # 1/16
    await spi_set(tt, regs, REG_CX, 0x7F800000)          # 7.97
    await spi_set(tt, regs, REG_CY, 0x80400000)          # -7.98
    await report(tt, regs, pad_report("right", "down"))  # -> -8.0, +7.95
    await report(tt, regs, 0)
    assert regs.cx < 0 and regs.cy > 0, "model must have wrapped"
    await report(tt, regs, pad_report("left", "up"))     # back
    await report(tt, regs, 0)
    assert (u32(regs.cx), u32(regs.cy)) == (0x7F800000, 0x80400000)


# @cocotb.test()  # Disabled.
async def pad_03_zoom_step(dut):
    """X halves and B doubles the step within 1 .. 2^30: the full range
    from reset and back, exact 12 halvings, odd steps, cancel, limits."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()

    # 12 halvings from reset are exact (327 * 2^12) and return exactly.
    for _ in range(12):
        await report(tt, regs, pad_report("x"), check=False)
        await report(tt, regs, 0, check=False)
    await check_regs(tt, regs)
    assert regs.step == 327
    for _ in range(12):
        await report(tt, regs, pad_report("b"), check=False)
        await report(tt, regs, 0, check=False)
    await check_regs(tt, regs)
    assert regs.step == STEP_RESET

    # Down to the minimum (1), presses beyond it do nothing.
    for _ in range(24):
        await report(tt, regs, pad_report("x"), check=False)
        await report(tt, regs, 0)
    assert regs.step == 1
    # Up to the maximum (2^30), presses beyond it do nothing.
    for _ in range(32):
        await report(tt, regs, pad_report("b"), check=False)
        await report(tt, regs, 0)
    assert regs.step == STEP_MAX

    # X and B together cancel; a held X does not repeat.
    await report(tt, regs, pad_report("x", "b"))
    await report(tt, regs, 0)
    await report(tt, regs, pad_report("x"))
    await report(tt, regs, pad_report("x"))
    await report(tt, regs, pad_report("x", "b"))  # B joins: doubles.
    await report(tt, regs, 0)

    # Odd steps (only reachable over SPI) halve rounding down.
    await spi_set(tt, regs, REG_STEP, 0x147001)
    await report(tt, regs, pad_report("x"))
    await report(tt, regs, 0)
    assert regs.step == 0xA3800
    await spi_set(tt, regs, REG_STEP, 3)
    await report(tt, regs, pad_report("x"))
    await report(tt, regs, 0)
    assert regs.step == 1
    # A step just below 2^30 with bit 30 clear doubles past 2^30 (the
    # press only checks bit 30), then cannot double again.
    await spi_set(tt, regs, REG_STEP, 0x3FFFFFFF)
    for _ in range(2):
        await report(tt, regs, pad_report("b"))
        await report(tt, regs, 0)
    dut._log.info("step after B from 0x3FFFFFFF: %#x", regs.step)

    # Moves in the same report as a zoom use the old step.
    await spi_set(tt, regs, REG_STEP, 0x100000)
    for combo in (("x", "right"), ("x", "up"), ("b", "left"),
                  ("b", "down"), ("x", "up", "left")):
        await report(tt, regs, pad_report(*combo))
        await report(tt, regs, 0)


# @cocotb.test()  # Disabled.
async def pad_04_iterations(dut):
    """A doubles N and Y halves it within 1 .. 1024 (max_iter = N - 1);
    odd N cannot halve; non-power-of-two N from SPI; cancel; hold."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()

    for _ in range(8):  # 16 -> 1024, then stuck.
        await report(tt, regs, pad_report("a"))
        await report(tt, regs, 0)
    assert regs.max_iter == 1023
    for _ in range(12):  # 1024 -> 1, then stuck.
        await report(tt, regs, pad_report("y"))
        await report(tt, regs, 0)
    assert regs.max_iter == 0
    await report(tt, regs, pad_report("a", "y"))  # Cancel.
    await report(tt, regs, 0)
    await report(tt, regs, pad_report("a"))
    await report(tt, regs, pad_report("a"))       # Held: once.
    await report(tt, regs, 0)
    assert regs.max_iter == 1

    # N = 5 (max_iter 4): Y cannot halve an odd N, A doubles to 10.
    await spi_set(tt, regs, REG_ITER, 4)
    await report(tt, regs, pad_report("y"))
    await report(tt, regs, 0)
    assert regs.max_iter == 4
    await report(tt, regs, pad_report("a"))
    await report(tt, regs, 0)
    assert regs.max_iter == 9
    # N = 601 (bit 9 set): A cannot double.
    await spi_set(tt, regs, REG_ITER, 600)
    await report(tt, regs, pad_report("a"))
    await report(tt, regs, 0)
    assert regs.max_iter == 600
    await report(tt, regs, pad_report("y"))
    await report(tt, regs, 0)
    assert regs.max_iter == 600  # N = 601 is odd.


# @cocotb.test()  # Disabled.
async def pad_05_start_and_frame_control(dut):
    """Start renders the view (read over the SPI stream); moves, zooms,
    iteration and Select presses stop it; Start restarts it; Start in the
    same report as a move/zoom/iteration/Select press renders the new view
    (Mandelbrot or Julia); L and R do nothing."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()
    await tt.set_mode(True)
    view = [u32(q4_28(-0.71)), u32(q4_28(0.31)), q4_28(0.01), 31, 4, 3]
    await tt.spi.write(REG_CX, *view)
    for a, v in enumerate(view):
        regs.spi_write(a, v)
    await tt.set_mode(False)
    mon = RtlMonitor(tt) if RTL else None

    async def render_check(expected_regs, timing=True):
        exp = expected_regs.render()
        got = await tt.spi.collect(len(exp))
        assert got == exp, f"frame {got} != {exp}"
        busy = 1
        for _ in range(50):
            busy = (await tt.spi.status())[0]
            if not busy:
                break
        assert not busy
        if mon and timing:
            r = expected_regs
            mon.check_frame(frame_points(r.cx, r.cy, r.step, r.width,
                                         r.height), r.width, r.height,
                            r.max_iter, dut._log, julia=r.julia_c)

    # Start renders the current view.
    if mon:
        mon.clear()
    assert tt.irq_n == 1
    assert await report(tt, regs, pad_report("start"))
    assert tt.irq_n == 0, "FRAME_IRQ_N must fall on a Start press"
    await report(tt, regs, 0, check=False)
    await render_check(regs)
    await tt.cycles(2)
    assert tt.irq_n == 1, "FRAME_IRQ_N must rise when the frame finishes"

    # L, R: no change, no frame.
    for b in ("l", "r"):
        await report(tt, regs, pad_report(b))
        await report(tt, regs, 0, check=False)
        await check_regs(tt, regs, busy=0)
        assert await tt.spi.stream(2) == [0xFFFF] * 2

    # Every view-changing press stops a running frame.
    for b in ("up", "down", "left", "right", "x", "b", "a", "y", "select",
              "select"):
        await report(tt, regs, pad_report("start"), check=False)
        await report(tt, regs, 0, check=False)
        await tt.spi.collect(1)
        await report(tt, regs, pad_report(b), check=False)
        await report(tt, regs, 0)
        for _ in range(20):
            if not (await tt.spi.status())[0]:
                break
        await tt.cycles(3000)
        rest = [p for p in await tt.spi.stream(12) if p != 0xFFFF]
        assert len(rest) <= 4, f"{b}: frame was not stopped"
        await check_regs(tt, regs, busy=0)

    # Start with another press in the same report renders the new view.
    for combo in (("start", "right"), ("start", "up"), ("start", "x"),
                  ("start", "b"), ("start", "a"), ("start", "y"),
                  ("start", "down", "left", "x"), ("start", "select"),
                  ("start", "right", "b"), ("start", "select", "up"),
                  ("start", "select", "left", "down")):
        if mon:
            mon.clear()
        await report(tt, regs, pad_report(*combo))
        await report(tt, regs, 0, check=False)
        await render_check(regs)
        dut._log.info("%s ok", "+".join(combo))

    # Start during a frame restarts it (stream from pixel 0).
    await report(tt, regs, pad_report("start"), check=False)
    await report(tt, regs, 0, check=False)
    await tt.spi.collect(2)
    if mon:
        mon.clear()
    await report(tt, regs, pad_report("start"), check=False)
    await report(tt, regs, 0, check=False)
    await render_check(regs, timing=False)


# @cocotb.test()  # Disabled.
async def pad_06_ignored_in_spi_mode(dut):
    """In SPI mode presses do nothing, but the press detector still sees
    the held buttons: a button held across the switch back does not act."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    regs = Regs()
    for b in PAD_ORDER:
        await tt.pad.report(pad_report(b))
        await tt.pad.report(0)
    await tt.pad.report(pad_report(*PAD_ORDER[:8]))
    got = await tt.spi.read(REG_CX, 7)
    assert got == [regs.read(a) for a in range(6)] + [0b10], got
    # Hold right through the mode change: no move until pressed again.
    await tt.pad.report(pad_report("right"))
    await tt.set_mode(False)
    await report(tt, regs, pad_report("right"))
    await report(tt, regs, 0)
    await report(tt, regs, pad_report("right"))
    await report(tt, regs, 0)
    assert regs.cx == STEP_RESET


# @cocotb.test(skip=not RTL)  # Disabled.
async def pad_07_press_cycle_timing(dut):
    """RTL: with pins changing on falling clk edges, a report latched by a
    latch rise in cycle c updates the decoded buttons at edge c + 3; cy and
    max_iter change at edge c + 4; cx and step change and the frame starts
    at edge c + 5 (frame_start is sampled at c + 5)."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    top = dut.user_project
    sigs = {"pad": top.pad_up, "cy": top.cy_q4_28, "cx": top.cx_q4_28,
            "step": top.step, "max_iter": top.max_iter}
    seen = {}

    def watch(name, sig):
        async def run():
            await sig.value_change
            await ReadOnly()
            seen[name] = tt.cycle
        return cocotb.start_soon(run())

    mon = RtlMonitor(tt)
    tasks = [watch(n, s) for n, s in sigs.items()]
    c = await tt.pad.report(pad_report("up", "right", "x", "a", "start"))
    for t in tasks:
        t.cancel()
    rel = {k: v - c for k, v in seen.items()}
    assert rel == {"pad": 3, "cy": 4, "max_iter": 4, "cx": 5, "step": 5}, rel
    assert [f - c for f in mon.frame_starts] == [4], mon.frame_starts
    # Moves used the old step (cx/cy moved by the reset step).
    assert top.cx_q4_28.value.to_signed() == STEP_RESET
    assert top.cy_q4_28.value.to_signed() == STEP_RESET
    assert int(top.step.value) == STEP_RESET >> 1
    # The frame renders the new step and max_iter from its first pixel.
    await tt.cycles(800)
    assert mon.core_runs and all(r[3] == 31 for r in mon.core_runs)
    mon.stop()


# @cocotb.test()  # Disabled.
async def pad_08_julia_select(dut):
    """Select toggles Julia mode (status bit 2). Entering it copies the
    frame centre, after the moves of the same report, to jx/jy (Q4.24:
    bits 3:0 dropped); leaving it keeps jx/jy and the view. Holding Select
    acts once. Moves, zoom and iterations work in Julia mode, Start renders
    the Julia set (pixels and, on RTL, timing; also with pixels whose z0 is
    outside the escape box), and Select pressed during a Julia frame drops
    the running pixel. RTL: the toggle and jx/jy change at edge c + 5, with
    the cx move, for a latch rise in cycle c."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()
    mon = RtlMonitor(tt) if RTL else None

    # Centre with low bits set, so the Q4.28 -> Q4.24 drop shows.
    await spi_set(tt, regs, REG_CX, u32(q4_28(-0.7453) | 0xF))
    await spi_set(tt, regs, REG_CY, u32(q4_28(0.1127) | 0x5))
    await check_regs(tt, regs)

    # Enter (with a held repeat), leave, enter with a diagonal move.
    await report(tt, regs, pad_report("select"))
    assert regs.julia and regs.jx == regs.cx & ~0xF
    await report(tt, regs, pad_report("select"))  # Held: no change.
    await report(tt, regs, 0)
    await report(tt, regs, pad_report("right", "up"))  # View moves, J stays.
    await report(tt, regs, 0)
    assert regs.jx != regs.cx & ~0xF
    await report(tt, regs, pad_report("select"))  # Leave: J kept.
    await report(tt, regs, 0)
    assert not regs.julia
    await report(tt, regs, pad_report("select", "left", "down"))
    await report(tt, regs, 0)
    assert regs.julia and (regs.jx, regs.jy) == (regs.cx & ~0xF,
                                                 regs.cy & ~0xF)

    # RTL: toggle timing (leave, then enter with a cx move).
    if RTL:
        top = dut.user_project
        for buttons in (("select",), ("select", "right")):
            seen = {}

            def watch(name, sig):
                async def run():
                    await sig.value_change
                    await ReadOnly()
                    seen[name] = tt.cycle
                return cocotb.start_soon(run())

            sigs = {"julia": top.julia, "cx": top.cx_q4_28}
            if regs.julia is False:
                sigs["jx"] = top.jx
            tasks = [watch(n, s) for n, s in sigs.items()]
            c = await tt.pad.report(pad_report(*buttons))  # Latch cycle.
            regs.press(set(buttons))  # After a release: all are presses.
            await report(tt, regs, 0)
            for t in tasks:
                t.cancel()
            rel = {k: v - c for k, v in seen.items()}
            exp = {"julia": 5} if len(buttons) == 1 else \
                {"julia": 5, "cx": 5, "jx": 5}
            assert rel == exp, rel
        assert regs.julia

    # Render Julia frames: the reset-style view around 0 (many z0 outside
    # the box: one-cycle pixels, FIFO stalls), then zoomed in with N = 64.
    async def render_check(timing=True):
        exp = regs.render()
        if mon:
            mon.clear()
        await report(tt, regs, pad_report("start"), check=False)
        await report(tt, regs, 0, check=False)
        got = await tt.spi.collect(len(exp))
        assert got == exp, f"frame {got} != {exp}"
        for _ in range(50):
            if not (await tt.spi.status())[0]:
                break
        if mon and timing:
            mon.check_frame(frame_points(regs.cx, regs.cy, regs.step,
                                         regs.width, regs.height),
                            regs.width, regs.height, regs.max_iter,
                            dut._log, julia=regs.julia_c)
        return got

    await spi_set(tt, regs, REG_CX, 0)
    await spi_set(tt, regs, REG_CY, 0)
    await spi_set(tt, regs, REG_STEP, q4_28(0.4))
    await spi_set(tt, regs, 4, 13)  # width
    await spi_set(tt, regs, 5, 7)   # height
    got = await render_check()
    assert 1 in got and 0 in got, f"want escaping and bounded: {got}"
    for b in ("a", "a", "x", "x", "x"):  # N = 64, step 0.05
        await report(tt, regs, pad_report(b))
        await report(tt, regs, 0)
    await render_check()

    # Select during a Julia frame stops it and drops the running pixel:
    # the stream is a prefix of the frame, then nothing.
    exp = regs.render()
    await report(tt, regs, pad_report("start"), check=False)
    await report(tt, regs, 0, check=False)
    got = await tt.spi.collect(2)
    await report(tt, regs, pad_report("select"))
    await report(tt, regs, 0)
    await tt.cycles(4000)
    got += [p for p in await tt.spi.stream(16) if p != 0xFFFF]
    assert got == exp[:len(got)] and len(got) < len(exp), got
    assert not regs.julia
    await render_check()  # Mandelbrot again, same view.
    if mon:
        mon.stop()
