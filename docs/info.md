<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

The design renders an 800 x 480 pixel image of the Mandelbrot set, one escape
iteration count per pixel. The frame centre c = cx + cy*i is moved around the
plane with an SNES-style controller connected through the Tiny Tapeout Gamepad
Pmod on `ui_in[6:4]`, and Start renders the frame.

The centre is held internally as two signed Q4.28 values and starts at 0 + 0i
after reset. Each press of Up or Down adds or subtracts `step` from cy; each
press of Right or Left does the same for cx. `step` is 1342177 in Q4.28
(approximately 0.005) after reset, and is also the distance between
neighbouring pixels, so one press moves the image by one pixel. X halves `step`
(zoom in) and B doubles it (zoom out); halving rounds down, and a press that
would take `step` below 1 or above 2^30 does nothing. A doubles the number of
escape iterations per pixel and Y halves it, from 16 after reset, within 1 to
1024 (`max_iter` is a 10-bit register that holds the number of
iterations minus 1). A press is counted when a button changes from released to pressed, so
holding a button acts only once. Opposite directions, X and B, or A and Y
pressed in the same report cancel out, Select switches between the
Mandelbrot set and a Julia set (below), and L and R are ignored.

### Julia mode

Both fractals iterate z -> z^2 + c and colour a pixel by the iteration in
which z leaves the box |x| <= 2, |y| <= 2. For the Mandelbrot set (the mode
after reset) z starts at 0 and c is the pixel. For a Julia set z starts at
the pixel and c is the Julia constant J = jx + jy*i, the same for the whole
frame.

Select toggles between the two. Entering Julia mode copies the current frame
centre (including a D-pad move in the same report) into J and leaves the view
where it is. A Julia set looks like the Mandelbrot set around the point it
was taken from, so the frame first shows that similarity; zoom out (B) to see
the whole set. Leaving Julia mode keeps J and the view. Select stops a
running frame like the other buttons, and Start in the same report renders
the new mode. J is stored with the core's precision (signed Q4.24), so the
low 4 bits of the centre are dropped.

In Julia mode the core starts from the pixel, so a pixel outside the escape
box escapes at once: it takes a single core cycle and is reported as
iteration 1, the same as a point that escapes in the first iteration.
Otherwise the iteration count and timing are as for the Mandelbrot set.

All coordinate arithmetic is two's-complement Q4.28, so the plane wraps
around at +/-8 (modulo 16): moving past +8 continues from -8, and a frame
that extends past either edge continues from the opposite one. Every pixel
is exactly at cx + (col - width/2) * step, cy + (row - height/2) * step
(width/2 and height/2 rounded down), taken modulo 16 into [-8, 8).

The gamepad receiver (`src/gamepad_pmod.v`) synchronizes the Pmod's latch,
clock and data signals to `clk` and shifts in the serial report. It keeps the
last 12 bits before each latch pulse, which belong to controller 1; a second
controller is ignored. A report of all ones means no controller is connected
and reads as no buttons pressed.

Pressing Start scans a frame of `width` x `height` pixels (registers set to
800 and 480 at reset) row by row: x runs from cx - 400 * step to
cx + 399 * step along a row, and y from cy - 240 * step for the first row to
cy + 239 * step for the last. When the frame is finished, or a D-pad press
moves the centre, or X/B/A/Y changes `step` or the iterations, the scan stops
and waits for the next Start press. Start during a frame restarts it; Start
and a D-pad, X/B or A/Y press in the same report render with the change. The
left edge of each row is found without a multiplier by subtracting `step` from cx 400 times, which takes 402 cycles per
row and overlaps the last pixel of the previous row.

The top 28 bits of each pixel coordinate (signed Q4.24) are evaluated by a
sequential Mandelbrot core with a single radix-4 (Booth) shift-add multiplier
that takes 30 clock cycles per iteration (two 28 x 28 multiplications of 15
cycles each). The core reads the iteration count when it starts a pixel. It
stops as soon as the point escapes: a pixel takes one load cycle plus 30
cycles per iteration up to its escape (the new y is known half way through an
iteration, the new x at its end), and points inside the set run all N
iterations (30 * N + 1 cycles). Frame time therefore depends on the view: the
reset 800 x 480 view (16% inside) takes about 1.3 s at 50 MHz with 16
iterations, 5.6 s with 128 and 38 s with 1024, while a view that is mostly
inside the set approaches the worst case of 3.7 s, 30 s and 3.9 minutes.

With 24 fraction bits, the pixel spacing at 4096x zoom (12 X presses) is
still about 20 core LSBs, the same ratio as the reset view had with the
earlier Q4.12 core, so frames stay clean to about 8192x and usable to about
16384x. Beyond that, neighbouring pixels round to the same or unevenly spaced
core coordinates and the image smears.

