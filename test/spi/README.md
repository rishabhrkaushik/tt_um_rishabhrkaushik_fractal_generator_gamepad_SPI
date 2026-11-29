# SPI slave unit test bench

Tests [`src/spi_slave.v`](../../src/spi_slave.v) on its own. cocotb is the
SPI master on one side and stands in for the chip's clk domain on the other
(`Host` in `test_spi_slave.py`), so the tests need no register file, frame
or system clock, and run in a fraction of a second.

| File | What it is |
|------|------------|
| `tb_spi_slave.v` | Verilog wrapper: the slave, its pins, two waveform counters (`rise_no`, `rise_total`), FST dump to `test/tb_spi_slave.fst` |
| `test_spi_slave.py` | SPI master (`SpiMaster`), clk-domain model (`Host`), per-edge tracer, the tests |
| `tb_spi_slave.gtkw` | GTKWave layout with the signals of section 2, grouped, in reading order |
| `tb_spi_slave.sucl` | The same layout as a Surfer command file |

```sh
cd test
make TB=spi                  # tiny tests (plain `make` runs them too)
make TB=spi TRACE=1          # also logs the slave's state after every SCK edge
make TB=spi FULL=1           # every test (the full tests are planned, section 3)
gtkwave tb_spi_slave.fst spi/tb_spi_slave.gtkw
surfer tb_spi_slave.fst -c spi/tb_spi_slave.sucl
```

## 1. What the slave does

### Where it sits

```
 SPI master         spi_slave.v (clocked by SCK)                 top level (clocked by clk)
 ----------         ----------------------------                 --------------------------
 CS_N  --------->   framing: bit_cnt, in_cmd, byte_idx
 SCK   --------->   (everything here runs on SCK edges)
 MOSI  --------->   rx --> command: is_read, addr
                       \-> wr_data ------------------------------> register writes
                    req_toggle, req_write, req_addr,  ----------> req_sync (2 flops) + edge
                    req_take, req_pop                              detect = one spi_req pulse
 MISO  <---------   miso_q <-- tx <-- rd_byte <-- rd_data <------ spi_rd_data (register or
                    (falling edge)   (byte mux)                    stream FIFO head)
```

The slave runs only on SCK, never on `clk`, so the SPI speed does not depend
on the system clock. Everything it passes to the clk domain is a
**request**: a change of `req_toggle` (either direction), together with
fields that stay unchanged until the next request: `req_write`, `req_addr`,
`req_take`, `req_pop` and `wr_data`. The clk domain synchronizes the toggle,
reads the fields and, for reads, loads `rd_data`, which the slave samples 8
SCK periods after the request.

### Protocol

| Transaction | Bytes on MOSI | MISO |
|-------------|---------------|------|
| Write | command (bit 7 = 0, bits 3:0 address, bits 6:4 ignored), then 4 bytes per register, MSB first | all 0 |
| Register read | command (bit 7 = 1), one dummy byte, then 4 bytes per register | 0 for command and dummy, then the data, MSB first |
| Stream read | command `0x87`, dummy, then 2 bytes per pixel | 0, 0, then pixel high byte, low byte, ... (0xFFFF = no pixel ready) |

A burst continues at the next address after each register (15 wraps to 0),
except at address 7, where it stays: a stream read keeps streaming, and a
write burst that reaches 7 drops the rest of its data. CS_N high ends the
transaction and resets the byte framing.

### The registers inside the slave

| Signal | Bits | Reset by | Meaning |
|--------|------|----------|---------|
| `frame_rst` | wire | | `cs_n \| ~rst_n`: holds the framing registers in reset while CS_N is high |
| `bit_cnt` | 3 | CS_N, rst_n | Bits of the current byte received so far (0..7) |
| `byte_end` | wire | | `bit_cnt == 7`: the next rising edge completes a byte. All decoding happens on that edge |
| `rx` | 7 | none | The last 7 MOSI bits. `rx_byte = {rx, mosi}` is the whole byte on the 8th edge |
| `in_cmd` | 1 | CS_N, rst_n | 1 during the command byte |
| `is_read`, `addr` | 1, 4 | CS_N, rst_n | Decoded from the command byte; `addr` then advances after each register |
| `byte_idx` | 2 | CS_N, rst_n | Byte of the current register (0 = MSB .. 3) or of the pixel (0 = high, 1 = low) |
| `tx` | 8 | CS_N, rst_n | Byte being sent. Shifts left on every rising edge; loaded from `rd_byte` at each byte end of a read |
| `rd_byte` | wire | | Byte `byte_idx` of `rd_data` (stream: bits 31:24, then 23:16) |
| `miso_q` | 1 | CS_N, rst_n | `tx[7]`, captured on the **falling** edge. This is MISO |
| `sending_stream` | 1 | CS_N, rst_n | A whole pixel has been loaded in this transaction (from then on, high-byte loads pop) |
| `req_*` | 8 | rst_n only | The request. Not reset by CS_N, so a request made on the last edge survives CS_N going high |
| `wr_data` | 32 | none | Write data, one byte shifted in per data byte |

