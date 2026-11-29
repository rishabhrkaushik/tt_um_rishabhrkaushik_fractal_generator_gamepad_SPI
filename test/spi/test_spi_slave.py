# SPDX-License-Identifier: Apache-2.0
"""Unit tests for src/spi_slave.v (test bench: tb_spi_slave.v).

The slave is tested on its own: cocotb drives CS_N/SCK/MOSI like an SPI
master and plays the clk domain of the top level (Host below), so these
tests need no register file, no frame and no system clock. See README.md
in this folder for what each test checks and how to read the waveform.

    make TB=spi              tiny tests (also part of plain `make`)
    make TB=spi TRACE=1      also log the slave's state after every SCK edge
"""

import os

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge, Timer

FULL = os.environ.get("FULL", "0") not in ("", "0")
TRACE = os.environ.get("TRACE", "0") not in ("", "0")

RP2040_SCK_HZ = 62.5e6  # RP2040 SPI at its fastest: clk_peri / 2.
# The top level answers a request within 4 clk periods (2-flop synchronizer,
# edge detect, register): 80 ns at 50 MHz. The slave samples rd_data 8 SCK
# periods after the request (128 ns at 62.5 MHz).
HOST_LATENCY_NS = 80
READ = 0x80
STREAM = 7
NO_PIXEL = 0xFFFF


def reg_pattern(addr):
    """Register value whose byte k (0 = MSB) is 0x<addr><k>, e.g. register 5
    reads 0x50515253: every byte on MISO names its register and position."""
    return sum(((addr << 4) | k) << (8 * (3 - k)) for k in range(4))


