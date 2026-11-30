# SPDX-License-Identifier: Apache-2.0
"""Chip test suite, tests 1-10 (test bench: ../tb.v, the whole chip).

Test 11, the full-size streams, is test_stream/test_stream.py (Verilator).

The tests follow how the chip is used: read the registers, write them,
read them back, SPI edge cases, switch to gamepad mode, every button, gamepad
edge cases, a Mandelbrot frame, a Julia frame, core and stream edge cases.
Each test resets the chip, so any of them can also run on its own:

    make TB=chip                                      # tests 1-10, in order
    make TB=chip COCOTB_TEST_FILTER=test_06           # one test

Every step is logged as "[clk N | +M]": N is tb.clock_count (rising clock
edges since time 0, also in the waveform), M the clocks since the test
started. The wiki pages ("Simulation Testing") list them with the signals
to look at. Checks: register values against mandel_model.Regs, pixels
against the bit-exact model, and on RTL also exact clock cycles (register
writes, button presses, every pixel's start, coordinates, run length) and
FRAME_IRQ_N on every cycle (tt_drivers.TT).
"""

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer
from cocotb.utils import get_sim_time

from mandel_model import (CTRL_JULIA, CTRL_START, PAD_BITS, PAD_ORDER,
                          REG_CTRL, REG_CX, REG_CY, REG_HEIGHT, REG_ITER,
                          REG_JX, REG_JY, REG_STEP, REG_STREAM, REG_WIDTH,
                          Regs, ascii_view, frame_points, pad_report,
                          pan_steps, pixel_period, press_cycles, q4_28,
                          render, s32, u32)
from tt_drivers import CLK_NS, MODE, MOSI, RTL, SCK, RtlMonitor, Spi, TT

NAMES = {0: "cx", 1: "cy", 2: "step", 3: "max_iter", 4: "width",
         5: "height", 6: "ctrl", 7: "stream", 8: "jx", 9: "jy"}
NAMES.update({a: "reserved" for a in range(10, 16)})
VIEW_REGS = [REG_CX, REG_CY, REG_STEP, REG_ITER, REG_WIDTH, REG_HEIGHT,
             REG_JX, REG_JY]
# Internal register that each SPI write changes (RTL checks).
INTERNAL = {REG_CX: "cx_q4_28", REG_CY: "cy_q4_28", REG_STEP: "step",
            REG_ITER: "max_iter", REG_WIDTH: "width", REG_HEIGHT: "height",
            REG_CTRL: "julia", REG_JX: "jx", REG_JY: "jy"}

# Test 2/3 configuration: the seahorse valley (12 x 8 pixels, step 0.0015,
# 64 iterations), the Douady rabbit Julia constant, ctrl = Julia mode
# without a start. Every value differs from its reset value.
SEAHORSE = dict(cx=q4_28(-0.7453), cy=q4_28(0.1127), step=q4_28(0.0015),
                max_iter=63, width=12, height=8)
RABBIT = (q4_28(-0.123), q4_28(0.745))
CONFIG = [(REG_CX, u32(SEAHORSE["cx"])), (REG_CY, u32(SEAHORSE["cy"])),
          (REG_STEP, SEAHORSE["step"]), (REG_ITER, SEAHORSE["max_iter"]),
          (REG_WIDTH, SEAHORSE["width"]), (REG_HEIGHT, SEAHORSE["height"]),
          (REG_JX, u32(RABBIT[0])), (REG_JY, u32(RABBIT[1])),
          (REG_CTRL, CTRL_JULIA)]
# Gamepad tests 5-7: the whole set, 12 x 8, step 0.25, 16 iterations.
PAD_VIEW = dict(cx=q4_28(-0.75), cy=0, step=q4_28(0.25), max_iter=15,
                width=12, height=8)
# Test 10: a 4 x 3 frame with 11 different values (a lost, repeated or
# reordered pixel changes the stream).
SMALL = dict(cx=q4_28(-0.71), cy=q4_28(0.31), step=q4_28(0.01), max_iter=31,
             width=4, height=3)
# A point that escapes in iteration 1024 exactly: the largest pixel, 0x400.
P1024 = (-0x0BFAF000, 0x00CAACCD)  # -0.748764038 + 0.049481202i


# ---------------------------------------------------------------------------
# Logging: every step with its clock number
# ---------------------------------------------------------------------------

class Story:
    def __init__(self, dut, name):
        self.dut = dut
        self.name = name
        self.start = int(dut.clock_count.value)
        self.log(f"=== {name} starts at clock {self.start} "
                 f"({get_sim_time('ns'):.0f} ns)")

    def log(self, msg):
        self.dut._log.info("%s", msg)

    def step(self, msg):
        c = int(self.dut.clock_count.value)
        self.log(f"[clk {c} | +{c - self.start}] {msg}")

    def end(self):
        c = int(self.dut.clock_count.value)
        self.log(f"=== {self.name} ends at clock {c} "
                 f"({c - self.start} clocks, {get_sim_time('ns'):.0f} ns)")


def story_test(**kw):
    """@cocotb.test() whose function also gets a Story: fn(dut, st)."""
    def deco(fn):
        async def wrapper(dut):
            st = Story(dut, fn.__name__)
            try:
                await fn(dut, st)
            finally:
                st.end()
        wrapper.__name__ = fn.__name__
        wrapper.__qualname__ = fn.__qualname__
        wrapper.__doc__ = fn.__doc__
        return cocotb.test(**kw)(wrapper)
    return deco


# ---------------------------------------------------------------------------
# Register helpers
# ---------------------------------------------------------------------------

def status_word(regs, spi_mode=True, busy=0, fifo=0):
    return (fifo << 8) | (int(regs.julia) << 2) | (int(spi_mode) << 1) | busy


def expected_read(regs, addr, spi_mode=True, busy=0, fifo=0):
    """What a 4-byte read of addr returns while no pixel is ready."""
    if addr in VIEW_REGS:
        return regs.read(addr)
    if addr == REG_STREAM:
        return 0xFFFFFFFF  # Two 0xFFFF filler words.
    return status_word(regs, spi_mode, busy, fifo)  # ctrl and 10..15.


async def read_each(tt, st, regs, addrs=range(16), spi_mode=True, **kw):
    """Read each address in its own transaction and compare."""
    for a in addrs:
        exp = expected_read(regs, a, spi_mode, **kw)
        st.step(f"read {a} ({NAMES[a]}): expect {exp:#010x}")
        got = await tt.spi.read1(a)
        assert got == exp, \
            f"read {a} ({NAMES[a]}): {got:#010x}, expected {exp:#010x}"


