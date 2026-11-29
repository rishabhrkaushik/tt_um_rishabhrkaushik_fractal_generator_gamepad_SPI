# SPDX-License-Identifier: Apache-2.0
"""Test 1: SPI register interface and pixel stream, including edge cases.

Written from src/spi_slave.v and the register map in src/tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v.
Every check is exact: register values against mandel_model.Regs, pixels
against the bit-exact model, and (RTL) hand-off latency in clock cycles.
"""

import random

import cocotb
from cocotb.triggers import ReadOnly

from mandel_model import (CTRL_JULIA, CTRL_START, MAX_ITER_RESET, REG_CTRL,
                          REG_CX, REG_CY, REG_HEIGHT, REG_ITER, REG_JX,
                          REG_JY, REG_STEP, REG_STREAM, REG_WIDTH,
                          STEP_RESET, Regs, q4_28, render, u32)
from tt_drivers import RTL, RtlMonitor, Spi, TT

RESET_REGS = [0, 0, STEP_RESET, MAX_ITER_RESET, 800, 480]
# A small frame used by the frame/stream tests: 4 x 3 pixels near the
# seahorse valley, N = 32, chosen so that 11 of the 12 values differ (a
# lost, repeated or reordered pixel changes the stream).
SMALL = dict(cx=q4_28(-0.71), cy=q4_28(0.31), step=q4_28(0.01), max_iter=31,
             width=4, height=3)


def status_value(regs, spi_mode=True, busy=0, fifo=0):
    return (fifo << 8) | (int(regs.julia) << 2) | (int(spi_mode) << 1) | busy


async def check_all_regs(tt, regs, spi_mode=True, busy=0, fifo=0):
    """Burst-read registers 0..6, then 8..15 and 0 (10..15 read as ctrl,
    the address wraps after 15), and compare with the model."""
    status = status_value(regs, spi_mode, busy, fifo)
    got = await tt.spi.read(REG_CX, 7) + await tt.spi.read(REG_JX, 9)
    addrs = list(range(7)) + list(range(8, 16)) + [0]
    exp = [regs.read(a) if a < 6 or a in (REG_JX, REG_JY) else status
           for a in addrs]
    assert got == exp, "registers " + ", ".join(
        f"{a}: {g:#x}/{e:#x}" for a, g, e in zip(addrs, got, exp)
        if g != e)


async def setup_frame(tt, cx, cy, step, max_iter, width, height):
    """Write all view registers in one burst; returns the model."""
    await tt.spi.write(REG_CX, u32(cx), u32(cy), step, max_iter, width,
                       height)
    r = Regs()
    r.cx, r.cy, r.step, r.max_iter, r.width, r.height = \
        cx, cy, step, max_iter, width, height
    return r


async def wait_fifo(tt, count, max_polls=200):
    """Poll the status register until the stream FIFO holds `count`."""
    for _ in range(max_polls):
        busy, mode, fifo = await tt.spi.status()
        if fifo == count:
            return busy
    raise AssertionError(f"FIFO never reached {count} (last {fifo})")


async def wait_idle(tt, max_polls=400):
    for _ in range(max_polls):
        busy, _, fifo = await tt.spi.status()
        if not busy:
            return fifo
    raise AssertionError("frame never finished")