`rx` and `wr_data` have no reset, so they show X in the waveform until data
has shifted in. That is expected, not a bug: neither is used before it is
complete.

### What each byte end does

Between byte ends the slave only shifts (`rx` in, `tx` out, `bit_cnt`
counts). On the rising edge that completes a byte (the 8th, 16th, 24th, ...
edge of the transaction):

| Byte that just ended | The slave | Request on that edge |
|----------------------|-----------|----------------------|
| Command, write | `in_cmd`←0, `is_read`←0, `addr`←bits 3:0 | none |
| Command, read, address ≠ 7 | `in_cmd`←0, `is_read`←1, `addr` | **read** `addr` |
| Command, read, address 7 | same | **fetch** (stream head) |
| Write data byte | `wr_data`←`{wr_data[23:0], byte}`, `byte_idx`+1 | after the 4th byte: **write** `addr`, then `addr` advances |
| Dummy or data byte of a register read | `tx`←`rd_byte`, `byte_idx`+1 | when byte 3 (LSB) is loaded: **read** of the next address, which `addr` advances to |
| Stream: dummy or low byte (loads a high byte) | `tx`←`rd_data[31:24]`, `byte_idx`←1 | **pop**, if a pixel was already loaded in this transaction |
| Stream: high byte (loads the low byte) | `tx`←`rd_data[23:16]`, `byte_idx`←0, `sending_stream`←1 | **take** |

Note that the byte loaded into `tx` at a byte end is the one sent during the
*next* byte, which is why reads need the dummy byte.

### Stream: take and pop

A pixel is **taken** when its low byte is loaded (both bytes are now in the
slave). The clk domain marks it and loads the next pixel into `rd_data`.
The pixel is **popped** one byte later, when the next high byte is loaded,
because by then the master has clocked in all 16 bits. A take that is never
confirmed (CS_N rose part way through the pixel) is forgotten by the next
fetch, so that pixel is sent again from its high byte. Filler (0xFFFF) is
never taken or popped.

### The clock-domain crossing budget

A request made on rising edge rN is used by the slave on r(N+8): it loads
`tx` from `rd_data`, or (next request, next `wr_data` byte) changes the
fields. The clk domain acts on the 3rd clk edge after the toggle (2 flops +
edge detect: 2 to 3 clk periods, one more if the first flop goes
metastable); `spi_slave.v` budgets 4. So the hand-off needs
4 x T_clk < 8 x T_sck, that is **clk > SCK / 2**: at 50 MHz, 80 ns against
128 ns at 62.5 MHz SCK. `Host` answers after 80 ns (`HOST_LATENCY_NS`) and
checks that the fields have not changed by then.

## 2. Reading the waveform

Run `make TB=spi`, then open `test/tb_spi_slave.fst` with the layout (top of
this page). The four tiny tests are one after the other in the same file,
each starting with `rst_n` low. Zoom into one transaction at a time (in
GTKWave, type the times into the From/To boxes):

| Test | CS_N low | r1 | Requests on |
|------|----------|----|-------------|
| tiny_01_write | 100-756 ns | 116 ns | r40 = 740 ns |
| tiny_02_read, mode 0 | 920-1704 ns | 936 ns | r8 = 1048 ns, r40 = 1560 ns |
| tiny_02_read, mode 3 | 1812-2596 ns | 1828 ns | r8 = 1940 ns, r40 = 2452 ns |
| tiny_03_stream | 2704-3488 ns | 2720 ns | r8, r24, r32, r40, r48 = 2832, 3088, 3216, 3344, 3472 ns |

SCK is 62.5 MHz, so rN = r1 + 16 x (N - 1) ns. (These times are from the
current tests and move if tests are added; `rise_no` always shows N.)
`req_toggle` also drops to 0 when the next test resets the slave: that is
not a request.