async def write_checked(tt, st, regs, addr, value):
    """SPI write; on RTL also check the internal register and that it
    changed on the 3rd rising clk edge after the last SCK edge (2-flop
    synchronizer + edge detect)."""
    st.step(f"write {addr} ({NAMES[addr]}) = {u32(value):#010x}")
    sig = getattr(tt.dut.user_project, INTERNAL[addr]) if RTL else None
    changes = []

    async def watch():
        await sig.value_change
        await ReadOnly()
        changes.append(tt.cycle)

    task = cocotb.start_soon(watch()) if RTL else None
    await tt.spi.write(addr, value)
    regs.spi_write(addr, value)
    if not RTL:
        return
    await tt.cycles(4)
    task.cancel()
    exp = (int(regs.julia) if addr == REG_CTRL else
           regs.read(addr) >> 4 if addr in (REG_JX, REG_JY) else
           regs.read(addr))
    assert int(sig.value) == exp, \
        f"{INTERNAL[addr]} = {int(sig.value):#x}, expected {exp:#x}"
    c = tt.spi.last_rise_cycle
    assert changes == [c + 3], \
        f"{INTERNAL[addr]} changed at {changes}, expected [{c + 3}]"
    st.step(f"  {INTERNAL[addr]} = {exp:#x} at clock {c + 3} "
            f"(last SCK edge at clock {c})")


async def write_config(tt, st, regs):
    for addr, value in CONFIG:
        await write_checked(tt, st, regs, addr, value)


async def set_mode(tt, st, spi_mode):
    """ui_in[7]; on RTL check spi_mode follows 2 clk edges later."""
    await FallingEdge(tt.dut.clk)
    c0 = tt.cycle
    st.step(f"ui_in[7] = {int(spi_mode)} ({'SPI' if spi_mode else 'gamepad'}"
            " mode)")
    tt.set_ui_bit(MODE, spi_mode)
    if RTL:
        for _ in range(2):
            await RisingEdge(tt.dut.clk)
        await ReadOnly()
        assert int(tt.dut.user_project.spi_mode.value) == int(spi_mode)
        assert tt.cycle == c0 + 2
        st.step(f"  spi_mode = {int(spi_mode)} at clock {c0 + 2}")
    await tt.cycles(2)
    await FallingEdge(tt.dut.clk)


async def wait_status(tt, cond, what, polls=400):
    for _ in range(polls):
        s = await tt.spi.status()
        if cond(*s):
            return s
    raise AssertionError(f"timed out waiting for {what} (last {s})")


# ---------------------------------------------------------------------------
# Gamepad helper: what the chip sees and what it should do
# ---------------------------------------------------------------------------

class Pad:
    """Sends reports and keeps the model in step: the buttons held (a press
    is a 0 -> 1 change), the receiver's shift register (for short reports),
    and whether presses act (gamepad mode only)."""

    def __init__(self, tt, st, regs):
        self.tt, self.st, self.regs = tt, st, regs
        self.held = set()
        self.shift = 0xFFF  # The receiver resets to all ones (no pad).
        self.spi_mode = False
        self.starts = 0

    def _latched(self, bits):
        bits &= 0xFFF
        self.shift = bits
        now = set() if bits == 0xFFF else \
            {b for b in PAD_ORDER if bits >> PAD_BITS[b] & 1}
        newly = now - self.held
        self.held = now
        if newly and not self.spi_mode and self.regs.press(newly):
            self.starts += 1
        return newly

    async def report(self, *buttons, bits=None, controller2=None, settle=8):
        """One report with these buttons held; returns the clock the latch
        rose at."""
        bits = pad_report(*buttons) if bits is None else bits
        what = ("+".join(buttons) if buttons else
                "no buttons (release)" if bits == 0 else f"{bits:#05x}")
        if controller2 is not None:
            what += f" (controller 2: {controller2:#05x})"
        self.st.step(f"gamepad report: {what}")
        rise = await self.tt.pad.report(bits, controller2=controller2,
                                        settle=settle)
        self._latched(bits)
        return rise

    async def short_report(self, bits, nbits, settle=8):
        """Only nbits clock pulses before the latch."""
        self.st.step(f"gamepad: short report, {nbits} bits {bits:#x}")
        await self.tt.pad.shift(bits, nbits)
        rise = await self.tt.pad.latch()
        await self.tt.cycles(settle)
        latched = ((self.shift << nbits) | (bits & ((1 << nbits) - 1))) \
            & 0xFFF
        self._latched(latched)
        return rise, latched

    async def press(self, *buttons):
        """Press (report with the buttons) and release (empty report)."""
        await self.report(*buttons)
        await self.report()


async def check_regs(tt, st, regs, addrs=VIEW_REGS, spi_mode=False):
    """Read back some registers, one transaction each, plus the status
    word: its Julia and SPI-mode bits (busy and the FIFO level depend on
    whether a frame is running)."""
    for a in addrs:
        got = await tt.spi.read1(a)
        assert got == regs.read(a), \
            f"{NAMES[a]} = {got:#010x}, expected {regs.read(a):#010x}"
    status = await tt.spi.read1(REG_CTRL)
    assert status & 0x6 == status_word(regs, spi_mode) & 0x6, \
        f"status {status:#x}: Julia/SPI-mode bits"
    st.step("  read back: " + ", ".join(
        f"{NAMES[a]} {regs.read(a):#x}" for a in addrs) +
        f", status {status:#x}")


def decoded_sig(tt, button):
    """RTL: the chip's decoded button (L/R: tb's second receiver)."""
    if button in ("l", "r"):
        return getattr(tt.dut, f"pad_{button}")
    return getattr(tt.dut.user_project, f"pad_{button}")


def decoded(tt, button):
    return int(decoded_sig(tt, button).value)


# RTL: the register each button changes and when, in rising clk edges after
# the edge before the latch rise (pins change on falling edges): the
# receiver latches the report at +3 (2-flop synchronizer + edge detect),
# up/down and A/Y act in the press cycle (+4), the others one cycle later
# (+5), so one adder serves cx and cy.
PRESS_EFFECT = {"up": ("cy_q4_28", 4), "down": ("cy_q4_28", 4),
                "right": ("cx_q4_28", 5), "left": ("cx_q4_28", 5),
                "x": ("step", 5), "b": ("step", 5), "a": ("max_iter", 4),
                "y": ("max_iter", 4), "select": ("julia", 5),
                "start": ("state", 5)}


