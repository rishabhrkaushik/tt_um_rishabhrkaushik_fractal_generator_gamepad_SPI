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
press of Right or Left does the same for cx. `step` is 134218 in Q4.28
(approximately 0.0005) after reset, and is also the distance between
neighbouring pixels, so one press moves the image by one pixel. X halves `step`
(zoom in) and B doubles it (zoom out); halving rounds down, and a press that
would take `step` below 1 or above 2^30 does nothing. A press is counted when a
button changes from released to pressed, so holding a button acts only once.
Opposite directions, or X and B, pressed in the same report cancel out, other
buttons are ignored, and the coordinates wrap around at +/-8.

The gamepad receiver (`src/gamepad_pmod.v`) synchronizes the Pmod's latch,
clock and data signals to `clk` and shifts in the serial report. It keeps the
last 12 bits before each latch pulse, which belong to controller 1; a second
controller is ignored. A report of all ones means no controller is connected
and reads as no buttons pressed.

Pressing Start scans a frame of `width` x `height` pixels (registers set to
800 and 480 at reset) row by row: x runs from cx - 400 * step to
cx + 399 * step along a row, and y from cy - 240 * step for the first row to
cy + 239 * step for the last. When the frame is finished, or a D-pad press
moves the centre, or X/B changes `step`, the scan stops and waits for the next
Start press. Start during a frame restarts it; Start and a D-pad or X/B press
in the same report render with the moved centre or new step. The left edge of each row is found without a
multiplier by subtracting `step` from cx 400 times, which takes 402 cycles per
row and overlaps the last pixel of the previous row.

The top 16 bits of each pixel coordinate (signed Q4.12) are evaluated by a
sequential Mandelbrot core with a single shared multiplier that takes two clock
cycles per iteration. Each pixel takes one load cycle plus 32 iteration cycles
(always 16 iterations, even if the point escapes earlier), so a new result is
produced every 33 clock cycles within a row. A full frame takes about 12.9
million cycles, or about 6.4 s at 2 MHz.

The output `uo_out` is registered and holds the escape iteration of the last
finished pixel, or zero when that pixel remained bounded through 16 iterations.
It keeps its value while no frame is being rendered. A low `rst_n`
synchronously clears the coordinates, the scan, the core and the output.
`uio_in` and the other `ui_in` pins are unused, and all bidirectional pins are
inputs (`uio_oe` is zero).

## How to test

Connect the Gamepad Pmod to the input Pmod header with a controller in port 1,
and run the design at its 2 MHz clock. After reset `uo_out` is 0 and nothing is
rendered. Press Start: after 435 clock cycles `uo_out` shows the first pixel,
at (-0.2, -0.12), and then a new pixel every 33 cycles. Move the centre with the
D-pad, zoom with X (in) and B (out), and press Start again to render the new
view.

## External hardware

[Gamepad Pmod](https://store.tinytapeout.com/products/Gamepad-Pmod-p741891425)
with an SNES-style controller, on the input Pmod (`ui_in[4]` latch, `ui_in[5]`
clock, `ui_in[6]` data).