The pixels are only output through the SPI pixel stream (below), in both
modes. Each pixel is
16 bits: the escape iteration, or zero when the point remained bounded
through all iterations. A low `rst_n` synchronously clears the coordinates,
the scan, the core and the stream.

### Frame interrupt

`uo_out[0]` (`FRAME_IRQ_N`) is an active-low frame interrupt, in both modes.
It is high after reset and while no frame is rendering. It goes low on the
clock edge that accepts a frame start (a Start press in gamepad mode, or a
`ctrl` write with bit 0 set in SPI mode) and goes back high once the frame
has ended and its last pixel has been read: one clock after the `ctrl` busy
bit is 0 and the stream FIFO is empty. The frame ends when its last pixel
has been computed, or when it is stopped (any view change, or a `ctrl`
write with bit 0 clear); after a stop, the pixels already in the FIFO and
the one that was running still have to be read. A pixel counts as read
once its low byte has been clocked out, so the rise comes 4 clocks after the
last SCK edge of the stream read that empties the FIFO. A restart during a
frame keeps it low. The other dedicated outputs, `uo_out[7:1]`,
are unused and stay 0.

### SPI mode

`ui_in[7]` (`SPI_MODE`) selects what controls the view: 0 for the gamepad (as
above), 1 for SPI. In SPI mode the gamepad is ignored and the frame registers
are written over SPI. In gamepad mode SPI writes are ignored. In both modes
every register can be read over SPI and the pixels are streamed over SPI.
The registers keep their values across a mode change, so a view found with
the gamepad can be read over SPI after switching. Change the mode only while
no frame is rendering.

The SPI slave (`src/spi_slave.v`) uses the Pmod SPI pinout on the
bidirectional pins: `uio[0]` CS_N, `uio[1]` MOSI, `uio[2]` MISO, `uio[3]`
SCK. It works in SPI mode 0 or mode 3 without configuration: MOSI is sampled
on the rising SCK edge, MISO changes on the falling edge, MSB first. MISO is
only driven while CS_N is low. The shift registers are clocked by SCK itself,
so the SPI clock does not depend on the system clock: the RP2040's fastest
SPI master clock (62.5 MHz, half of the 125 MHz peripheral clock) works, and
the register hand-over to the system clock only needs `clk` > SCK / 2
(SCK up to 100 MHz with the 50 MHz clock). How fast the Tiny Tapeout I/O pads
and multiplexer can run is a separate limit.

CS_N must stay low for a whole transaction. A transaction starts with a
command byte: bit 7 is 1 for a read and 0 for a write, bits 3:0 are the
register address and bits 6:4 should be 0. A write follows with 4 data bytes
per register; a read follows with one dummy byte and then 4 data bytes per
register. Values are 32 bits, MSB first, and a transaction may continue with
the next address after each 4 bytes (burst; after 15 it wraps to 0, and
a stream read stays at 7). MISO sends 0 during the command
and dummy bytes and during writes.

| Address | Register | Description |
|---------|----------|-------------|
| 0 | `cx` | Frame centre, real part, signed Q4.28 |
| 1 | `cy` | Frame centre, imaginary part, signed Q4.28 |
| 2 | `step` | Distance between pixels, signed Q4.28 (1342177 after reset). Writes are clamped to 1 .. 2^30: zero and negative values store 1, larger values store 2^30 |
| 3 | `max_iter` | Escape iterations minus 1, bits 9:0: 0 to 1023 means 1 to 1024 iterations (15, i.e. 16 iterations, after reset). Every value is valid |
| 4 | `width` | Frame width in pixels, bits 10:0, up to 2047 (800 after reset). Writing 0 stores 1 |
| 5 | `height` | Frame height in pixels, bits 10:0, up to 2047 (480 after reset). Writing 0 stores 1 |
| 6 | `ctrl` | Write bit 0: 1 starts a frame, 0 stops it; bit 1 selects the fractal, 0 Mandelbrot, 1 Julia (every `ctrl` write sets it). Read: bit 0 busy, bit 1 SPI mode, bit 2 Julia, bits 10:8 pixels waiting in the stream FIFO (0 to 4) |
| 7 | `stream` | Read only: pixel stream |
| 8 | `jx` | Julia constant, real part, signed Q4.28 (0 after reset). Bits 3:0 are not stored and read as 0 |
| 9 | `jy` | Julia constant, imaginary part, likewise |
| 10-15 | | Reserved: read as `ctrl`, writes are ignored |