def watch_first_change(tt, sig):
    """Start recording the clock of sig's next change; returns (task, list)."""
    seen = []

    async def watch():
        await sig.value_change
        await ReadOnly()
        seen.append(tt.cycle)

    return cocotb.start_soon(watch()), seen


def watch_changes(tt, sig):
    """Record (clock, unsigned value) of every change of sig until the
    task is cancelled; returns (task, list)."""
    seen = []

    async def watch():
        while True:
            await sig.value_change
            await ReadOnly()
            seen.append((tt.cycle, int(sig.value)))

    return cocotb.start_soon(watch()), seen


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def flipped_ascii(pixels, width, max_iter):
    """ASCII view with the top row (highest cy) first."""
    return "\n".join(reversed(ascii_view(pixels, width, max_iter)
                              .split("\n")))


async def stream_pixels(tt, n, max_iter, slots=32):
    """Read the stream with a fast reader (62.5 MHz SCK) until n pixels
    arrived; sleep between empty reads when pixels are slow."""
    fast = Spi(tt, half_ns=8)
    got = []
    period = pixel_period(max_iter)
    while len(got) < n:
        px = [p for p in await fast.stream(min(slots, n - len(got)))
              if p != 0xFFFF]
        got += px
        if not px and period > 200:
            await tt.cycles(period // 3)
    return got


async def wait_idle(tt, regs, spi_mode=True):
    busy, mode, fifo = await wait_status(tt, lambda b, m, f: not b, "idle")
    assert (busy, mode, fifo) == (0, int(spi_mode), 0), (busy, mode, fifo)


async def render_frame(tt, st, mon, label, cx, cy, step, max_iter, width,
                       height, julia=None):
    """Set up a frame and start it in one SPI burst (registers 0..5 and
    ctrl; jx/jy first for a Julia set), stream it, compare every pixel with
    the model; RTL: every pixel's start, coordinates, run length and the
    frame end (RtlMonitor). Returns the pixels."""
    exp = render(cx, cy, step, max_iter, width, height, julia)
    ctrl = CTRL_START
    if julia is not None:
        st.step(f"{label}: write jx, jy = {julia[0] / 2**28:+.6f}, "
                f"{julia[1] / 2**28:+.6f}")
        await tt.spi.write(REG_JX, u32(julia[0]), u32(julia[1]))
        ctrl |= CTRL_JULIA
    if mon:
        mon.clear()
    st.step(f"{label}: write registers 0-5 and ctrl = {ctrl} in one burst "
            f"({width} x {height}, N = {max_iter + 1})")
    await tt.spi.write(REG_CX, u32(cx), u32(cy), step, max_iter, width,
                       height, ctrl)
    st.step(f"{label}: frame started, streaming {width * height} pixels")
    got = await stream_pixels(tt, width * height, max_iter)
    st.step(f"{label}: all {len(got)} pixels read")
    st.log(f"{label}:\n{flipped_ascii(got, width, max_iter)}")
    assert got == exp, f"{label}: pixels differ at " + str(
        [i for i, (g, e) in enumerate(zip(got, exp)) if g != e][:20])
    await wait_status(tt, lambda b, m, f: not b, "frame end")
    st.step(f"{label}: frame done, status busy = 0")
    if mon:
        mon.check_frame(frame_points(cx, cy, step, width, height), width,
                        height, max_iter, log=tt.dut._log, julia=julia)
    return got


# ---------------------------------------------------------------------------
# Test 1
# ---------------------------------------------------------------------------

@story_test()
async def test_01_read_all_registers(dut, st):
    """Reset in SPI mode, then read every address 0-15 in its own
    transaction: the reset values of the view registers, ctrl reads the
    status (SPI mode, idle), 7 the stream (0xFFFF filler: no pixel), 8 and
    9 the Julia constant (0), 10-15 the status again."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released (rst_n = 1), SPI mode")
    assert tt.irq_n == 1, "FRAME_IRQ_N must be high after reset"
    tt.check_static_outputs()
    await read_each(tt, st, Regs())


# ---------------------------------------------------------------------------
# Test 2
# ---------------------------------------------------------------------------

@story_test()
async def test_02_write_all_registers(dut, st):
    """Write every writable register, one transaction each: the seahorse
    valley view (12 x 8, N = 64), the Douady rabbit Julia constant, and
    ctrl = Julia mode without a start. MISO stays 0; on RTL each internal
    register changes on the 3rd clk edge after the last SCK edge."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode")
    regs = Regs()
    await write_config(tt, st, regs)
    assert regs.julia


# ---------------------------------------------------------------------------
# Test 3
# ---------------------------------------------------------------------------