# @cocotb.test()  # Disabled.
async def spi_01_reset_values_and_pins(dut):
    """Reset values of every register, idle stream, pin directions."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    tt.check_static_outputs()
    assert tt.irq_n == 1, "FRAME_IRQ_N must be high after reset"

    assert await tt.spi.read(REG_CX, 7) == RESET_REGS + [0b10]
    for addr, v in enumerate(RESET_REGS + [0b10]):
        assert await tt.spi.read1(addr) == v, f"register {addr}"
    # Julia constant 0, Mandelbrot mode; 10..15 read as ctrl.
    assert await tt.spi.read(REG_JX, 8) == [0, 0] + [0b10] * 6
    await check_all_regs(tt, Regs())
    assert await tt.spi.stream(6) == [0xFFFF] * 6, "idle stream"

    await tt.set_mode(False)
    assert await tt.spi.status() == (0, 0, 0)
    assert await tt.spi.read(REG_CX, 6) == RESET_REGS
    assert await tt.spi.stream(2) == [0xFFFF] * 2


# @cocotb.test()  # Disabled.
async def spi_02_register_write_read(dut):
    """Every register: patterns, walking ones/zeros, clamps, width masks."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    regs = Regs()

    async def wr(addr, v):
        await tt.spi.write(addr, v)
        regs.spi_write(addr, v)
        got = await tt.spi.read1(addr)
        assert got == regs.read(addr), \
            f"reg {addr} wrote {v:#010x}: read {got:#x}, " \
            f"expected {regs.read(addr):#x}"

    patterns = [0, 0xFFFFFFFF, 0x80000000, 0x7FFFFFFF, 0xA5A5A5A5,
                0x5A5A5A5A, 0x00000001, 0xFFFFFFFE]
    walking = [1 << i for i in range(32)] + \
        [0xFFFFFFFF ^ (1 << i) for i in range(32)]
    for addr in (REG_CX, REG_CY):
        for v in patterns + walking:
            await wr(addr, v)
        await check_all_regs(tt, regs)

    # Step: clamped to 1 .. 2^30 (0 and negative store 1).
    for v in [0, 1, 2, 0x147000, 0x3FFFFFFF, 0x40000000, 0x40000001,
              0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0xC0000000,
              0x147001] + walking:
        await wr(REG_STEP, v)
    await check_all_regs(tt, regs)

    # max_iter: bits 9:0 only, every value valid.
    for v in [0, 1, 0x3FF, 0x400, 0x401, 0xFFFFFFFF, 0x155, 0x2AA,
              0xFFFFFC00] + walking:
        await wr(REG_ITER, v)
    await check_all_regs(tt, regs)

    # width/height: bits 10:0, 0 stores 1.
    for addr in (REG_WIDTH, REG_HEIGHT):
        for v in [0, 1, 2, 2047, 2048, 2049, 0xFFFFFFFF, 0x12345678,
                  0xFFFFF800, 1920, 1080] + walking:
            await wr(addr, v)
    await check_all_regs(tt, regs)

    # jx/jy: bits 31:4 stored (Q4.24), bits 3:0 read as 0.
    for addr in (REG_JX, REG_JY):
        for v in patterns + walking:
            await wr(addr, v)
        await check_all_regs(tt, regs)

    # ctrl bit 1 sets the fractal (status bit 2) on every ctrl write, with
    # or without a start; other bits are ignored.
    for v in (CTRL_JULIA, 0, 0xFFFFFFFE, 0xFFFFFFFC, CTRL_JULIA, 0x5,
              0xFFFFFFFF, 0x1):
        await tt.spi.write(REG_CTRL, v)
        regs.spi_write(REG_CTRL, v)
        assert await tt.spi.julia() == int(regs.julia), f"ctrl {v:#x}"
        if v & CTRL_START:  # Started: stop again, keeping the fractal.
            await tt.spi.write(REG_CTRL, v & ~CTRL_START)
        await check_all_regs(tt, regs)

    # Writes to the read-only and unused addresses change nothing.
    await tt.spi.write(REG_STREAM, 0xFFFFFFFF)
    for addr in range(10, 16):
        await tt.spi.write(addr, 0xFFFFFFFF)
    await tt.spi.write(REG_CTRL, 0)
    await check_all_regs(tt, regs)


