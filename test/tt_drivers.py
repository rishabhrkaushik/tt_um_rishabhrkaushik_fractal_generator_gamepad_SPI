# SPDX-License-Identifier: Apache-2.0
"""cocotb pin drivers for tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI: SPI master, gamepad Pmod, reset.

Pins (from tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.v):
  ui_in[7]   mode: 1 = SPI controls the view, 0 = gamepad
  ui_in[4]   gamepad latch, ui_in[5] gamepad clk, ui_in[6] gamepad data
  uio_in[0]  CS_N, uio_in[1] MOSI, uio_in[3] SCK, uio_out[2] MISO
             (uio_oe[2] = !CS_N, every other uio pin is an input)
  uo_out[0]  FRAME_IRQ_N: 1 after reset and when idle, 0 from the edge that
             samples a frame start until the edge after busy is 0 and the
             stream FIFO is empty
  uo_out     bits 7:1 unused, always 0

All SPI and gamepad pin changes happen half way through a clock cycle (on
the falling clk edge) when their period is a multiple of the clock period,
so request/report timing relative to the clock is deterministic and the
tests can check effects at exact clock cycles.
"""

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, Timer

from mandel_model import PAD_BITS, REG_CTRL, REG_STREAM, sx

CLK_NS = 20  # 50 MHz, info.yaml clock_hz.
GATES = os.environ.get("GATES") == "yes"
RTL = not GATES

CS, MOSI, MISO, SCK = 0, 1, 2, 3
PAD_LATCH, PAD_CLK, PAD_DATA, MODE = 4, 5, 6, 7


class TT:
    """Owns the input pins (keeps shadow copies so drivers never race)."""

    def __init__(self, dut):
        self.dut = dut
        self.ui = 0
        self.uio = 1 << CS  # CS_N idle high.
        self.spi = Spi(self)
        self.pad = Gamepad(self)

    def drive_ui(self):
        self.dut.ui_in.value = self.ui

    def drive_uio(self):
        self.dut.uio_in.value = self.uio

    def set_ui_bit(self, bit, v):
        self.ui = (self.ui & ~(1 << bit)) | (int(bool(v)) << bit)
        self.drive_ui()

    def set_uio_bit(self, bit, v):
        self.uio = (self.uio & ~(1 << bit)) | (int(bool(v)) << bit)
        self.drive_uio()

    @property
    def cycle(self):
        """Rising clock edges so far (tb.clock_count)."""
        return int(self.dut.clock_count.value)

    async def cycles(self, n):
        await ClockCycles(self.dut.clk, n)

    async def start(self, spi_mode=True, reset_cycles=10):
        """Start the clock and reset the design in the given mode."""
        Clock(self.dut.clk, CLK_NS, unit="ns").start()
        self.dut.ena.value = 1
        self.ui = (1 << MODE) if spi_mode else 0
        self.uio = 1 << CS
        self.drive_ui()
        self.drive_uio()
        self.dut.rst_n.value = 0
        if RTL:
            self.dut.core_start.value = 0
            self.dut.core_cx.value = 0
            self.dut.core_cy.value = 0
            self.dut.core_max_iteration.value = 0
        await self.cycles(reset_cycles)
        if RTL:
            cocotb.start_soon(self._check_irq())
        await FallingEdge(self.dut.clk)
        self.dut.rst_n.value = 1
        await self.cycles(4)  # Mode synchronizer settles.
        await FallingEdge(self.dut.clk)

    @property
    def irq_n(self):
        """uo_out[0], the active-low frame interrupt."""
        return int(self.dut.uo_out.value) & 1

    async def _check_irq(self):
        """RTL, every cycle: uo_out[0] is the registered
        !(frame_start || busy || fifo_count), 1 while rst_n is low. Inputs change on
        falling edges, so the values read there are the ones the next rising
        edge samples."""
        top = self.dut.user_project
        expected = None
        while True:
            await FallingEdge(self.dut.clk)
            await ReadOnly()
            if expected is not None:
                assert self.irq_n == expected, \
                    f"FRAME_IRQ_N {self.irq_n} != {expected} at {self.cycle}"
            expected = int(not int(self.dut.rst_n.value) or
                           not (int(top.frame_start.value) or
                                int(top.busy.value) or
                                int(top.fifo_count.value)))

    async def set_mode(self, spi_mode):
        """Change ui_in[7] and wait for its 2-flop synchronizer."""
        await FallingEdge(self.dut.clk)
        self.set_ui_bit(MODE, spi_mode)
        await self.cycles(3)
        await FallingEdge(self.dut.clk)

    def check_static_outputs(self):
        """uo_out[7:1] are unused (uo_out[0] is checked by _check_irq);
        only MISO (uio[2]) may ever be driven."""
        cs_low = not (self.uio >> CS) & 1
        assert int(self.dut.uo_out.value) & ~1 == 0, "uo_out[7:1] must stay 0"
        assert int(self.dut.uio_oe.value) == (0x04 if cs_low else 0x00), \
            f"uio_oe {int(self.dut.uio_oe.value):#04x} with CS_N={int(not cs_low)}"
        assert int(self.dut.uio_out.value) & ~0x04 == 0, "only MISO may drive"