@story_test()
async def test_03_readback_registers(dut, st):
    """Write the test 2 values, then read every address back, one by one
    and as bursts: values as written, except jx/jy, whose bits 3:0 are not
    stored; ctrl reads 0x6 (Julia mode, SPI mode)."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode; setup: the test 2 writes")
    regs = Regs()
    for addr, value in CONFIG:
        await tt.spi.write(addr, value)
        regs.spi_write(addr, value)
    assert regs.jx != RABBIT[0] and regs.jx == RABBIT[0] & ~0xF
    await read_each(tt, st, regs)
    st.step("burst read of registers 0-6 in one transaction")
    got = await tt.spi.read(REG_CX, 7)
    assert got == [expected_read(regs, a) for a in range(7)], got
    st.step("burst read of registers 8-9")
    assert await tt.spi.read(REG_JX, 2) == [regs.read(REG_JX),
                                           regs.read(REG_JY)]


# ---------------------------------------------------------------------------
# Test 4
# ---------------------------------------------------------------------------

@story_test()
async def test_04_spi_edge_cases(dut, st):
    """Clamps and masks, ignored writes (read-only and reserved addresses,
    gamepad mode), command bits 6:4, bursts (wrap 15 -> 0, stuck at 7, read
    6 -> 7), aborted transactions, SCK while CS_N is high, SPI mode 3 and
    1 / 62.5 MHz SCK, and a register write stopping a running frame."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode")
    regs = Regs()

    async def wr(addr, value, note):
        st.step(f"write {NAMES[addr]} = {u32(value):#010x} ({note})")
        await tt.spi.write(addr, value)
        regs.spi_write(addr, value)
        got = await tt.spi.read1(addr)
        assert got == regs.read(addr), f"{NAMES[addr]}: {got:#x}"
        st.step(f"  reads {got:#010x}")

    # Clamps and masks.
    await wr(REG_STEP, 0, "0 stores 1")
    await wr(REG_STEP, 0x80000000, "negative stores 1")
    await wr(REG_STEP, 0xFFFFFFFF, "-1 stores 1")
    await wr(REG_STEP, 0xC0000000, "negative, bit 30 set: stores 1")
    await wr(REG_STEP, 0x7FFFFFFF, "above 2^30 stores 2^30")
    await wr(REG_STEP, 0x40000001, "above 2^30 stores 2^30")
    await wr(REG_WIDTH, 0, "0 stores 1")
    await wr(REG_WIDTH, 0x12345678, "only bits 10:0")
    await wr(REG_HEIGHT, 2048, "bits 10:0 are 0: stores 1")
    await wr(REG_HEIGHT, 2047, "largest")
    await wr(REG_ITER, 0xFFFFFFFF, "only bits 9:0")
    await wr(REG_ITER, 0x400, "bits 9:0 are 0: N = 1")
    await wr(REG_JX, 0x1234567F, "bits 3:0 not stored")
    await wr(REG_JY, 0xFFFFFFFF, "bits 3:0 not stored")
    for v, julia in ((0xFFFFFFFE, 1), (0xFFFFFFFC, 0)):
        st.step(f"write ctrl = {v:#x}: only bits 1:0 count (start 0, "
                f"Julia {julia})")
        await tt.spi.write(REG_CTRL, v)
        regs.spi_write(REG_CTRL, v)
        assert await tt.spi.read1(REG_CTRL) == status_word(regs)
    # Ignored writes: stream (read-only) and reserved addresses.
    st.step("write 0xFFFFFFFF to 7 and to 10-15: ignored")
    for a in [REG_STREAM] + list(range(10, 16)):
        await tt.spi.write(a, 0xFFFFFFFF)
    await read_each(tt, st, regs, addrs=list(range(7)) + [8, 9])
    # Command bits 6:4 are ignored.
    st.step("write cx with command 0x70 (bits 6:4 set), read with 0xF0")
    await tt.spi.write(REG_CX, 0x01234567, cmd_extra=0x70)
    regs.spi_write(REG_CX, 0x01234567)
    assert await tt.spi.read1(REG_CX, cmd_extra=0x70) == 0x01234567
    # Bursts.
    st.step("write burst 0-5 in one transaction")
    vals = [0x00100000, 0xFFF00000, 0x00080000, 7, 16, 9]
    await tt.spi.write(REG_CX, *vals)
    for a, v in enumerate(vals):
        regs.spi_write(a, v)
    await read_each(tt, st, regs, addrs=range(6))
    st.step("write burst from 14: 14, 15, then wraps to 0 (cx), 1 (cy)")
    await tt.spi.write(14, 0xAAAAAAAA, 0xBBBBBBBB, 0x00200000, 0x00300000)
    regs.spi_write(REG_CX, 0x00200000)
    regs.spi_write(REG_CY, 0x00300000)
    assert await tt.spi.read(REG_CX, 2) == [0x00200000, 0x00300000]
    st.step("write burst from 6: ctrl, then stuck at 7 (the data meant for "
            "jx/jy is dropped)")
    await tt.spi.write(REG_CTRL, 0, 0x11111110, 0x22222220, 0x33333330)
    regs.spi_write(REG_CTRL, 0)
    await read_each(tt, st, regs, addrs=[REG_JX, REG_JY])
    st.step("read burst from 6: status, then the stream (no dummy byte)")
    assert await tt.spi.read(REG_CTRL, 3) == [status_word(regs),
                                              0xFFFFFFFF, 0xFFFFFFFF]
    # Aborted transactions.
    st.step("aborted: command only, 1-7 bits of a command, write cut after "
            "2 data bytes, read cut after 12 bits")
    await tt.spi.xfer([REG_CY])
    for nbits in range(1, 8):
        await tt.spi.xfer([REG_CY], nbits=nbits)
    await tt.spi.xfer([REG_CY, 0xDE, 0xAD, 0xBE, 0xEF], nbits=8 + 16)
    await tt.spi.xfer([0x80 | REG_CY, 0, 0, 0], nbits=12)
    await read_each(tt, st, regs, addrs=[REG_CX, REG_CY])
    # SCK and MOSI toggling while CS_N is high.
    st.step("SCK and MOSI toggle for 40 cycles with CS_N high: no effect")
    for i in range(40):
        tt.set_uio_bit(MOSI, i & 1)
        tt.set_uio_bit(SCK, (i >> 1) & 1)
        await tt.cycles(1)
    tt.set_uio_bit(SCK, 0)
    tt.set_uio_bit(MOSI, 0)
    await read_each(tt, st, regs, addrs=range(6))
    # SPI mode 3 and SCK speeds.
    for half, mode, label in ((8, 3, "mode 3, 62.5 MHz"),
                              (500, 0, "mode 0, 1 MHz")):
        tt.spi = Spi(tt, half_ns=half, mode=mode)
        st.step(f"{label}: write and read cx")
        await tt.spi.write(REG_CX, 0x0ABCDEF0)
        regs.spi_write(REG_CX, 0x0ABCDEF0)
        assert await tt.spi.read1(REG_CX) == 0x0ABCDEF0
    tt.spi = Spi(tt)
    # Gamepad mode: writes ignored, reads work.
    await set_mode(tt, st, False)
    st.step("gamepad mode: write every register (and ctrl = start): "
            "ignored")
    await tt.spi.write(REG_CX, 1, 2, 3, 4, 5, 6, CTRL_START | CTRL_JULIA)
    await tt.spi.write(REG_JX, 0x100, 0x200)
    await read_each(tt, st, regs, addrs=list(range(7)) + [8, 9],
                    spi_mode=False)
    await set_mode(tt, st, True)
    # A register write stops a running frame (here: the same value).
    st.step("start a 4 x 3 frame, then write height (same value)")
    await tt.spi.write(REG_CX, u32(SMALL["cx"]), u32(SMALL["cy"]),
                       SMALL["step"], SMALL["max_iter"], SMALL["width"],
                       SMALL["height"], CTRL_START)
    for a, v in zip(range(6), [SMALL[k] for k in ("cx", "cy", "step",
                                                   "max_iter", "width",
                                                   "height")]):
        regs.spi_write(a, v)
    assert (await tt.spi.status())[0] == 1
    await tt.spi.write(REG_HEIGHT, SMALL["height"])
    await wait_status(tt, lambda b, m, f: not b, "the frame to stop")
    st.step("  frame stopped (busy 0) before its 12 pixels")
    got = [p for p in await tt.spi.stream(12) if p != 0xFFFF]
    exp = render(**SMALL)
    assert len(got) < 12 and got == exp[:len(got)], got


# ---------------------------------------------------------------------------
# Test 5
# ---------------------------------------------------------------------------