class SpiMaster:
    """Bit-banged SPI master on tb_spi_slave's cs_n/sck/mosi, mode 0 or 3.

    MOSI changes while SCK is low (mode 0: before the rising edge; mode 3:
    on the falling edge). MISO is sampled just before each rising edge, as
    a real master samples it on that edge."""

    def __init__(self, dut, sck_hz=RP2040_SCK_HZ, mode=0):
        assert mode in (0, 3)
        self.dut = dut
        self.mode = mode
        self.half_ps = round(1e12 / sck_hz / 2)
        dut.cs_n.value = 1
        dut.sck.value = 1 if mode == 3 else 0  # CPOL: SCK idle level.
        dut.mosi.value = 0

    async def _half(self):
        await Timer(self.half_ps, unit="ps")

    async def xfer(self, data, nbits=None):
        """One transaction: CS_N low, send `nbits` bits of `data` (default:
        all of it) MSB first, CS_N high. Returns the MISO bytes received
        (complete bytes only)."""
        dut = self.dut
        nbits = 8 * len(data) if nbits is None else nbits
        bits = [(data[i // 8] >> (7 - i % 8)) & 1 for i in range(nbits)]
        dut.cs_n.value = 0
        await self._half()
        miso = []
        for b in bits:
            if self.mode == 3:
                dut.sck.value = 0  # Falling edge: the slave shifts MISO.
            dut.mosi.value = b
            await self._half()
            miso.append(int(dut.miso.value))
            dut.sck.value = 1  # Rising edge: both sides sample.
            await self._half()
            if self.mode == 0:
                dut.sck.value = 0  # Falling edge: the slave shifts MISO.
        dut.mosi.value = 0
        await self._half()
        dut.cs_n.value = 1
        await self._half()  # CS_N high time before the next transaction.
        return [int("".join(map(str, miso[i:i + 8])), 2)
                for i in range(0, len(miso) - 7, 8)]


class Host:
    """Stands in for the clk domain of the top level: the register file and
    the stream FIFO behind spi_slave.

    A request is a change of req_toggle. Like the top level, the host reads
    the request fields (req_write, req_addr, req_take, req_pop, wr_data)
    `latency_ns` after the toggle and answers reads on rd_data. Registers
    read back what was written (the top level's clamps and masks are not
    modelled; reset values are reg_pattern()). The stream follows the top
    level's rules: a fetch loads the FIFO head (or 0xFFFF filler), a take
    marks it as being sent and loads the next entry, a pop removes a taken
    entry and leaves rd_data alone.

    Always checked (problems are collected in self.errors):
      * take and pop are never both 1; write=1 never comes with take/pop;
        take/pop only come with address 7;
      * consecutive requests are at least 8 rising SCK edges apart;
      * the fields are unchanged when the host reads them (the slave holds
        them for 8 SCK periods).
    """

    def __init__(self, dut, latency_ns=HOST_LATENCY_NS):
        self.dut = dut
        self.latency_ps = round(latency_ns * 1000)
        self.regs = [reg_pattern(a) for a in range(16)]
        self.fifo = []          # Pixels ready to be sent, head first.
        self.taken = False      # The head is being sent (not yet confirmed).
        self.rd_valid = False   # rd_data holds a pixel, not filler.
        self.sent = []          # Pixels confirmed sent (popped), in order.
        self.requests = []      # (rise_no, kind, addr, wr_data) per request.
        self.errors = []
        self._last_rise = None
        self._answers = []      # Answers not yet given (cocotb tasks).
        # rd_data is left undriven (X) until the first read request, like
        # the top level's spi_rd_data, which has no reset: if the slave ever
        # sent it unrequested, MISO would read X and the master would fail.
        cocotb.start_soon(self._run())

    def log(self):
        """Requests so far as (rise_no, kind, addr): the rising SCK edge of
        the transaction it was made on, and "write", "read" (a register),
        "fetch" (stream head), "take" or "pop"."""
        return [(r, k, a) for r, k, a, _ in self.requests]

    def clear(self):
        self.requests = []

    async def drain(self):
        """Wait until every request so far has been answered. A request on
        the last SCK edge is answered after the transaction has ended."""
        while self._answers:
            await self._answers.pop(0)

    def _fields(self):
        d = self.dut
        return (int(d.req_write.value), int(d.req_addr.value),
                int(d.req_take.value), int(d.req_pop.value),
                d.wr_data.value)

    async def _run(self):
        d = self.dut
        while True:
            await d.req_toggle.value_change
            await ReadOnly()
            if not int(d.rst_n.value):
                continue  # Reset clears req_toggle: not a request.
            fields = self._fields()
            write, addr, take, pop, wr_data = fields
            if write:
                kind = "write"
            elif addr != STREAM:
                kind = "read"
            else:
                kind = "take" if take else "pop" if pop else "fetch"
            rise = int(d.rise_total.value)
            r = int(d.rise_no.value)
            if take and pop:
                self.errors.append(f"r{r}: take and pop both set")
            if write and (take or pop):
                self.errors.append(f"r{r}: write with take/pop")
            if (take or pop) and addr != STREAM:
                self.errors.append(f"r{r}: take/pop with address {addr}")
            if self._last_rise is not None and rise - self._last_rise < 8:
                self.errors.append(f"r{r}: only {rise - self._last_rise} "
                                   "SCK edges since the previous request")
            self._last_rise = rise
            self.requests.append(
                (r, kind, addr, int(wr_data) if write else None))
            self._answers.append(cocotb.start_soon(self._answer(fields, r)))

    async def _answer(self, fields, r):
        await Timer(self.latency_ps, unit="ps")
        now = self._fields()
        if now != fields:
            self.errors.append(f"r{r}: request fields changed within "
                               f"{self.latency_ps / 1000} ns")
        write, addr, take, pop, wr_data = now  # What the clk domain sees.
        if write:
            self.regs[addr] = int(wr_data)
        elif addr == STREAM:
            self._stream(take, pop)
        else:
            # A register read; the top level also clears its stream flags.
            self.rd_valid = self.taken = False
            self.dut.rd_data.value = self.regs[addr]

    def _stream(self, take, pop):
        if pop:
            if self.taken:
                self.sent.append(self.fifo.pop(0))
            self.taken = False
            return  # rd_data keeps the pixel whose high byte was loaded.
        taken = bool(take) and self.rd_valid  # Filler is never taken.
        head = 1 if taken else 0
        self.rd_valid = len(self.fifo) > head
        pixel = self.fifo[head] if self.rd_valid else NO_PIXEL
        self.taken = taken
        self.dut.rd_data.value = pixel << 16  # Stream pixels: bits 31:16.


def _hex(sig, digits):
    """Hex, with x for each digit that has an X/Z bit (wr_data has no reset,
    so it reads xxxxxxa1, xxxxa1b2, ... while a write shifts in)."""
    bits = str(sig.value).lower().rjust(4 * digits, "0")
    nibbles = (bits[i:i + 4] for i in range(0, 4 * digits, 4))
    return "".join(f"{int(n, 2):x}" if set(n) <= {"0", "1"} else "x"
                   for n in nibbles)


async def trace_edges(dut):
    """TRACE=1: log the slave's registers after every rising SCK edge while
    CS_N is low (what the waveform shows just right of each edge)."""
    s = dut.dut
    log = dut._log
    while True:
        await RisingEdge(dut.sck)
        await ReadOnly()
        if int(dut.cs_n.value):
            continue
        r = int(dut.rise_no.value)
        if r == 1:
            log.info("edge mosi miso | bit_cnt rx in_cmd is_read addr byte_idx"
                     " tx sending | req: tog wr addr take pop | wr_data  "
                     "rd_data")
        log.info("r%-3d    %d    %d |       %d %s      %d       %d    %s"
                 "        %d %s       %d |        %d  %d    %s    %d   %d"
                 " | %s %s", r, int(dut.mosi.value), int(dut.miso.value),
                 int(s.bit_cnt.value), _hex(s.rx, 2), int(s.in_cmd.value),
                 int(s.is_read.value), _hex(s.addr, 1),
                 int(s.byte_idx.value), _hex(s.tx, 2),
                 int(s.sending_stream.value), int(dut.req_toggle.value),
                 int(dut.req_write.value), _hex(dut.req_addr, 1),
                 int(dut.req_take.value), int(dut.req_pop.value),
                 _hex(dut.wr_data, 8), _hex(dut.rd_data, 8))


async def start(dut, mode=0, sck_hz=RP2040_SCK_HZ,
                latency_ns=HOST_LATENCY_NS):
    """Reset the slave; returns (spi, host)."""
    dut._log.info("FULL=%d: %s", FULL, "all tests" if FULL else
                  "tiny tests only (make FULL=1 runs every test)")
    dut.rst_n.value = 0
    spi = SpiMaster(dut, sck_hz, mode)
    host = Host(dut, latency_ns)
    if TRACE:
        cocotb.start_soon(trace_edges(dut))
    await Timer(50, unit="ns")
    dut.rst_n.value = 1
    await Timer(50, unit="ns")
    return spi, host


def check_reset_outputs(dut):
    got = {n: int(getattr(dut, n).value) for n in
           ("miso", "req_toggle", "req_write", "req_addr", "req_take",
            "req_pop")}
    assert not any(got.values()), f"outputs after reset: {got}"


# ---------------------------------------------------------------------------
# Tiny tests: run by plain `make` and in CI. One transaction each.
# ---------------------------------------------------------------------------

@cocotb.test()
async def tiny_01_write(dut):
    """Write 0xA1B2C3D4 to register 3: exactly one write request, on the
    last data bit (rising edge 40), with the whole word in wr_data; MISO
    stays 0."""
    spi, host = await start(dut)
    check_reset_outputs(dut)
    miso = await spi.xfer([0x03, 0xA1, 0xB2, 0xC3, 0xD4])
    await host.drain()
    assert miso == [0] * 5, f"MISO during a write: {miso}"
    assert host.log() == [(40, "write", 3)], host.log()
    assert host.requests[0][3] == 0xA1B2C3D4, hex(host.requests[0][3])
    assert host.regs[3] == 0xA1B2C3D4
    assert host.errors == [], host.errors


@cocotb.test()
@cocotb.parametrize(mode=[0, 3])
async def tiny_02_read(dut, mode):
    """Read register 5 (0x50515253) in SPI mode 0 and mode 3: the read
    request on the command's last bit (edge 8), zeros during the command
    and dummy bytes, the 4 bytes MSB first, and the next register (6)
    requested when the last byte is loaded (edge 40)."""
    spi, host = await start(dut, mode=mode)
    check_reset_outputs(dut)
    miso = await spi.xfer([READ | 5, 0, 0, 0, 0, 0])
    await host.drain()
    assert miso == [0, 0, 0x50, 0x51, 0x52, 0x53], [hex(b) for b in miso]
    assert host.log() == [(8, "read", 5), (40, "read", 6)], host.log()
    assert host.errors == [], host.errors


@cocotb.test()
async def tiny_03_stream(dut):
    """Stream read of 2 pixels (3 waiting): fetch on edge 8, then per pixel
    a take when its low byte is loaded (24, 40) and a pop when the next
    high byte is loaded (32, 48). Both pixels are confirmed sent; the third
    stays in the FIFO."""
    spi, host = await start(dut)
    host.fifo = [0x1234, 0xA55A, 0x0F0F]
    miso = await spi.xfer([READ | STREAM, 0, 0, 0, 0, 0])
    await host.drain()
    assert miso == [0, 0, 0x12, 0x34, 0xA5, 0x5A], [hex(b) for b in miso]
    assert host.log() == [(8, "fetch", 7), (24, "take", 7), (32, "pop", 7),
                          (40, "take", 7), (48, "pop", 7)], host.log()
    assert host.sent == [0x1234, 0xA55A], host.sent
    assert host.fifo == [0x0F0F], host.fifo
    assert host.errors == [], host.errors