| Group | Signals | What to look for |
|-------|---------|------------------|
| SPI pins | `cs_n` `sck` `mosi` `miso` | One transaction per `cs_n` low. MOSI changes while SCK is low; MISO changes on falling edges |
| Where in the transaction | `rise_no` `bit_cnt` `byte_end` `in_cmd` `byte_idx` | `rise_no` = N right after edge rN (the tables below). `byte_end` high = the next rising edge completes a byte |
| Receive | `rx` `rx_byte` | `rx_byte` just before a byte-end edge is the byte received |
| Command | `is_read` `addr` `stream` `reg_done` | Set on the 8th edge; `addr` steps after each register |
| Transmit | `rd_byte` `tx` `miso_q` `sending_stream` | `tx` loads `rd_byte` on byte ends, then shifts; `miso_q` = `tx[7]` from the falling edge |
| Requests | `req_toggle` `req_write` `req_addr` `req_take` `req_pop` `wr_data` | Each change of `req_toggle` is one request; read the fields right after it |
| From the clk domain | `rd_data` | Changes about 80 ns after a read, fetch or take (`Host`); must be settled by the next byte end |
| Resets | `rst_n` `frame_rst` | `frame_rst` is high whenever `cs_n` is high |

Rules of thumb:

1. Everything happens on rising SCK edges, except `miso_q`, which changes
   on falling edges.
2. Only byte ends decode anything. Find them with `byte_end`, or as
   `rise_no` = 8, 16, 24, ...
3. A request is a change of `req_toggle`, up *or* down. Then read
   `req_write`/`req_addr`/`req_take`/`req_pop` to see which request it was.
4. To follow one byte out, watch `tx`: it loads on a byte end and shifts
   left; MISO is its bit 7, half an SCK period later.

The tables below are the tiny tests as they run (from `make TB=spi
TRACE=1`). Values are those right after the edge. SCK is 62.5 MHz (16 ns).

### Write: `03 A1 B2 C3 D4` (tiny_01_write)

| Edges | MOSI byte | After the byte's last edge |
|-------|-----------|----------------------------|
| r1-r8 | `03` command | `in_cmd` 1→0, `is_read` 0, `addr` 3. No request |
| r9-r16 | `A1` | `wr_data` `xxxxxxa1`, `byte_idx` 1 |
| r17-r24 | `B2` | `wr_data` `xxxxa1b2`, `byte_idx` 2 |
| r25-r32 | `C3` | `wr_data` `xxa1b2c3`, `byte_idx` 3 |
| r33-r40 | `D4` | `wr_data` `a1b2c3d4`, `byte_idx` 0, `addr` 4. **Request: `req_toggle` 0→1, `req_write` 1, `req_addr` 3** |

MISO stays 0: `tx` is never loaded during a write. Inside the command byte,
bit by bit:

| Edge | MOSI (bit) | `bit_cnt` after | `rx` after | |
|------|------------|-----------------|------------|-|
| r1-r6 | 0 (bits 7-2) | 1-6 | X shifting out | |
| r7 | 1 (bit 1) | 7 | `01` | `byte_end` is now 1 |
| r8 | 1 (bit 0) | 0 | `03` | `rx_byte` = `{rx, mosi}` = `03` is decoded: `addr` 3 |

### Register read: `85 00 00 00 00 00` (tiny_02_read, mode 0)

`Host` holds register 5 = `0x50515253` (every register's byte k reads
`0x<addr><k>`, so each byte on MISO names its register and position).

| Edges | MISO sends | After the byte's last edge |
|-------|------------|----------------------------|
| r1-r8 | `00` | `is_read` 1, `addr` 5. **Request: read 5** (`req_toggle` 0→1, `req_write` 0, `req_addr` 5) |
| | | about 80 ns later (around r13): `rd_data` = `50515253` |
| r9-r16 (dummy) | `00` | `tx` ← `50`, `byte_idx` 1 |
| r17-r24 | `50` | `tx` ← `51`, `byte_idx` 2 |
| r25-r32 | `51` | `tx` ← `52`, `byte_idx` 3 |
| r33-r40 | `52` | `tx` ← `53`, `byte_idx` 0, `addr` 6. **Request: read 6** (`req_toggle` 1→0): fetched in case the burst goes on |
| | | about 80 ns later: `rd_data` = `60616263` |
| r41-r48 | `53` | `tx` ← `60`, register 6's MSB, which is only sent if the master keeps clocking |

How one byte leaves through MISO, at r16 to r20 (`0x50` = `0101 0000`):