@story_test()
async def test_05_move_to_gamepad_mode(dut, st):
    """Set up a view over SPI, then switch ui_in[7] to gamepad mode: the
    status shows it 2 clk edges later, the registers keep their values,
    SPI writes are ignored, the first report makes the pad present, and a
    press now moves the view."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode; setup: the gamepad view over SPI")
    regs = Regs()
    for addr, key in zip(range(6), ("cx", "cy", "step", "max_iter",
                                    "width", "height")):
        await tt.spi.write(addr, u32(PAD_VIEW[key]))
        regs.spi_write(addr, PAD_VIEW[key])
    await set_mode(tt, st, False)
    st.step("status: SPI mode bit 0, registers unchanged")
    assert await tt.spi.status() == (0, 0, 0)
    await read_each(tt, st, regs, addrs=list(range(6)) + [8, 9],
                    spi_mode=False)
    st.step("SPI write of cx in gamepad mode: ignored")
    await tt.spi.write(REG_CX, 0x12345678)
    assert await tt.spi.read1(REG_CX) == regs.read(REG_CX)
    pad = Pad(tt, st, regs)
    if RTL:
        assert int(dut.user_project.gamepad.is_present.value) == 0
    await pad.report()
    if RTL:
        assert int(dut.user_project.gamepad.is_present.value) == 1
        st.step("  gamepad.is_present = 1 (first report)")
    await pad.press("right")
    await check_regs(tt, st, regs, addrs=[REG_CX])
    assert regs.cx == PAD_VIEW["cx"] + PAD_VIEW["step"]


# ---------------------------------------------------------------------------
# Test 6
# ---------------------------------------------------------------------------

@story_test()
async def test_06_buttons_one_at_a_time(dut, st):
    """Gamepad mode, the 12 x 8 whole-set view: press and release each
    button alone and read the result over SPI. D-pad pans the centre by an
    eighth of the frame (one step at 12 x 8), X/B halve/double the step, A/Y double/halve N, Select toggles
    Julia mode (jx/jy = centre), L/R do nothing, Start renders the frame."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released; setup: the gamepad view over SPI")
    regs = Regs()
    for addr, key in zip(range(6), ("cx", "cy", "step", "max_iter",
                                    "width", "height")):
        await tt.spi.write(addr, u32(PAD_VIEW[key]))
        regs.spi_write(addr, PAD_VIEW[key])
    await set_mode(tt, st, False)
    pad = Pad(tt, st, regs)
    await pad.report()  # Pad present, nothing held.
    plan = [("up", [REG_CY]), ("down", [REG_CY]), ("right", [REG_CX]),
            ("left", [REG_CX]), ("x", [REG_STEP]), ("b", [REG_STEP]),
            ("a", [REG_ITER]), ("y", [REG_ITER]),
            ("select", [REG_JX, REG_JY]), ("select", [REG_JX, REG_JY]),
            ("l", VIEW_REGS), ("r", VIEW_REGS)]
    for button, addrs in plan:
        before = regs.copy()
        if RTL:
            w_dec = watch_first_change(tt, decoded_sig(tt, button))
            if button in PRESS_EFFECT:
                name, lat = PRESS_EFFECT[button]
                w_reg = watch_first_change(tt, getattr(dut.user_project,
                                                       name))
        rise = await pad.report(button)
        if RTL:
            assert decoded(tt, button) == 1, f"{button} not decoded"
            assert w_dec[1] == [rise + 3], (button, rise, w_dec[1])
            msg = f"  latch rose in clock {rise}: pad_{button} = 1 at " \
                  f"clock {rise + 3}"
            if button in PRESS_EFFECT:
                w_reg[0].cancel()
                assert w_reg[1] == [rise + lat], (button, rise, w_reg[1])
                msg += f", {name} changes at clock {rise + lat}"
            st.step(msg)
        await pad.report()
        if RTL:
            assert decoded(tt, button) == 0
        await check_regs(tt, st, regs, addrs=addrs)
        changed = [NAMES[a] for a in VIEW_REGS
                   if regs.read(a) != before.read(a)]
        if button in ("l", "r"):
            assert not changed and regs.julia == before.julia
        else:
            assert changed or regs.julia != before.julia, button
    # Start: the frame renders; FRAME_IRQ_N low until it is read out.
    exp = regs.render()
    if RTL:
        w_state = watch_first_change(tt, dut.user_project.state)
    rise = await pad.report("start")
    if RTL:
        assert w_state[1] == [rise + 5], (rise, w_state[1])
        st.step(f"  latch rose in clock {rise}: pad_start = 1 at clock "
                f"{rise + 3}, frame scan starts (state) at clock {rise + 5}")
    assert tt.irq_n == 0 and (await tt.spi.status())[0] == 1
    st.step("  frame running: status busy = 1, FRAME_IRQ_N = 0")
    await pad.report()
    got = await stream_pixels(tt, len(exp), regs.max_iter)
    st.step(f"  {len(got)} pixels read")
    st.log("frame:\n" + flipped_ascii(got, regs.width, regs.max_iter))
    assert got == exp
    await wait_idle(tt, regs, spi_mode=False)
    await tt.cycles(2)
    assert tt.irq_n == 1
    st.step("  frame done: busy 0, FIFO empty, FRAME_IRQ_N = 1")


# ---------------------------------------------------------------------------
# Test 7
# ---------------------------------------------------------------------------