class Spi:
    """Bit-banged SPI master on the uio pins (mode 0 or mode 3).

    half_ns: SCK half period. A multiple of CLK_NS keeps every SCK edge on a
    falling clk edge (cycle-deterministic hand-off); other values (and
    phase_ns) test the asynchronous clock crossing.
    """

    def __init__(self, tt, half_ns=CLK_NS, mode=0):
        self.tt = tt
        self.half_ns = half_ns
        self.mode = mode
        self.last_rise_cycle = None  # tb.clock_count at the last SCK rise.
        self.miso_log = []  # Every MISO bit sampled, per transaction.

    async def _half(self):
        await Timer(self.half_ns, unit="ns")

    async def xfer(self, data, nbits=None, phase_ns=0, check_pins=True):
        """One transaction: send `data` bytes MSB first, return the bytes
        read (MISO sampled at each rising SCK edge). nbits < 8 * len(data)
        raises CS_N early (aborted transaction); the result then holds the
        complete bytes only."""
        tt = self.tt
        nbits = 8 * len(data) if nbits is None else nbits
        bits = [(data[i // 8] >> (7 - i % 8)) & 1 for i in range(nbits)]
        idle = 1 if self.mode == 3 else 0
        if (tt.uio >> SCK) & 1 != idle:
            # Mode change: settle SCK at its idle level (CPOL) while CS_N is
            # still high, as a real master does. Moving SCK in the same step
            # as CS_N falls is a race that can clock in an extra bit.
            tt.set_uio_bit(SCK, idle)
            await self._half()
        if self.half_ns % CLK_NS == 0:
            await FallingEdge(tt.dut.clk)
        if phase_ns:
            await Timer(phase_ns, unit="ns")
        tt.set_uio_bit(CS, 0)
        if check_pins:
            await ReadOnly()
            tt.check_static_outputs()
            await self._half()
        else:
            await self._half()
        miso = []
        for b in bits:
            if self.mode == 3:
                tt.set_uio_bit(SCK, 0)  # Slave shifts MISO.
            tt.set_uio_bit(MOSI, b)
            await self._half()
            miso.append((int(tt.dut.uio_out.value) >> MISO) & 1)
            tt.set_uio_bit(SCK, 1)  # Both sample.
            self.last_rise_cycle = tt.cycle
            await self._half()
            if self.mode == 0:
                tt.set_uio_bit(SCK, 0)
        tt.set_uio_bit(MOSI, 0)
        await self._half()
        tt.set_uio_bit(CS, 1)
        tt.set_uio_bit(SCK, idle)
        if check_pins:
            await ReadOnly()
            tt.check_static_outputs()
        await self._half()
        self.miso_log.append(miso)
        out = []
        for i in range(len(miso) // 8):
            v = 0
            for b in miso[8 * i:8 * i + 8]:
                v = (v << 1) | b
            out.append(v)
        return out

    async def write(self, addr, *values, cmd_extra=0, **kw):
        """Write burst starting at addr (4 bytes per value, MSB first)."""
        data = [addr & 0xF | cmd_extra & 0x70]
        for v in values:
            data += list((v & 0xFFFFFFFF).to_bytes(4, "big"))
        rx = await self.xfer(data, **kw)
        assert not any(rx), f"MISO must be 0 during a write, got {rx}"

    async def read(self, addr, count=1, cmd_extra=0, **kw):
        """Read burst of `count` 32-bit registers starting at addr."""
        rx = await self.xfer([0x80 | addr & 0xF | cmd_extra & 0x70]
                             + [0] * (1 + 4 * count), **kw)
        assert rx[0] == 0 and rx[1] == 0, \
            f"MISO must be 0 during command/dummy bytes, got {rx[:2]}"
        return [int.from_bytes(bytes(rx[2 + 4 * i:6 + 4 * i]), "big")
                for i in range(count)]

    async def read1(self, addr, **kw):
        return (await self.read(addr, 1, **kw))[0]

    async def status(self, **kw):
        """ctrl read: (busy, spi_mode, fifo_count). Bit 2 (Julia) is
        returned by julia()."""
        v = await self.read1(REG_CTRL, **kw)
        assert v & ~0x707 == 0, f"status reserved bits set: {v:#x}"
        return v & 1, (v >> 1) & 1, (v >> 8) & 0xF

    async def julia(self, **kw):
        """ctrl read bit 2: Julia mode."""
        return (await self.read1(REG_CTRL, **kw) >> 2) & 1

    async def stream(self, slots, nbits=None, **kw):
        """Stream read of `slots` 16-bit slots (0xFFFF = no pixel)."""
        nb = None if nbits is None else 16 + nbits
        rx = await self.xfer([0x80 | REG_STREAM] + [0] * (1 + 2 * slots),
                             nbits=nb, **kw)
        assert rx[0] == 0 and rx[1] == 0
        return [(rx[i] << 8) | rx[i + 1] for i in range(2, len(rx) - 1, 2)]

    async def start_frame(self, julia=False):
        await self.write(REG_CTRL, 1 | (2 if julia else 0))

    async def stop_frame(self):
        await self.write(REG_CTRL, 0)

    async def collect(self, n, slots=8, timeout_cycles=None, gap_ns=0):
        """Read the stream until n pixels arrived; returns them."""
        px = []
        t0 = self.tt.cycle
        while len(px) < n:
            got = [v for v in await self.stream(min(slots, n - len(px)))
                   if v != 0xFFFF]
            assert all(v < 0x800 for v in got), f"pixel above 11 bits: {got}"
            px += got
            if timeout_cycles is not None:
                assert self.tt.cycle - t0 < timeout_cycles, \
                    f"stream timeout: {len(px)}/{n} pixels"
            if gap_ns and not got:
                await Timer(gap_ns, unit="ns")
        assert len(px) == n, f"more pixels than expected: {len(px)} > {n}"
        return px


class Gamepad:
    """Gamepad Pmod: 12 (or 24) bits MSB first on data, sampled on the
    rising Pmod clk, then a latch pulse. half_ns: Pmod clk half period (the
    real Pmod uses 100 kHz, 5000 ns; >= 2 system clocks is required)."""

    def __init__(self, tt, half_ns=3 * CLK_NS):
        self.tt = tt
        self.half_ns = half_ns
        self.held = 0  # Last report sent.

    async def _half(self):
        await Timer(self.half_ns, unit="ns")

    async def shift(self, bits, nbits):
        tt = self.tt
        await FallingEdge(tt.dut.clk)
        for i in range(nbits - 1, -1, -1):
            tt.set_ui_bit(PAD_DATA, (bits >> i) & 1)
            await self._half()
            tt.set_ui_bit(PAD_CLK, 1)
            await self._half()
            tt.set_ui_bit(PAD_CLK, 0)
        tt.set_ui_bit(PAD_DATA, 0)

    async def latch(self):
        """Latch pulse; returns tb.clock_count when latch rises."""
        tt = self.tt
        await self._half()
        tt.set_ui_bit(PAD_LATCH, 1)
        rise = tt.cycle
        await self._half()
        tt.set_ui_bit(PAD_LATCH, 0)
        await self._half()
        return rise

    async def report(self, bits, controller2=None, settle=8):
        """Send one report for controller 1 (and optionally controller 2,
        which is shifted first and must be ignored). Returns the cycle at
        which latch rose. Waits `settle` cycles for the design to act."""
        if controller2 is not None:
            await self.shift(((controller2 & 0xFFF) << 12) | (bits & 0xFFF),
                             24)
        else:
            await self.shift(bits & 0xFFF, 12)
        rise = await self.latch()
        self.held = bits & 0xFFF
        await self.tt.cycles(settle)
        return rise

    async def press(self, *buttons, times=1):
        """Press (report with the buttons) and release (report of 0)."""
        bits = 0
        for b in buttons:
            bits |= 1 << PAD_BITS[b]
        for _ in range(times):
            await self.report(bits)
            await self.report(0)


class RtlMonitor:
    """RTL only: records, as tb.clock_count values, every frame start (the
    cycle before the edge that samples frame_start, so that edge is
    cycle + 1), every top-level core run start (the edge that sampled
    core_start, with the pixel px/py and the max_iter it reads; in Julia
    mode px/py are the core's z0 and its c is jx/jy), every core done pulse
    (cycle after the run's final edge), every fall of the status busy
    bit (the edge after which it is 0) and every fall of fifo_room (a full
    stream FIFO, which can delay the next pixel start)."""

    def __init__(self, tt):
        self.tt = tt
        self.top = tt.dut.user_project
        self.clear()
        self._tasks = [cocotb.start_soon(self._frame_starts()),
                       cocotb.start_soon(self._core_starts()),
                       cocotb.start_soon(self._core_dones()),
                       cocotb.start_soon(self._busy_falls()),
                       cocotb.start_soon(self._fifo_fulls())]

    def clear(self):
        self.frame_starts = []
        self.core_runs = []   # (start edge, px, py, max_iter)
        self.core_dones = []  # edge after which done is high
        self.busy_falls = []
        self.fifo_fulls = []

    def stop(self):
        for t in self._tasks:
            t.cancel()

    async def _frame_starts(self):
        while True:
            await self.top.frame_start.rising_edge
            await ReadOnly()
            self.frame_starts.append(self.tt.cycle)

    async def _core_starts(self):
        core = self.top.core
        while True:
            await core.busy.rising_edge
            await ReadOnly()
            self.core_runs.append((self.tt.cycle,
                                   self.top.px.value.to_signed(),
                                   self.top.py.value.to_signed(),
                                   int(core.max_iteration.value)))

    async def _core_dones(self):
        while True:
            await self.top.core.done.rising_edge
            await ReadOnly()
            self.core_dones.append(self.tt.cycle)

    async def _busy_falls(self):
        while True:
            await self.top.busy.falling_edge
            await ReadOnly()
            self.busy_falls.append(self.tt.cycle)

    async def _fifo_fulls(self):
        while True:
            await self.top.fifo_room.falling_edge
            await ReadOnly()
            self.fifo_fulls.append(self.tt.cycle)

    def check_frame(self, points, width, height, max_iter, log=None,
                    julia=None):
        """Check one complete frame against the timing model, relative to
        the frame_start edge: every pixel's px/py/max_iter, its run length
        (early exit: per point, from core_run) and the busy fall after the
        last done. If the stream FIFO never filled, every pixel start edge
        is exact too; otherwise a start may be later than the model (the
        reader held the frame back), but never before the previous pixel's
        done cycle (+ ROW_SETUP at a row start)."""
        from mandel_model import pixel_run, pixel_start_edges
        assert len(self.frame_starts) == 1, self.frame_starts
        edge0 = self.frame_starts[0] + 1
        n = width * height
        assert len(self.core_runs) == n, \
            f"{len(self.core_runs)} core runs for {n} pixels"
        assert len(self.core_dones) == n
        busy = [pixel_run(ex, ey, max_iter, julia)[2] for ex, ey in points]
        model = pixel_start_edges(width, height, max_iter, busy)
        stalled = any(c >= self.frame_starts[0] for c in self.fifo_fulls)
        prev_done = None
        for i, ((cyc, px, py, mi), (ex, ey)) in enumerate(
                zip(self.core_runs, points)):
            if not stalled:
                exp = edge0 + model[i]
                assert cyc == exp, f"pixel {i} started at edge " \
                    f"{cyc - edge0}, expected {exp - edge0}"
            elif prev_done is not None:
                gap = 1 + (width // 2 + 1 if i % width == 0 else 0)
                assert cyc >= prev_done + gap, \
                    f"pixel {i} started at edge {cyc - edge0}, before " \
                    f"pixel {i - 1} was done"
            assert (px, py) == (ex, ey), \
                f"pixel {i} core input ({px}, {py}), expected ({ex}, {ey})"
            assert mi == max_iter
            assert self.core_dones[i] == cyc + busy[i], \
                f"pixel {i} done at +{self.core_dones[i] - cyc}, " \
                f"expected +{busy[i]}"
            prev_done = self.core_dones[i]
        end = self.core_dones[-1] + 1
        assert self.busy_falls and self.busy_falls[-1] == end, \
            f"busy fell at edge {self.busy_falls[-1] - edge0}, expected " \
            f"{end - edge0}"
        if not stalled:
            assert end - edge0 == model[-1] + busy[-1] + 1
        if log:
            log.info("timing ok: %d pixels, frame %d cycles%s", n,
                     end - edge0, " (stalled by the reader)" if stalled
                     else "")