| Time | Edge | What happens | `tx` | MISO |
|------|------|--------------|------|------|
| r16 | rising, `byte_end` = 1 | `tx` ← `rd_byte` = `50` | `50` | 0 |
| f16 | falling | `miso_q` ← `tx[7]` = 0 | `50` | 0 |
| r17 | rising | master samples 0 (bit 7); `tx` shifts | `a0` | 0 |
| f17 | falling | `miso_q` ← 1 | `a0` | 1 |
| r18 | rising | master samples 1 (bit 6) | `40` | 1 |
| f18 | falling | `miso_q` ← 0 | `40` | 0 |
| r19 | rising | master samples 0 (bit 5) | `80` | 0 |
| f19 | falling | `miso_q` ← 1 | `80` | 1 |
| r20 | rising | master samples 1 (bit 4); bits 3-0 follow as 0 | `00` | 1 |

### Stream read: `87 00 00 00 00 00` (tiny_03_stream)

`Host` FIFO before the transaction: `1234`, `A55A`, `0F0F`.

| Edges | MISO sends | After the byte's last edge | Request | `Host`, about 80 ns later |
|-------|------------|----------------------------|---------|---------------------------|
| r1-r8 | `00` | `is_read` 1, `addr` 7 | **fetch** (`req_toggle` 0→1, `req_addr` 7) | `rd_data` = `12340000` |
| r9-r16 (dummy) | `00` | `tx` ← `12`, `byte_idx` 1 | none (`sending_stream` 0) | |
| r17-r24 | `12` | `tx` ← `34`, `byte_idx` 0, `sending_stream` 1 | **take** (`req_take` 1) | `1234` taken; `rd_data` = `a55a0000` |
| r25-r32 | `34` | `tx` ← `a5`, `byte_idx` 1 | **pop** (`req_pop` 1) | `1234` confirmed sent, removed |
| r33-r40 | `a5` | `tx` ← `5a`, `byte_idx` 0 | **take** | `a55a` taken; `rd_data` = `0f0f0000` |
| r41-r48 | `5a` | `tx` ← `0f`, `byte_idx` 1 | **pop** | `a55a` removed. `0f0f` was loaded but not sent: it stays |

### Mode 3

SCK idles high. CS_N falls while SCK is high, so the first edge is a falling
edge, which loads `miso_q` from `tx[7]` (0). The transaction ends on a
rising edge (no falling edge after the last bit). Everything that happens on
rising edges is the same as in mode 0: tiny_02_read runs in both modes and
must give the same bytes and the same requests on the same edges.

## 3. Tests

### Tiny tests (done; plain `make` and CI run them)

| Test | Transaction | Checks |
|------|-------------|--------|
| `tiny_01_write` | `03 A1 B2 C3 D4` | MISO all 0; exactly one request: write to 3, on r40, `wr_data` = `A1B2C3D4` |
| `tiny_02_read` (mode 0, mode 3) | `85 00 00 00 00 00` | MISO `00 00 50 51 52 53`; requests: read 5 on r8, read 6 on r40 |
| `tiny_03_stream` | `87 00 00 00 00 00` with `1234 A55A 0F0F` waiting | MISO `00 00 12 34 A5 5A`; fetch r8, take r24, pop r32, take r40, pop r48; `1234` and `A55A` confirmed sent, `0F0F` left |

Every test also gets `Host`'s checks on every request: take and pop never
both set, no take/pop with a write or with an address other than 7, at
least 8 SCK edges between requests, and the fields unchanged when `Host`
reads them 80 ns later. `rd_data` starts as X (like the chip's
`spi_rd_data`, which has no reset), so if the slave ever sent it before a
request had loaded it, the master would read X and fail.

To check that the tiny tests can fail, each of these one-line bugs was put
into a copy of `spi_slave.v`:

| Deliberate bug | Caught by |
|----------------|-----------|
| Write request after 3 data bytes (`reg_done` = `byte_idx == 2`) | tiny_01, tiny_02 |
| MISO changes on the rising edge | tiny_02 (both modes), tiny_03 |
| Pop on the first pixel too (no `sending_stream` check) | tiny_03 |
| Read prefetch of the same address instead of the next | tiny_02 |
| Take on the high byte instead of the low byte | tiny_03 |
| `wr_data` also shifts in the command byte | not caught, and cannot be: `wr_data` is only read at a write request, after 4 data bytes have pushed the command byte out |

### Full tests (planned, `FULL=1`): to agree on before writing

Each runs in mode 0 and mode 3, with `Host`'s checks, and is still at the
unit level (no chip).