@story_test()
async def test_07_gamepad_edge_cases(dut, st):
    """Hold (acts once), several buttons in one report (diagonal, opposite
    pairs cancel, move + zoom uses the old step, Start + move renders the
    moved view), a press stopping a frame, the step and N limits, wrap at
    +/-8, an absent pad, 24-bit and short reports, presses in SPI mode;
    pans of an eighth of the frame (one step per cycle, cy then cx, sizes
    below 8, the largest size, a press during a pan, Start + diagonal)."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released; setup: the gamepad view over SPI")
    regs = Regs()
    for addr, key in zip(range(6), ("cx", "cy", "step", "max_iter",
                                    "width", "height")):
        await tt.spi.write(addr, u32(PAD_VIEW[key]))
        regs.spi_write(addr, PAD_VIEW[key])
    await set_mode(tt, st, False)
    pad = Pad(tt, st, regs)
    await pad.report()

    st.step("hold: Up in 4 reports in a row moves once")
    for _ in range(4):
        await pad.report("up")
    await pad.report()
    await check_regs(tt, st, regs, addrs=[REG_CY])
    assert regs.cy == PAD_VIEW["step"]

    st.step("several buttons in one report")
    for combo in (("up", "right"), ("up", "down"), ("left", "right"),
                  ("x", "b"), ("a", "y"), ("right", "x")):
        before = regs.copy()
        await pad.press(*combo)
        await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY, REG_STEP,
                                              REG_ITER])
        if combo in (("up", "down"), ("left", "right"), ("x", "b"),
                     ("a", "y")):
            assert all(regs.read(a) == before.read(a) for a in VIEW_REGS)
    # right + x moved by the old step, then halved it.
    assert regs.step == PAD_VIEW["step"] >> 1

    st.step("Start + Up in one report: renders the moved view")
    await pad.report("start", "up")
    frame = regs.render()
    await pad.report()
    first = await stream_pixels(tt, regs.width, regs.max_iter)
    assert first == frame[:regs.width], "first row of the moved view"
    st.step("Left during the frame: stops it (and moves)")
    await pad.press("left")
    await wait_status(tt, lambda b, m, f: not b, "the frame to stop")
    rest = [p for p in await tt.spi.stream(16) if p != 0xFFFF]
    got = first + rest
    assert got == frame[:len(got)] and len(got) < len(frame), \
        f"{len(got)} pixels after the stop"
    st.step(f"  stopped after {len(got)} of {len(frame)} pixels")
    await check_regs(tt, st, regs, addrs=[REG_CX])

    async def spi_setup(addr, value):
        await set_mode(tt, st, True)
        pad.spi_mode = True
        await tt.spi.write(addr, value)
        regs.spi_write(addr, value)
        await set_mode(tt, st, False)
        pad.spi_mode = False

    st.step("limits")
    for addr, value, button, note in (
            (REG_STEP, 2, "x", "step 2 -> 1"),
            (REG_STEP, 1, "x", "step 1: X does nothing"),
            (REG_STEP, 0x30000000, "b", "bit 30 clear: doubles past 2^30"),
            (REG_STEP, 0x40000000, "b", "bit 30 set: B does nothing"),
            (REG_ITER, 1023, "a", "N = 1024: A does nothing"),
            (REG_ITER, 1023, "y", "N 1024 -> 512"),
            (REG_ITER, 10, "y", "N = 11 is odd: Y does nothing"),
            (REG_ITER, 0, "a", "N 1 -> 2")):
        await spi_setup(addr, value)
        before = regs.read(addr)
        await pad.press(button)
        await check_regs(tt, st, regs, addrs=[addr])
        st.step(f"  {note}: {before:#x} -> {regs.read(addr):#x}")
    assert regs.read(REG_ITER) == 1

    st.step("wrap: Right just below +8 continues from -8")
    await spi_setup(REG_STEP, 0x20)
    await spi_setup(REG_CX, 0x7FFFFFF0)
    await pad.press("right")
    await check_regs(tt, st, regs, addrs=[REG_CX])
    assert regs.read(REG_CX) == 0x80000010

    st.step("absent pad (report 0xFFF): no buttons; acts as a release")
    await pad.report("down")
    before = regs.copy()
    await pad.report(bits=0xFFF)
    if RTL:
        assert int(dut.user_project.gamepad.is_present.value) == 0
    await pad.report("down")
    await pad.report()
    await check_regs(tt, st, regs, addrs=[REG_CY])
    assert regs.cy == before.cy - regs.step

    st.step("24-bit report: only the last 12 bits (controller 1) count")
    before = regs.copy()
    await pad.report(controller2=pad_report("up"))
    await pad.report("up", controller2=pad_report("down", "left"))
    await pad.report()
    await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY])
    assert regs.cy == before.cy + regs.step and regs.cx == before.cx

    st.step("short report: 4 bits land on A, X, L, R (the last 4 bits)")
    before = regs.copy()
    _, latched = await pad.short_report(0b1000, 4)  # A.
    assert latched == pad_report("a")
    await pad.report()
    await check_regs(tt, st, regs, addrs=[REG_ITER])
    assert regs.max_iter == (before.max_iter << 1) | 1

    st.step("SPI mode: presses do nothing; a button held across the switch "
            "back does not act")
    await set_mode(tt, st, True)
    pad.spi_mode = True
    before = regs.copy()
    await pad.press("up")
    await pad.report("down")
    await set_mode(tt, st, False)
    pad.spi_mode = False
    await pad.report("down")  # Still held: not a new press.
    await pad.report()
    await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY])
    assert regs.cy == before.cy
    await pad.press("down")
    await check_regs(tt, st, regs, addrs=[REG_CY])
    assert regs.cy == before.cy - regs.step

    top = dut.user_project

    def expected_changes(before, pressed, edge):
        """Model: (clock, value) of every cy, cx and step change of a
        report whose press cycle ends at clock edge `edge`."""
        ny, cx_first, last = press_cycles(pressed, before.width,
                                          before.height)
        s = before.step
        dy = s if "up" in pressed else -s
        dx = s if "right" in pressed else -s
        nx = pan_steps(before.width) if ("left" in pressed) != \
            ("right" in pressed) else 0
        after = before.copy()
        after.press(pressed)
        return {
            "cy_q4_28": [(edge + k, u32(before.cy + (k + 1) * dy))
                         for k in range(ny)],
            "cx_q4_28": [(edge + cx_first + j, u32(before.cx + (j + 1) * dx))
                         for j in range(nx)],
            "step": ([(edge + last, u32(after.step))]
                     if after.step != before.step else []),
        }, last

    async def timed_press(*buttons):
        """Press and release; RTL: every cy/cx step and the step change in
        the model's cycle. Then read back cx, cy and step."""
        before = regs.copy()
        pressed = set(buttons)
        if RTL:
            w = {n: watch_changes(tt, getattr(top, n))
                 for n in ("cy_q4_28", "cx_q4_28", "step")}
        rise = await pad.report(*buttons)
        exp, last = expected_changes(before, pressed, rise + 4)
        await pad.report()
        await tt.cycles(max(0, rise + 4 + last + 2 - tt.cycle))
        if RTL:
            for n, (task, seen) in w.items():
                task.cancel()
                assert seen == exp[n], f"{n}: {seen} != {exp[n]}"
            ny, cx_first, _ = press_cycles(pressed, before.width,
                                           before.height)
            parts = []
            if exp["cy_q4_28"]:
                parts.append(f"cy steps at clocks {rise + 4}..{rise + 3 + ny}")
            if exp["cx_q4_28"]:
                parts.append(f"cx steps at clocks {rise + 4 + cx_first}.."
                             f"{rise + 4 + last}")
            if exp["step"]:
                parts.append(f"step changes at clock {rise + 4 + last}")
            st.step(f"  latch rose in clock {rise}: " + ", ".join(parts))
        await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY, REG_STEP])

    st.step("pans: 100 x 20 frame, Right/Left pan 100 >> 3 = 12 steps, "
            "Up/Down 20 >> 3 = 2, one step per cycle, cy before cx")
    await spi_setup(REG_WIDTH, 100)
    await spi_setup(REG_HEIGHT, 20)
    step0 = regs.step
    for combo in (("right",), ("down", "left", "x"), ("up", "b")):
        st.step(f"  press {'+'.join(combo)}")
        await timed_press(*combo)
    # Down + Left + X panned with the old step, then halved it; Up + B
    # panned with the half step and doubled it back.
    assert regs.step == step0

    st.step("pans: 7 x 5 frame, sizes below 8: one step each")
    await spi_setup(REG_WIDTH, 7)
    await spi_setup(REG_HEIGHT, 5)
    before = regs.copy()
    await timed_press("up", "right")
    assert (regs.cx, regs.cy) == (s32(before.cx + before.step),
                                  s32(before.cy + before.step))

    st.step("pans: 2047 x 2047 frame, 255 steps; a press arriving during a "
            "pan waits for it")
    await spi_setup(REG_WIDTH, 2047)
    await spi_setup(REG_HEIGHT, 2047)
    before = regs.copy()
    if RTL:
        w = {n: watch_changes(tt, getattr(top, n))
             for n in ("cy_q4_28", "cx_q4_28")}
    rise1 = await pad.report("right")
    _, _, last1 = press_cycles({"right"}, regs.width, regs.height)
    mid = regs.copy()
    rise2 = await pad.report("right", "up")  # Up is new; Right still held.
    st.step(f"  Right latched at clock {rise1} (cx pans until clock "
            f"{rise1 + 4 + last1}), Right + Up latched at clock {rise2}")
    assert rise2 + 3 < rise1 + 4 + last1, "Up arrived after the pan"
    edge2 = rise1 + 4 + last1 + 1  # Up's press cycle: right after the pan.
    _, _, last2 = press_cycles({"up"}, regs.width, regs.height)
    # Up is still held when the pan ends (a real Pmod report takes over
    # 100 us, a pan at most 510 cycles); a press and release both within a
    # pan would not be seen.
    await tt.cycles(max(0, edge2 + 2 - tt.cycle))
    await pad.report()
    await tt.cycles(max(0, edge2 + last2 + 2 - tt.cycle))
    if RTL:
        exp1, _ = expected_changes(before, {"right"}, rise1 + 4)
        exp2, _ = expected_changes(mid, {"up"}, edge2)
        for n, (task, seen) in w.items():
            task.cancel()
            assert seen == exp1[n] + exp2[n], \
                f"{n}: {seen[:3]}..{seen[-3:]} ({len(seen)} changes)"
        st.step(f"  cx steps at clocks {rise1 + 5}..{rise1 + 4 + last1}, "
                f"Up acts after it: cy steps at clocks {edge2}.."
                f"{edge2 + last2}")
    await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY])
    assert regs.cx == s32(before.cx + 255 * before.step)
    assert regs.cy == s32(before.cy + 255 * before.step)

    st.step("pans: 16 x 16 frame, Start + Up + Right: 2 + 2 steps, then the "
            "frame renders the panned view")
    for addr, value in ((REG_WIDTH, 16), (REG_HEIGHT, 16),
                        (REG_CX, PAD_VIEW["cx"]), (REG_CY, PAD_VIEW["cy"]),
                        (REG_STEP, q4_28(0.125))):
        await spi_setup(addr, u32(value))
    before = regs.copy()
    pressed = {"start", "up", "right"}
    _, _, last = press_cycles(pressed, regs.width, regs.height)
    if RTL:
        w_state = watch_first_change(tt, top.state)
        w = {n: watch_changes(tt, getattr(top, n))
             for n in ("cy_q4_28", "cx_q4_28")}
    rise = await pad.report(*pressed)
    exp = regs.render()
    await pad.report()
    if RTL:
        exp_ch, _ = expected_changes(before, pressed, rise + 4)
        for n, (task, seen) in w.items():
            task.cancel()
            assert seen == exp_ch[n], f"{n}: {seen} != {exp_ch[n]}"
        assert w_state[1] == [rise + 4 + last], (rise, w_state[1])
        st.step(f"  latch rose in clock {rise}: cy steps at clocks "
                f"{rise + 4}..{rise + 5}, cx at {rise + 6}..{rise + 7}, "
                f"frame scan starts (state) at clock {rise + 4 + last}")
    got = await stream_pixels(tt, len(exp), regs.max_iter)
    st.step(f"  {len(got)} pixels read")
    st.log("frame:\n" + flipped_ascii(got, regs.width, regs.max_iter))
    assert got == exp
    await wait_idle(tt, regs, spi_mode=False)
    await check_regs(tt, st, regs, addrs=[REG_CX, REG_CY])