# @cocotb.test()  # Disabled.
async def spi_03_bursts(dut):
    """Write/read bursts, auto-increment, the 6 -> 7 stream crossing."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    regs = Regs()

    vals = [0x11223344, 0x55667788, 0x00ABCDEF, 0x2AA, 0x123, 0x0F0]
    await tt.spi.write(REG_CX, *vals)
    for a, v in enumerate(vals):
        regs.spi_write(a, v)
    await check_all_regs(tt, regs)

    # Bursts starting part way: 2..5, then 4, 5, 6 (ctrl 0), 7, 7, 7.
    await tt.spi.write(REG_STEP, 0x8000, 7, 640, 360)
    for a, v in zip(range(2, 6), [0x8000, 7, 640, 360]):
        regs.spi_write(a, v)
    await tt.spi.write(REG_WIDTH, 33, 22, 0, 0xFFFFFFFF, 0xFFFFFFFF, 1)
    regs.spi_write(REG_WIDTH, 33)
    regs.spi_write(REG_HEIGHT, 22)
    await check_all_regs(tt, regs)

    # A burst starting at 7 never leaves 7: nothing is written.
    await tt.spi.write(REG_STREAM, 1, 2, 3, 4, 5, 6, 7, 8)
    await check_all_regs(tt, regs)

    # Read bursts from every start address; past 6 they continue as stream
    # reads (no pixels: 0xFFFF filler) and never wrap back to 0.
    for start in range(8):
        n = 10 - start
        got = await tt.spi.read(start, n)
        exp = [regs.read(a) if a < 6 else 0b10 if a == 6 else 0xFFFFFFFF
               for a in range(start, start + n)]
        assert got == exp, f"read burst from {start}: " \
            f"{[hex(g) for g in got]} != {[hex(e) for e in exp]}"

    # A write burst from 8 writes jx, jy, ignores 10..15 and wraps to 0.
    await tt.spi.write(REG_JX, 0x12345678, 0x9ABCDEF0, *range(6), 0x777)
    regs.spi_write(REG_JX, 0x12345678)
    regs.spi_write(REG_JY, 0x9ABCDEF0)
    regs.spi_write(REG_CX, 0x777)
    await check_all_regs(tt, regs)

    # One-transaction frame setup: burst 0..6 ending with ctrl = 1.
    f = SMALL
    await tt.spi.write(REG_CX, u32(f["cx"]), u32(f["cy"]), f["step"],
                       f["max_iter"], f["width"], f["height"], 1)
    assert (await tt.spi.status())[0] == 1, "burst ctrl write must start"
    px = await tt.spi.collect(12)
    assert px == render(**f)
    assert await wait_idle(tt) == 0


# @cocotb.test()  # Disabled.
async def spi_04_framing_edge_cases(dut):
    """Aborted transactions, garbage command bits, SCK while CS_N high."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    regs = Regs()

    # Command bits 6:4 are don't-care, for writes and reads (bit 3 is the
    # high address bit).
    for extra in (0x10, 0x40, 0x70):
        v = random.getrandbits(32)
        await tt.spi.write(REG_CX, v, cmd_extra=extra)
        regs.spi_write(REG_CX, v)
        assert await tt.spi.read1(REG_CX, cmd_extra=extra) == v
    await check_all_regs(tt, regs)

    # Empty transaction, command only, aborted command byte.
    await tt.spi.xfer([], nbits=0)
    await tt.spi.xfer([REG_CY])                        # Write, no data.
    await tt.spi.xfer([0x80 | REG_CY])                 # Read, no dummy.
    await tt.spi.xfer([0x80 | REG_CY, 0])              # Read, dummy only.
    for nbits in range(1, 8):
        await tt.spi.xfer([REG_CY], nbits=nbits)
    await check_all_regs(tt, regs)

    # A write aborted anywhere in its 4 data bytes changes nothing, and the
    # next complete write uses only its own bytes.
    for nbits in (9, 16, 24, 31, 32, 39):
        await tt.spi.xfer([REG_CY, 0xDE, 0xAD, 0xBE, 0xEF], nbits=nbits)
        await check_all_regs(tt, regs)
    await tt.spi.write(REG_CY, 0x01020304)
    regs.spi_write(REG_CY, 0x01020304)
    await check_all_regs(tt, regs)

    # Burst whose second register is incomplete: only the first is written.
    await tt.spi.xfer([REG_STEP, 0, 0, 0x10, 0, 0, 0, 0x99], nbits=8 + 32 + 24)
    regs.spi_write(REG_STEP, 0x1000)
    await check_all_regs(tt, regs)

    # Reads aborted part way, then a normal read.
    for nbits in (12, 20, 33, 47):
        await tt.spi.xfer([0x80 | REG_STEP, 0, 0, 0, 0, 0], nbits=nbits)
        assert await tt.spi.read1(REG_STEP) == 0x1000

    # SCK and MOSI toggling while CS_N is high do nothing.
    for i in range(40):
        tt.set_uio_bit(1, i & 1)
        tt.set_uio_bit(3, (i >> 1) & 1)
        await tt.cycles(1)
    tt.set_uio_bit(3, 0)
    await check_all_regs(tt, regs)