| # | Test | What it checks |
|---|------|----------------|
| S1 | Command decode | Every address 0-15, read and write; command bits 6:4 ignored |
| S2 | Write bursts | N registers per transaction: a write request every 32 bits (r40, r72, ...), addresses +1, 15 → 0 wrap, a burst reaching 7 stays at 7 |
| S3 | Read bursts | From every start address: consecutive registers, the prefetch on each LSB load, 15 → 0 wrap, 6 → 7 continues as a stream with no dummy byte |
| S4 | Aborted transactions | CS_N high after every bit count 1-47 for writes and reads: no request for an incomplete register, and the next transaction is byte-aligned |
| S5 | Stream | Many pixels; filler while the FIFO is empty and when it runs dry part way; pixels arriving mid-read; CS_N high at every bit of a pixel (resent next time); a pop on the very last edge survives CS_N |
| S6 | CS_N edge cases | SCK and MOSI toggling while CS_N is high do nothing; back-to-back transactions with minimum CS_N high time |
| S7 | Reset | `rst_n` low in the middle of a transaction: framing and request registers reset, no spurious request afterwards |
| S8 | Speeds | SCK 1 to 100 MHz with `Host` latency scaled; same requests and data |
| S9 | Timing contract | Sweep `Host` latency: reads are right while `rd_data` arrives before the 8th edge after the request, and stale after it (shows exactly where the slave samples) |
| S10 | Random | Random transactions (type, address, length, abort point, mode) against `Host` |

What `Host` does not model (the register clamps and masks, gamepad-mode
write lock, the real FIFO and frame) belongs to the top-level test bench.

## 4. Gaps found

1. **SCK is not a clock for the hardening flow, so no SPI timing is
   checked.** `src/config.json` sets `CLOCK_PORT` to `clk` only, with no SDC
   for SCK (`uio_in[3]`). The latest harden log reports "There are 68
   unclocked register/latch pins", and `spi_slave.v` has exactly 68 flops.
   So SCK gets no clock tree, and no setup or hold check covers any SPI
   path or the clock-crossing paths: the log's "No hold violations found"
   does not include them. Shift registers (`rx`, `tx`, `wr_data`) on an
   unbalanced clock net are where hold violations typically appear. No
   simulation (RTL or unit-delay gate level) can see this. The fix is a
   custom SDC with SCK as a clock, asynchronous to `clk` (the Tiny Tapeout
   FAQ linked in `config.json` describes it). This is the one to fix
   before tapeout.
2. **Old-frame pixels after a gamepad restart** (found here, belongs to the
   top-level bench). A frame start clears the FIFO, `taken` and `rd_valid`,
   but not `spi_rd_data`, and the slave may already hold a byte in `tx`. A
   scratch probe on the RTL chip (4x3 view; gamepad Start latched at swept
   times during an 8-pixel stream read) reproduced it. A restart during the
   dummy byte sent old pixel `0x1a` entirely after the restart. A restart
   during a low byte sent the next old pixel, `0x18`, entirely after it.
   FRAME_IRQ_N also stays low across a restart, so in gamepad mode the host
   has no way to find the new frame's first pixel. SPI mode is not affected:
   the ctrl write is its own transaction, and the next stream read's fetch
   reloads `rd_data`. One possible fix is a frame-start marker word in the
   stream (pixels are at most `0x400`, so e.g. `0xFFFE` is free). Chip test
   7b (`test_07b_known_issue_restart_during_stream`) reproduces it as an
   expected failure, and `docs/info.md` lists it as a known limitation.
3. **The clock crossing assumes clk > SCK / 2 and cannot detect a
   violation.** There is no acknowledge: with a slower `clk` or faster SCK,
   reads return stale data and writes may use the next request's fields,
   silently. S9 pins the budget down. `docs/info.md` states the rule
   (`clk` > SCK / 2), but nothing in the design checks it.
4. **62.5 MHz in mode 0 is tight on MISO.** MISO changes on the falling edge
   and the master samples on the next rising edge: 8 ns for clock-to-output,
   the Tiny Tapeout mux and pads, the board and the RP2040's input.
   `docs/info.md` says the pads are a separate limit; until it is measured,
   it is worth giving a conservative SCK. ("SCK up to 100 MHz" only holds
   for the clock crossing, given gap 1.)
5. **Write bursts also stop at address 7** (`addr_inc` holds 7 for writes
   too): a burst from 0 drops everything after ctrl, so `jx`/`jy` cannot
   be written in the same burst. `docs/info.md` now says so, next to the
   read burst turning into a stream read at 7.
6. **Every register read prefetches the next register** when its LSB is
   loaded. A read of 6 therefore issues a stream fetch. It is harmless (a
   fetch never consumes a pixel), and shows up in waveforms as an extra
   request. The SPI page of the project wiki describes it.
7. **Reset and modes.** `rst_n` (synchronous to `clk`) is an asynchronous
   reset in the SCK domain whose release is not synchronized to SCK: do not
   clock SPI while `rst_n` is low or being released. SPI modes 1 and 2 are
   not supported and give wrong data without any error.