@story_test(expect_fail=True, skip=not RTL)
async def test_07b_known_issue_restart_during_stream(dut, st):
    """KNOWN ISSUE (expected to fail until fixed). Gamepad Start while a
    stream read is in progress: an old-frame pixel already in the SPI
    pipeline (spi_rd_data, not cleared by the frame start) is still sent,
    entirely after the restart. Passing means the issue was fixed: then
    remove expect_fail."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    f = SMALL
    frame = render(**f)
    await tt.spi.write(REG_CX, u32(f["cx"]), u32(f["cy"]), f["step"],
                       f["max_iter"], f["width"], f["height"])
    await set_mode(tt, st, False)
    top = dut.user_project
    start = pad_report("start")
    await tt.pad.report(start)
    await tt.pad.report(0)
    st.step("frame 1 started; wait for 4 pixels in the FIFO")
    await wait_status(tt, lambda b, m, fifo: fifo == 4, "a full FIFO")
    await tt.spi.stream(2)
    await tt.pad.shift(start, 12)
    rises, restart = [], []

    async def watch_sck():
        while True:
            await RisingEdge(top.spi.sck)
            rises.append(get_sim_time("ns"))

    async def watch_start():
        await top.frame_start.rising_edge
        await RisingEdge(dut.clk)
        restart.append(get_sim_time("ns"))

    async def latch_later():
        await Timer(300, "ns")
        await tt.pad.latch()

    ws = cocotb.start_soon(watch_sck())
    cocotb.start_soon(watch_start())
    cocotb.start_soon(latch_later())
    st.step("stream read of 8 slots; Start latched 300 ns into it")
    words = await tt.spi.stream(8)
    ws.cancel()
    assert restart, "the restart did not happen during the read"
    after = [v for w, v in enumerate(words)
             if rises[16 + 16 * w] > restart[0] and v != 0xFFFF]
    st.step(f"  words {[hex(w) for w in words]}; restart at "
            f"{restart[0]:.0f} ns; pixels sent after it {after}")
    assert not after or after[0] == frame[0], \
        f"old-frame pixel {after[0]} sent after the restart"


# ---------------------------------------------------------------------------
# Test 8
# ---------------------------------------------------------------------------

@story_test()
async def test_08_small_frame_stream(dut, st):
    """The seahorse valley (test 2's view), 12 x 8 pixels, N = 64,
    Mandelbrot: started over SPI and read from the stream; every pixel
    against the model, and on RTL every pixel's start clock, coordinates
    and run length. FRAME_IRQ_N is low from the start until the last pixel
    has been read."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode")
    mon = RtlMonitor(tt) if RTL else None
    await render_frame(tt, st, mon, "seahorse valley", **SEAHORSE)
    await tt.cycles(2)
    assert tt.irq_n == 1
    if mon:
        mon.stop()