Writing any of registers 0 to 5, 8 or 9 stops a running frame, as the
gamepad buttons do; write `ctrl` = 1 (Mandelbrot) or 3 (Julia) to render
with the new values. Writes only act in SPI mode. A start clears
the stream, and a pixel that was still running from an earlier frame is
dropped, so the stream after a start begins with the new frame's first pixel.
A pixel that is running when `jx`, `jy` or the fractal changes is dropped
too, because it would have used two different values of c; after any other
stop the running pixel still finishes and is streamed.

Reading address 7 (command `0x87`, then the dummy byte) returns two bytes
per pixel (16 bits, MSB first), in scan order, for as long as CS_N stays low.
Each pixel is the escape iteration, or 0 for a pixel that stayed bounded.
0xFFFF means no pixel was ready yet; since a pixel is at most 1024 it
is never a pixel value, and the next two bytes try again. Finished pixels
wait in a 4-entry FIFO. A new pixel only starts when there is room for its
result, so a slow reader (or none) pauses the frame instead of losing
pixels. A pixel only leaves the FIFO once both of its bytes have been sent;
one that was being sent when CS_N went high is sent again, from its high
byte, by the next stream read, so read whole pixels (an even number of
bytes). The master can either read fixed-size blocks and drop the 0xFFFF
words, or read `ctrl` and then read exactly as many pixels as bits 10:8 say
are ready.

## How to test

### Gamepad mode (`ui_in[7]` = 0)

Connect the Gamepad Pmod to the input Pmod header with a controller in port 1,
and an SPI master to `uio[3:0]` to read the pixels (as in SPI mode below,
but without writing any registers). After reset nothing is rendered. Press
Start: the first pixel, at (-2.0, -1.2), is ready about 467 clock cycles
later, and then a new pixel every 65 cycles while the master keeps reading
the stream. Move the centre with the D-pad, zoom with X (in) and B (out),
change the iterations with A (double) and Y (halve), and press Start again
to render the new view. Press Select (and Start) to render the Julia set of
the current centre, zoom out with B to see all of it, and press Select again
to return to the Mandelbrot set.

### SPI mode (`ui_in[7]` = 1)

Connect an SPI master such as an RP2040 to `uio[3:0]`. On the RP2040's SPI
peripheral, use mode 0 with CS_N driven as a GPIO, or mode 3 (CPOL = 1,
CPHA = 1) with the hardware chip select: in mode 0 the RP2040's hardware chip
select goes high between frames, which would end each transaction after one
byte. An example in MicroPython, with CS_N on a GPIO:

```python
from machine import SPI, Pin
spi = SPI(0, baudrate=62_500_000, polarity=0, phase=0)
cs = Pin(17, Pin.OUT, value=1)

def write(addr, *values):
    cs(0)
    spi.write(bytes([addr]) + b"".join(v.to_bytes(4, "big") for v in values))
    cs(1)

def read_stream(n):
    """Read n stream words; return the pixels (0xFFFF filler dropped)."""
    cs(0)
    spi.write(b"\x87\x00")             # Stream read command and dummy byte.
    data = spi.read(2 * n)
    cs(1)
    words = (int.from_bytes(data[i:i + 2], "big") for i in range(0, 2 * n, 2))
    return [w for w in words if w != 0xFFFF]

def q4_28(x):
    return round(x * (1 << 28)) & 0xFFFFFFFF

# 320 x 240 pixels centred on -0.5 + 0i, step 0.01, 64 iterations
# (max_iter = 63), then start.
write(0, q4_28(-0.5), 0, q4_28(0.01), 63, 320, 240)
write(6, 1)
pixels = []
while len(pixels) < 320 * 240:
    pixels += read_stream(128)

# The Julia set of c = -0.8 + 0.156i in the same view.
write(8, q4_28(-0.8), q4_28(0.156))
write(6, 3)                             # Start, Julia.
```

To know when a frame is complete without polling `ctrl`, connect
`uo_out[0]` (`FRAME_IRQ_N`) to a GPIO interrupt: it goes low when the frame
starts and rises once every pixel of the frame has been read from the
stream. The FIFO holds only 4 pixels, so a frame only progresses while the
stream is being read: keep reading it until the rising edge.

## External hardware

[Gamepad Pmod](https://store.tinytapeout.com/products/Gamepad-Pmod-p741891425)
with an SNES-style controller, on the input Pmod (`ui_in[4]` latch, `ui_in[5]`
clock, `ui_in[6]` data), for gamepad mode. Optionally, a GPIO interrupt input
on `uo_out[0]` (`FRAME_IRQ_N`). For SPI mode, an SPI master (for
example the RP2040 on the Tiny Tapeout demo board) on the bidirectional Pmod
(`uio[0]` CS_N, `uio[1]` MOSI, `uio[2]` MISO, `uio[3]` SCK), and `ui_in[7]`
high. The SPI master is needed in gamepad mode too, to read the pixels.