# @cocotb.test()  # Disabled.
async def spi_05_modes_and_speeds(dut):
    """SPI mode 0 and 3, slow and RP2040-max (62.5 MHz) SCK at several
    phases to the 50 MHz clock, and 100 MHz (the stated limit)."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    regs = Regs()
    f = SMALL
    expected = render(**f)

    for mode in (0, 3):
        for half, phases in ((500, [0]), (20, [0]), (8, [0, 3, 5, 7, 11]),
                             (5, [0, 2, 4, 7])):
            for phase in phases:
                tt.spi = Spi(tt, half_ns=half, mode=mode)
                tag = f"mode {mode}, SCK {1000 / (2 * half):.1f} MHz, " \
                    f"phase {phase} ns"
                v = random.getrandbits(32)
                await tt.spi.write(REG_CX, v, phase_ns=phase)
                regs.spi_write(REG_CX, v)
                got = await tt.spi.read(REG_CX, 7, phase_ns=phase)
                exp = [regs.read(a) for a in range(6)] + [0b10]
                assert got == exp, f"{tag}: {got} != {exp}"
                # Stream at this speed: a whole frame read back exactly.
                tt.spi = Spi(tt)
                regs = await setup_frame(tt, **f)
                await tt.spi.start_frame()
                tt.spi = Spi(tt, half_ns=half, mode=mode)
                px = []
                while len(px) < 12:
                    px += [p for p in await tt.spi.stream(5, phase_ns=phase)
                           if p != 0xFFFF]
                assert px == expected, f"{tag}: stream {px}"
                dut._log.info("%s ok", tag)
    tt.spi = Spi(tt)


# @cocotb.test()  # Disabled.
async def spi_06_gamepad_mode_ignores_writes(dut):
    """In gamepad mode writes (and ctrl starts) are ignored, reads work;
    registers survive mode changes."""
    tt = TT(dut)
    await tt.start(spi_mode=False)
    regs = Regs()
    await tt.spi.write(REG_CX, 1, 2, 3, 4, 5, 6, 1 | CTRL_JULIA)
    await tt.spi.write(REG_JX, 0x100, 0x200)
    await check_all_regs(tt, regs, spi_mode=False)
    assert await tt.spi.stream(3) == [0xFFFF] * 3

    await tt.set_mode(True)
    await tt.spi.write(REG_CX, 0x1234, 0x5678, 0x9ABC, 0x55, 77, 66)
    for a, v in enumerate([0x1234, 0x5678, 0x9ABC, 0x55, 77, 66]):
        regs.spi_write(a, v)
    await check_all_regs(tt, regs)
    await tt.set_mode(False)
    await check_all_regs(tt, regs, spi_mode=False)
    await tt.spi.write(REG_ITER, 0)
    await tt.spi.write(REG_CTRL, 1)
    await check_all_regs(tt, regs, spi_mode=False)
    await tt.set_mode(True)
    await check_all_regs(tt, regs)


# @cocotb.test(skip=not RTL)  # Disabled.
async def spi_07_handoff_cycle_timing(dut):
    """RTL: with SCK edges on falling clk edges, a write lands on the third
    rising clk edge after the last SCK rising edge (2-flop synchronizer +
    edge detect), and a register write stops a frame on the same edge."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    top = dut.user_project
    names = {REG_CX: "cx_q4_28", REG_CY: "cy_q4_28", REG_STEP: "step",
             REG_ITER: "max_iter", REG_WIDTH: "width", REG_HEIGHT: "height"}
    for addr, name in names.items():
        sig = getattr(top, name)
        changes = []

        async def watch(s=sig):
            await s.value_change
            await ReadOnly()
            changes.append(tt.cycle)

        task = cocotb.start_soon(watch())
        await tt.spi.write(addr, 0x155)
        c = tt.spi.last_rise_cycle
        await tt.cycles(4)
        task.cancel()
        assert changes == [c + 3], \
            f"{name} changed at {[x - c for x in changes]} edges after SCK"

    # Frame start and stop on the same third edge.
    await setup_frame(tt, **SMALL)
    mon = RtlMonitor(tt)
    irq = []

    async def watch_irq():
        while True:
            await top.frame_irq_n.value_change
            await ReadOnly()
            irq.append((tt.cycle, int(top.frame_irq_n.value)))

    irq_task = cocotb.start_soon(watch_irq())
    await tt.spi.start_frame()
    c = tt.spi.last_rise_cycle
    assert mon.frame_starts == [c + 2], mon.frame_starts  # Sampled at c + 3.
    await tt.cycles(40)
    await tt.spi.write(REG_HEIGHT, 3)  # Same value: still stops the frame.
    await tt.cycles(5)
    assert int(top.state.value) == 0, "frame must stop"
    # FRAME_IRQ_N falls on the edge that samples the start, and stays low
    # until the pixel running at the stop has been computed and read: it
    # rises on the edge after the pop request lands (last SCK edge + 3).
    await wait_fifo(tt, 1)
    await tt.cycles(10)
    assert irq == [(c + 3, 0)], (c, irq)
    assert (await tt.spi.stream(1))[0] != 0xFFFF
    c3 = tt.spi.last_rise_cycle
    await tt.cycles(10)
    irq_task.cancel()
    assert irq == [(c + 3, 0), (c3 + 4, 1)], (c, c3, irq)
    mon.stop()