# ---------------------------------------------------------------------------
# Test 9
# ---------------------------------------------------------------------------

@story_test()
async def test_09_julia_frame_stream(dut, st):
    """The Douady rabbit Julia set (c = -0.123 + 0.745i), 20 x 12 pixels
    centred on 0, step 0.15, N = 32: jx/jy written, then registers and
    ctrl = 3 (start, Julia) in one burst; every pixel and (RTL) its timing
    against the model; status bit 2 (Julia) reads 1."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode")
    mon = RtlMonitor(tt) if RTL else None
    await render_frame(tt, st, mon, "Julia rabbit", 0, 0, q4_28(0.15), 31,
                       20, 12, julia=(RABBIT[0] & ~0xF, RABBIT[1] & ~0xF))
    assert await tt.spi.julia() == 1
    st.step("status bit 2 (Julia) = 1")
    if mon:
        mon.stop()


# ---------------------------------------------------------------------------
# Test 10
# ---------------------------------------------------------------------------

@story_test()
async def test_10_core_and_stream_edge_cases(dut, st):
    """FIFO empty (0xFFFF filler) and full (the frame waits, no pixel
    lost), a partly read pixel is resent, a restart clears the FIFO;
    N = 1; the precision limit (step below the core's Q4.24 LSB);
    coordinates wrapping at +/-8 and the largest step; Julia points that
    start outside the escape box (1-cycle runs); N = 1024 and the largest
    pixel value 0x400."""
    tt = TT(dut)
    await tt.start(spi_mode=True)
    st.step("reset released, SPI mode")
    mon = RtlMonitor(tt) if RTL else None
    f = SMALL
    frame = render(**f)

    async def start_small():
        await tt.spi.write(REG_CX, u32(f["cx"]), u32(f["cy"]), f["step"],
                           f["max_iter"], f["width"], f["height"],
                           CTRL_START)

    st.step("4 x 3 frame started; read at once: the FIFO is empty")
    if mon:
        mon.clear()
    await start_small()
    assert await tt.spi.stream(3) == [0xFFFF] * 3
    assert (await tt.spi.status())[2] == 0
    st.step("  3 filler words (0xFFFF), FIFO level 0")
    await wait_status(tt, lambda b, m, fifo: fifo == 4, "a full FIFO")
    st.step("FIFO full (4 pixels): the frame waits")
    runs = len(mon.core_runs) if mon else 0
    await tt.cycles(3000)
    assert await tt.spi.status() == (1, 1, 4)
    if mon:
        assert len(mon.core_runs) == runs, "a pixel started with no room"
    st.step("  after 3000 clocks: still busy, 4 pixels, no new pixel run")
    got = await tt.spi.stream(2)
    st.step("read 2 pixels: the frame goes on")
    got += await stream_pixels(tt, 10, f["max_iter"])
    assert got == frame, got
    st.step("  all 12 pixels, none lost")
    await wait_idle(tt, Regs())

    st.step("restart; read 1 pixel, then only the high byte of the next")
    await start_small()
    await wait_status(tt, lambda b, m, fifo: fifo >= 3, "3 pixels")
    got = await tt.spi.stream(1)
    assert await tt.spi.stream(1, nbits=8) == []
    got += await tt.spi.stream(1)
    assert got == frame[:2], got
    st.step("  the half-read pixel is sent again, whole")
    st.step("restart with pixels in the FIFO: the stream starts over")
    await start_small()
    got = await stream_pixels(tt, 12, f["max_iter"])
    assert got == frame
    await wait_idle(tt, Regs())

    views = [
        ("N = 1 (max_iter 0)", q4_28(-0.75), 0, q4_28(0.5), 0, 8, 6, None),
        ("step 1 (1/16 of the core LSB)", q4_28(-0.7436), q4_28(0.1318), 1,
         15, 20, 1, None),
        ("wraps across +/-8", q4_28(7.95), q4_28(-7.95), q4_28(0.05), 3, 5,
         5, None),
        ("largest step 2^30", 0, 0, 1 << 30, 7, 5, 3, None),
        ("Julia, z0 mostly outside +/-2", q4_28(1.0), q4_28(-1.0),
         q4_28(0.5), 7, 13, 9, (q4_28(0.285) & ~0xF, q4_28(0.01) & ~0xF)),
        ("N = 1024: inside and outside", q4_28(2.5), 0, q4_28(2.5), 1023, 2,
         1, None),
        ("N = 1024: escapes in iteration 1024", P1024[0], P1024[1], 16,
         1023, 1, 1, None),
    ]
    for label, cx, cy, step, mi, w, h, julia in views:
        got = await render_frame(tt, st, mon, label, cx, cy, step, mi, w, h,
                                 julia)
        if label.startswith("step 1") and mon:
            xs = [px for _, px, _, _ in mon.core_runs]
            assert len(set(xs)) <= 3 and xs.count(xs[0]) <= 16, xs
            st.step(f"  core x inputs: {sorted(set(xs))} (a new Q4.24 value "
                    "every 16 pixels)")
        if label.endswith("inside and outside"):
            assert got == [0, 1], got
        if label.endswith("iteration 1024"):
            assert got == [1024], got
            st.step("  pixel value 0x400 = 1024")
        if julia is not None:
            await tt.spi.write(REG_CTRL, 0)  # Back to Mandelbrot.
    if mon:
        mon.stop()
