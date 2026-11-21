<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

The design calculates the Mandelbrot escape iteration for a complex coordinate
c = cx + cy*i. The coordinate is moved around the plane with an SNES-style
controller connected through the Tiny Tapeout Gamepad Pmod on `ui_in[6:4]`.

Both coordinates are held internally as signed Q4.28 values and start at
0 + 0i after reset. Each press of Up or Down adds or subtracts `step` from cy;
each press of Right or Left does the same for cx. `step` is 671089 in Q4.28,
approximately 0.0025. A press is counted when a button changes from released to
pressed, so holding a button moves the coordinate only once. Opposite
directions pressed in the same report cancel out, other buttons are ignored,
and the coordinates wrap around at +/-8.

The gamepad receiver (`src/gamepad_pmod.v`) synchronizes the Pmod's latch,
clock and data signals to `clk` and shifts in the serial report. It keeps the
last 12 bits before each latch pulse, which belong to controller 1; a second
controller is ignored. A report of all ones means no controller is connected
and reads as no buttons pressed.

The top 16 bits of each coordinate (signed Q4.12) are evaluated by a sequential
Mandelbrot core with a single shared multiplier that takes two clock cycles per
iteration. It runs free: whenever it is idle it latches the current
coordinates, spends one load cycle plus 32 iteration cycles on them (always 16
iterations, even if the point escapes earlier), then starts on the coordinates
present at that time. A new result is therefore produced every 33 clock cycles.

The output `uo_out` is registered and holds the escape iteration of the last
finished point, or zero when that point remained bounded through 16 iterations.
A low `rst_n` synchronously clears the coordinates, the core and the output.
`uio_in` and the other `ui_in` pins are unused, and all bidirectional pins are
inputs (`uio_oe` is zero).

## How to test

Connect the Gamepad Pmod to the input Pmod header with a controller in port 1,
and run the design at its 2 MHz clock. After reset `uo_out` is 0, since 0 + 0i
is inside the set. Press Right 200 times to reach 0.5 + 0i: `uo_out` changes to
5 within about 70 clock cycles of the last press.

## External hardware

[Gamepad Pmod](https://store.tinytapeout.com/products/Gamepad-Pmod-p741891425)
with an SNES-style controller, on the input Pmod (`ui_in[4]` latch, `ui_in[5]`
clock, `ui_in[6]` data).