# @cocotb.test()  # Disabled.
async def spi_08_ctrl_start_stop_restart(dut):
    """ctrl start/stop, every parameter write stops a frame, restarts drop
    the running pixel and clear the stream, a full FIFO stalls the frame."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    f = SMALL
    regs = await setup_frame(tt, **f)
    expected = render(**f)
    mon = RtlMonitor(tt) if RTL else None

    # Start: busy and FRAME_IRQ_N low at once; frame read back exactly;
    # busy then 0 and, with the stream read empty, FRAME_IRQ_N high again.
    assert tt.irq_n == 1
    await tt.spi.start_frame()
    await tt.cycles(4)
    assert tt.irq_n == 0, "FRAME_IRQ_N must fall on a ctrl start"
    assert (await tt.spi.status())[0] == 1
    assert await tt.spi.collect(12) == expected
    assert await wait_idle(tt) == 0
    await tt.cycles(2)
    assert tt.irq_n == 1, "FRAME_IRQ_N must rise when the frame finishes"
    assert await tt.spi.stream(3) == [0xFFFF] * 3

    # FIFO full: 4 pixels, frame still busy (stalled), nothing lost.
    await tt.spi.start_frame()
    assert await wait_fifo(tt, 4) == 1, "a full FIFO must stall the frame"
    await tt.cycles(3000)  # 5 pixel periods: no progress.
    assert await tt.spi.status() == (1, 1, 4)
    assert tt.irq_n == 0
    got = await tt.spi.stream(2)
    assert got == expected[:2]
    assert await wait_fifo(tt, 4) == 1
    got += await tt.spi.collect(10)
    assert got == expected
    assert await wait_idle(tt) == 0

    # Stop (ctrl 0) and every parameter write stop a running frame. The
    # pixel already running still finishes and is streamed; then nothing.
    # A change of the Julia constant or the fractal ("julia": ctrl with
    # bit 1 = 1, no start) drops the running pixel instead.
    for addr in (None, REG_CX, REG_CY, REG_STEP, REG_ITER, REG_WIDTH,
                 REG_HEIGHT, REG_JX, REG_JY, "julia"):
        await setup_frame(tt, **f)
        await tt.spi.start_frame()
        got = await tt.spi.collect(2)
        if mon:
            mon.clear()
        if addr is None:
            await tt.spi.stop_frame()
        elif addr == "julia":
            await tt.spi.write(REG_CTRL, CTRL_JULIA)
        else:
            await tt.spi.write(addr, regs.read(addr))  # Same value.
        await wait_idle(tt)
        fifo = (await tt.spi.status())[2]
        assert tt.irq_n == (0 if fifo else 1), \
            f"stop via {addr}: FRAME_IRQ_N with {fifo} pixels unread"
        rest = [p for p in await tt.spi.stream(12) if p != 0xFFFF]
        assert tt.irq_n == 1, f"FRAME_IRQ_N must rise after stop via {addr}"

        await tt.cycles(3000)
        assert await tt.spi.stream(4) == [0xFFFF] * 4, "frame kept going"
        got += rest
        assert got == expected[:len(got)], f"addr {addr}: {got}"
        assert len(got) < 12, f"addr {addr}: frame not stopped"
        if mon:
            # Exactly the pixels started before the stop were streamed.
            assert len(mon.core_runs) <= 1
        dut._log.info("stop via %s after %d pixels", addr, len(got))
        if addr == "julia":
            await tt.spi.stop_frame()  # Back to Mandelbrot.
            regs.spi_write(REG_CTRL, 0)

    # Restart while a pixel runs, with unread pixels in the FIFO and a
    # half-read (taken) pixel: the stream restarts at pixel 0.
    for hold in (0, 2, 4):
        await setup_frame(tt, **f)
        await tt.spi.start_frame()
        if hold:
            await wait_fifo(tt, hold)
        await tt.spi.stream(1, nbits=8)  # High byte only: pixel taken.
        await tt.cycles(200)
        await tt.spi.start_frame()
        assert await tt.spi.collect(12) == expected, f"restart, {hold} held"
        assert await wait_idle(tt) == 0

    # Restart with new parameters in the same burst as ctrl.
    f2 = dict(f, cx=q4_28(-0.72), width=3, height=2)  # 6 distinct values.
    await tt.spi.start_frame()
    await tt.cycles(500)
    await tt.spi.write(REG_CX, u32(f2["cx"]), u32(f2["cy"]), f2["step"],
                       f2["max_iter"], f2["width"], f2["height"], 1)
    assert await tt.spi.collect(6) == render(**f2)
    assert await wait_idle(tt) == 0
    if mon:
        mon.stop()


# @cocotb.test()  # Disabled.
async def spi_09_stream_edge_cases(dut):
    """Partial pixels are resent, complete ones never; filler while the
    FIFO is empty; pixels arriving mid-read; long bursts; burst from 6."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    f = SMALL
    await setup_frame(tt, **f)
    expected = render(**f)
    dut._log.info("expected stream %s", expected)
    assert len(set(expected)) >= 10, "test frame must have distinct pixels"

    await tt.spi.start_frame()
    await wait_fifo(tt, 4)
    got = []
    got += await tt.spi.stream(1)                          # pixel 0
    # CS_N raised inside pixel 1 (high byte part / all / low byte part):
    # pixel 1 is sent again every time.
    for nbits in (1, 7, 8, 9, 15):
        assert await tt.spi.stream(1, nbits=nbits) == []
    # A pixel is confirmed once its 16th bit is clocked, even if CS_N rises
    # right after (the pop request is made on that last SCK edge).
    got += await tt.spi.stream(1)                          # pixel 1
    got += await tt.spi.stream(2, nbits=16 + 12)           # pixel 2, part 3
    got += await tt.spi.stream(1)                          # pixel 3
    assert got == expected[:4], got

    # More slots than pixels: filler after the last ready pixel, and pixels
    # that arrive during the read continue without loss or duplication.
    seq = []
    while len([p for p in seq if p != 0xFFFF]) < 8:
        seq += await tt.spi.stream(40)
    assert 0xFFFF in seq, "expected filler while waiting for pixels"
    got += [p for p in seq if p != 0xFFFF]
    assert got == expected, got
    assert await wait_idle(tt) == 0

    # Read burst from 6: status, then the stream with no dummy byte.
    await tt.spi.start_frame()
    await wait_fifo(tt, 4)
    words = await tt.spi.read(REG_CTRL, 3)
    assert words[0] & 0xF03 == (4 << 8) | 0b11, hex(words[0])
    assert words[1:] == [(expected[0] << 16) | expected[1],
                         (expected[2] << 16) | expected[3]]
    assert await tt.spi.collect(8) == expected[4:]

    # Edge pixel values: escape at iteration 1 reads 1, never-escaping
    # pixels read 0, also at N = 1024 (0x3FF): 1 x 2 frame.
    await setup_frame(tt, cx=q4_28(2.5), cy=0, step=q4_28(2.5),
                      max_iter=0x3FF, width=2, height=1)
    await tt.spi.start_frame()
    assert await tt.spi.collect(2, gap_ns=100_000) == [0, 1]
