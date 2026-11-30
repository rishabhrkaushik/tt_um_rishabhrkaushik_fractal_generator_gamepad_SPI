/*
 * Copyright (c) 2024 Your Name
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

module tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  // Control mode, from ui_in[7] (synchronized): 0 = gamepad, 1 = SPI. It only
  // selects what controls the view: in gamepad mode SPI writes are ignored,
  // in SPI mode gamepad presses are. In both modes the pixels are only output
  // through the SPI stream, and every register can be read over SPI.
  // Registers keep their values across a mode change. Change it only while
  // no frame is rendering and no gamepad report is being applied (pad_busy).
  reg [1:0] mode_sync;
  wire spi_mode = mode_sync[1];

  // Gamepad Pmod on ui_in[4] (latch), ui_in[5] (clk) and ui_in[6] (data).
  wire pad_start;
  wire pad_select;
  wire pad_up;
  wire pad_down;
  wire pad_left;
  wire pad_right;
  wire pad_x;
  wire pad_b;
  wire pad_a;
  wire pad_y;

  gamepad_pmod_single gamepad (
    .clk(clk),
    .rst_n(rst_n),
    .pmod_latch(ui_in[4]),
    .pmod_clk(ui_in[5]),
    .pmod_data(ui_in[6]),
    .b(pad_b),
    .y(pad_y),
    .select(pad_select),
    .start(pad_start),
    .up(pad_up),
    .down(pad_down),
    .left(pad_left),
    .right(pad_right),
    .a(pad_a),
    .x(pad_x),
    .l(),
    .r(),
    .is_present()
  );

  // A press is a 0 -> 1 change of a button in the latched gamepad report.
  // Holding a button acts once; repeated reports with the button still held
  // do not act again. Presses are ignored in SPI mode. While a report is
  // still being applied (pad_busy, see the report sequence below) pad_prev
  // is frozen and no press acts, so a button pressed meanwhile acts as soon
  // as it is done.
  // {select, y, a, b, x, start, up, down, left, right} from the last cycle
  // that was not busy.
  reg [9:0] pad_prev;
  wire pad_busy;
  wire pad_en = !spi_mode && !pad_busy;
  wire select_pressed = pad_en && pad_select && !pad_prev[9];
  wire y_pressed     = pad_en && pad_y     && !pad_prev[8];
  wire a_pressed     = pad_en && pad_a     && !pad_prev[7];
  wire b_pressed     = pad_en && pad_b     && !pad_prev[6];
  wire x_pressed     = pad_en && pad_x     && !pad_prev[5];
  wire start_pressed = pad_en && pad_start && !pad_prev[4];
  wire up_pressed    = pad_en && pad_up    && !pad_prev[3];
  wire down_pressed  = pad_en && pad_down  && !pad_prev[2];
  wire left_pressed  = pad_en && pad_left  && !pad_prev[1];
  wire right_pressed = pad_en && pad_right && !pad_prev[0];

  // Report sequence. The D-pad pans the view by about an eighth of the
  // frame: up/down move cy by height/8 steps and right/left move cx by
  // width/8 steps (the size shifted right by 3, at least one step). The
  // steps are taken one per cycle on the shared adder (see below), so a pan
  // needs no multiplier and is always a whole number of pixels. A report
  // therefore acts over several cycles:
  //   press cycle: A/Y change max_iter, cy takes its first step;
  //   then:        cy takes its remaining steps, then cx takes its steps;
  //   last cycle:  X/B change step, Select toggles Julia mode and Start
  //                starts the frame. This is the cycle of the last cx step,
  //                or without a cx pan the cycle after the press cycle or
  //                after the last cy step.
  // Both pans of a diagonal press therefore use the old step, and Start
  // renders the moved centre with the new step and mode. With a 15 x 15
  // frame or smaller every pan is one step: cy moves in the press cycle, cx
  // and the rest one cycle later. At the largest size (2047 / 8 = 255 steps
  // per axis) a diagonal press takes 510 cycles.
  reg       pan_y;        // cy steps after the press cycle remain.
  reg       pan_y_down;   // Their direction: down (subtract the step).
  reg       tail;         // The report's cx pan and last cycle are pending.
  reg       pan_x;        // The tail pans cx ...
  reg       pan_x_left;   // ... to the left (subtract the step).
  reg [7:0] pan_cnt;      // Steps taken so far on the axis that is panning.
  reg       halve_pend;   // For the last cycle: X (without B),
  reg       double_pend;  // B (without X),
  reg       select_pend;  // Select,
  reg       start_pend;   // Start.
  assign pad_busy = pan_y || tail;

  // SPI slave on the bidirectional Pmod (Pmod SPI pinout): uio[0] CS_N,
  // uio[1] MOSI, uio[2] MISO, uio[3] SCK. See spi_slave.v for the protocol.
  // Register map (32 bits each, MSB first):
  //   0 cx        signed Q4.28 frame centre, real part
  //   1 cy        signed Q4.28 frame centre, imaginary part
  //   2 step      signed Q4.28 distance between pixels; writes are clamped
  //               to 1 .. 2^30 (zero and negative values store 1), the
  //               range the gamepad keeps it in
  //   3 max_iter  escape iterations minus 1, bits 9:0: 0 .. 1023 means
  //               1 .. 1024 iterations (every value is valid)
  //   4 width     bits 10:0; writes of 0 store 1
  //   5 height    bits 10:0; writes of 0 store 1
  //   6 ctrl      write bit 0: 1 starts a frame (clears the stream), 0 stops
  //               it; bit 1: fractal, 0 Mandelbrot, 1 Julia. Read: bit 0
  //               busy (frame or its last pixel still running), bit 1 SPI
  //               mode, bit 2 Julia, bits 10:8 pixels in the stream FIFO.
  //   7 stream    read only: 16 bits (2 bytes, MSB first) per pixel, 0xFFFF
  //               when none is ready.
  //   8 jx        signed Q4.28 Julia constant, real part; bits 3:0 are not
  //               stored (read as 0)
  //   9 jy        signed Q4.28 Julia constant, imaginary part, likewise
  //   10..15      read as ctrl; writes are ignored
  // Writes to registers 0..5, 8 and 9 stop a running frame, like gamepad
  // changes.
  // Writes only act in SPI mode; reads (including the stream) work in both.
  wire        spi_req_toggle;
  wire        spi_req_write;
  wire [3:0]  spi_req_addr;
  wire        spi_req_take;
  wire        spi_req_pop;
  wire [31:0] spi_wr_data;
  reg  [31:0] spi_rd_data;
  wire        spi_miso;

  spi_slave spi (
    .rst_n(rst_n),
    .cs_n(uio_in[0]),
    .sck(uio_in[3]),
    .mosi(uio_in[1]),
    .miso(spi_miso),
    .req_toggle(spi_req_toggle),
    .req_write(spi_req_write),
    .req_addr(spi_req_addr),
    .req_take(spi_req_take),
    .req_pop(spi_req_pop),
    .wr_data(spi_wr_data),
    .rd_data(spi_rd_data)
  );

  // Two-flop synchronizer plus edge detection: one spi_req pulse per request.
  // The request fields and wr_data are stable for 8 SCK periods after the
  // toggle, longer than this takes.
  reg [2:0] req_sync;
  wire spi_req  = req_sync[2] != req_sync[1];
  wire spi_wr   = spi_req && spi_req_write && spi_mode;
  wire spi_rd   = spi_req && !spi_req_write;
  wire wr_cx    = spi_wr && spi_req_addr == 4'd0;
  wire wr_cy    = spi_wr && spi_req_addr == 4'd1;
  wire wr_step  = spi_wr && spi_req_addr == 4'd2;
  wire wr_iter  = spi_wr && spi_req_addr == 4'd3;
  wire wr_width = spi_wr && spi_req_addr == 4'd4;
  wire wr_hght  = spi_wr && spi_req_addr == 4'd5;
  wire wr_ctrl  = spi_wr && spi_req_addr == 4'd6;
  wire wr_jx    = spi_wr && spi_req_addr == 4'd8;
  wire wr_jy    = spi_wr && spi_req_addr == 4'd9;
  wire spi_param_wr = spi_wr && (spi_req_addr <= 4'd5 || wr_jx || wr_jy);
  // A step of 0 would render every pixel at the centre and a negative one a
  // mirrored frame, so writes saturate to the gamepad's 1 .. 2^30 instead.
  wire wr_step_low  = spi_wr_data[31] || spi_wr_data[30:0] == 31'd0;
  wire wr_step_high = spi_wr_data[30] && spi_wr_data[29:0] != 30'd0;
  wire signed [31:0] wr_step_value = wr_step_low  ? 32'sd1 :
                                     wr_step_high ? 32'sh40000000 :
                                     spi_wr_data;
  // A size of 0 would make the "last column/row" compare against -1 and
  // scan 2048 columns or rows, so writes of 0 store 1.
  wire [10:0] wr_width_value = spi_wr_data[10:0] == 11'd0 ? 11'd1 :
                               spi_wr_data[10:0];
  wire [10:0] wr_hght_value  = spi_wr_data[10:0] == 11'd0 ? 11'd1 :
                               spi_wr_data[10:0];

  // Frame size in pixels, 1 .. 2047 x 1 .. 2047 (SPI writes of 0 store 1).
  reg [10:0] width;
  reg [10:0] height;

  // Report sequence (see above). cy steps in the press cycle (move_y_first)
  // and while pan_y is set; the tail follows: cx steps while pan_x is set,
  // and tail_last is the report's last cycle. pan_len is the length of the
  // pan that is stepping; the step that brings pan_cnt + 1 up to it is the
  // last (also when the size is below 8 and pan_len is 0: one step).
  wire move_y_first = up_pressed != down_pressed;
  wire move_y       = move_y_first || pan_y;
  wire tail_now     = tail && !pan_y;
  wire move_x       = tail_now && pan_x;
  wire [7:0] pan_len  = move_y ? height[10:3] : width[10:3];
  wire       pan_last = {1'b0, pan_cnt} + 9'd1 >= {1'b0, pan_len};
  wire       tail_last = tail_now && (!pan_x || pan_last);

  // Coordinate increment, signed Q4.28, 327 * 2^12 = 0x147000 (0.0049896)
  // after reset: 0.005 rounded down to a multiple of 2^12, so the 800 x 480
  // frame lies within +/-2, +/-1.2 and 12 halvings are exact (327 = 4096x
  // zoom), and doubling back returns exactly to the reset value. It is the
  // distance between pixels, and so the distance of each step of a D-pad
  // pan. X halves it (zoom in) and B doubles it (zoom out), one press at a
  // time. It stays within 1 .. 2^30 so it never reaches zero or turns
  // negative; a press that would leave that range does nothing, and SPI
  // writes are clamped to it. X and B in the same report cancel out.
  reg signed [31:0] step;
  wire step_halve  = tail_last && halve_pend && step[31:1] != 31'd0;
  wire step_double = tail_last && double_pend && !step[30];
  wire step_change = step_halve || step_double;
  wire signed [31:0] step_next = wr_step     ? wr_step_value :
                                 step_halve  ? step >>> 1 :
                                 step_double ? step <<< 1 : step;

  // Escape iterations per pixel minus 1: max_iter = N - 1 for N = 1 .. 1024
  // iterations, 16 (max_iter 15) after reset. A doubles N and Y halves it,
  // one press at a time, within 1 .. 1024 (always a power of two, unless SPI
  // set another value); a press that would leave that range, or halve an odd
  // N, does nothing. In the N - 1 encoding doubling is (m << 1) | 1, and
  // halving is m >> 1, allowed when m is odd (N even). A and Y in the same
  // report cancel out. The core reads it throughout a pixel.
  reg [9:0] max_iter;
  wire iter_double = a_pressed && !y_pressed && !max_iter[9];
  wire iter_halve  = y_pressed && !a_pressed && max_iter[0];
  wire iter_change = iter_double || iter_halve;
  wire [9:0] max_iter_next = wr_iter     ? spi_wr_data[9:0] :
                             iter_double ? {max_iter[8:0], 1'b1} :
                             iter_halve  ? max_iter >> 1 : max_iter;

  // Centre of the frame, signed Q4.28. Both start at 0 + 0i. Up/down pan cy
  // by max(1, height >> 3) steps and right/left pan cx by
  // max(1, width >> 3) steps per press, one step (one pixel) per cycle (see
  // the report sequence). Opposite presses in the same report cancel out.
  // Every value written over SPI is a valid Q4.28 coordinate in [-8, 8).
  //
  // All coordinate arithmetic (cx/cy moves and the frame scan below) is
  // two's-complement modulo 16: the plane wraps from just below +8 to -8
  // and vice versa, so a frame that extends past +/-8 continues from the
  // opposite edge. Pixel (col, row) is always exactly
  // ((cx + (col - width/2) * step) mod 16, (cy + (row - height/2) * step)
  // mod 16), mapped into [-8, 8).
  reg signed [31:0] cx_q4_28;
  reg signed [31:0] cy_q4_28;
  wire signed [31:0] add_sum;  // Shared adder output, see below.
  wire signed [31:0] cx_next = wr_cx  ? spi_wr_data :
                               move_x ? add_sum : cx_q4_28;
  wire signed [31:0] cy_next = wr_cy  ? spi_wr_data :
                               move_y ? add_sum : cy_q4_28;

  // Fractal. Mandelbrot (julia = 0, after reset): z0 = 0, c = pixel.
  // Julia (julia = 1): z0 = pixel, c = jx + jy*i. Select toggles it; when it
  // enters Julia mode, the frame centre (after the pans of the same report)
  // becomes the Julia constant, and the view stays where it is.
  // In SPI mode every ctrl write sets it from bit 1, and jx/jy are written
  // directly. The Julia constant is kept at the core's Q4.24 precision.
  reg julia;
  reg signed [27:0] jx;
  reg signed [27:0] jy;
  wire julia_toggle = tail_last && select_pend;
  wire julia_enter  = julia_toggle && !julia;
  wire julia_next   = wr_ctrl      ? spi_wr_data[1] :
                      julia_toggle ? !julia : julia;
  // The core reads c (julia, jx, jy) throughout a pixel, so a pixel that
  // is running when any of them changes is dropped (see drop_pixel).
  wire julia_change = julia_toggle || wr_jx || wr_jy ||
                      (wr_ctrl && spi_wr_data[1] != julia);

  // Frame start/stop from the gamepad or (in SPI mode) the ctrl register.
  wire frame_start = (tail_last && start_pend) ||
                     (wr_ctrl && spi_wr_data[0]);
  wire frame_stop  = move_x || move_y || step_change || iter_change ||
                     julia_toggle || spi_param_wr ||
                     (wr_ctrl && !spi_wr_data[0]);

  // Frame scan. Pressing Start renders width x height pixels, row by row, from
  // (cx - width/2 * step, cy - height/2 * step) up to
  // (cx + (width/2 - 1) * step, cy + (height/2 - 1) * step), modulo 16 as
  // described above (width/2 rounds down, so an odd size ends at
  // + width/2 * step instead). x increases along
  // a row, y increases from row to row. When the frame is finished, or cx/cy,
  // step or max_iter change, the scan stops and waits for the next Start
  // press. Start during a frame restarts it; Start together with a D-pad or
  // X/B/A/Y press renders the moved view with the new step or max_iter
  // (Start waits for the pans, and the step is loaded before the first
  // ROW_SETUP cycle).
  //
  // The left edge of a row is reached without a multiplier: px is loaded with
  // cx and then step is subtracted width/2 times (ROW_SETUP, width/2 + 1
  // cycles). Before the first row py is first moved down by height/2 steps in
  // the same way (height/2 + 1 more cycles; the adder is shared, so px and py
  // take turns). Each pixel then takes one core run + 1 cycle: the core
  // stops as soon as the point escapes, so a run is 30 cycles per iteration
  // up to the escape (15 or 30 into the escape iteration), or 30 * N for a
  // point that does not escape (N = max_iter + 1, 16 after reset).
  //
  // The core does not latch its inputs: it reads px/py (and max_iter) for the
  // whole run. So px/py only move on to the next pixel in the core's last
  // cycle (core_last), and the next pixel can still start in the cycle after
  // (core_done). The setup of the next row (which changes px) starts after
  // the last pixel of a row instead of during it.
  localparam [1:0] IDLE      = 2'd0;
  localparam [1:0] ROW_SETUP = 2'd1;
  localparam [1:0] RENDER    = 2'd2;
  reg [1:0] state;
  reg [10:0] x_cnt;   // ROW_SETUP: steps taken so far. RENDER: column of px.
  reg [10:0] y_cnt;   // Row of py.
  reg setup_y;        // ROW_SETUP is moving py (first row), not yet px.
  reg signed [31:0] px_q4_28;  // Coordinates of the next pixel to start.
  reg signed [31:0] py_q4_28;

  wire setup_done = x_cnt >= (setup_y ? {1'b0, height[10:1]} :
                                         {1'b0, width[10:1]});
  wire row_last   = x_cnt == width - 11'd1;
  wire frame_last = y_cnt == height - 11'd1;

  // Shared adder: add_sum = add_a +/- step. One user per cycle, in priority
  // order: a cy pan step, a cx pan step (cx pans after the cy pan of the
  // same report), otherwise the frame scan (ROW_SETUP: py or px - step;
  // RENDER: px + step along a row, py + step at the end of a row). A pan
  // step stops the frame, and Start waits until the pans are done, so the
  // scan never needs the adder in the same cycle. Only one of up/down can be
  // set when the first cy step is taken.
  reg signed [31:0] add_a;
  reg add_sub;
  always @* begin
    if (move_y) begin
      add_a = cy_q4_28;
      add_sub = pan_y ? pan_y_down : down_pressed;
    end else if (move_x) begin
      add_a = cx_q4_28;
      add_sub = pan_x_left;
    end else if (state == ROW_SETUP) begin
      add_a = setup_y ? py_q4_28 : px_q4_28;
      add_sub = 1'b1;
    end else begin
      add_a = row_last ? py_q4_28 : px_q4_28;
      add_sub = 1'b0;
    end
  end
  assign add_sum = add_a + (step ^ {32{add_sub}}) + {31'd0, add_sub};

  wire core_busy;
  wire core_last;
  wire core_done;
  reg  drop_pixel;  // The running pixel belongs to an abandoned frame.
  // The running pixel's last cycle, if it belongs to the current frame.
  wire pixel_last = core_last && !drop_pixel;
  // Start a new pixel whenever the core is idle during RENDER. Each pixel
  // takes 1 load cycle + its core run (see above). A pixel only starts
  // if the stream FIFO will have room for its result, so the frame waits for
  // a slow SPI master instead of losing pixels. No pixel starts on a frame
  // start or stop: it would use the old frame's px/py, and on a start it
  // would not be dropped (drop_pixel only covers a pixel already running).
  wire fifo_room;
  wire core_start = state == RENDER && !core_busy && fifo_room &&
                    !frame_start && !frame_stop;

  // The reset is applied last, so it only overrides the registers it lists.
  // x_cnt, y_cnt, setup_y, px_q4_28 and py_q4_28 have no reset: a frame
  // start loads them before RENDER/ROW_SETUP reads them, so they need no
  // reset gating. Likewise pan_y_down, pan_x, pan_x_left and the *_pend
  // flags are loaded in every cycle that is not busy (all 0 without a
  // press, including during reset) and only read while busy.
  always @(posedge clk) begin
    mode_sync <= {mode_sync[0], ui_in[7]};
    req_sync <= {req_sync[1:0], spi_req_toggle};
    if (!pad_busy)
      pad_prev <= {pad_select, pad_y, pad_a, pad_b, pad_x, pad_start, pad_up,
                   pad_down, pad_left, pad_right};

    // Report sequence (see the top). pan_cnt counts the steps of the pan
    // that is stepping and is 0 again after its last step.
    if (pan_y) begin
      if (pan_last) begin
        pan_y <= 1'b0;
        pan_cnt <= 8'd0;
      end else begin
        pan_cnt <= pan_cnt + 8'd1;
      end
    end else if (tail) begin
      if (tail_last) begin
        tail <= 1'b0;
        pan_cnt <= 8'd0;
      end else begin
        pan_cnt <= pan_cnt + 8'd1;
      end
    end else begin
      // Press cycle (or no press): cy takes its first step now; the rest of
      // the report is stored for the following cycles.
      pan_y <= move_y_first && !pan_last;
      pan_cnt <= {7'd0, move_y_first && !pan_last};
      pan_y_down <= down_pressed;
      tail <= right_pressed || left_pressed || x_pressed || b_pressed ||
              select_pressed || start_pressed;
      pan_x <= right_pressed != left_pressed;
      pan_x_left <= left_pressed;
      halve_pend <= x_pressed && !b_pressed;
      double_pend <= b_pressed && !x_pressed;
      select_pend <= select_pressed;
      start_pend <= start_pressed;
    end

    step <= step_next;
    max_iter <= max_iter_next;
    cx_q4_28 <= cx_next;
    cy_q4_28 <= cy_next;
    julia <= julia_next;
    // In the last cycle of a report cy has finished its pan and cx may take
    // its last step now (cx_next).
    if (julia_enter || wr_jx) jx <= julia_enter ? cx_next[31:4] :
                                                 spi_wr_data[31:4];
    if (julia_enter || wr_jy) jy <= julia_enter ? cy_q4_28[31:4] :
                                                 spi_wr_data[31:4];
    if (wr_width) width <= wr_width_value;
    if (wr_hght) height <= wr_hght_value;

    if (frame_start) begin
      // Start comes in the last cycle of its report, with the last cx step
      // (cy has finished its pan): render the new centre.
      px_q4_28 <= cx_next;
      py_q4_28 <= cy_next;
      x_cnt <= 11'd0;
      y_cnt <= 11'd0;
      setup_y <= 1'b1;
      state <= ROW_SETUP;
    end else if (frame_stop) begin
      state <= IDLE;
    end else begin
      case (state)
        ROW_SETUP: begin
          if (setup_done) begin
            x_cnt <= 11'd0;
            if (setup_y) setup_y <= 1'b0;
            else state <= RENDER;
          end else begin
            x_cnt <= x_cnt + 11'd1;
            if (setup_y) py_q4_28 <= add_sum;
            else px_q4_28 <= add_sum;
          end
        end
        RENDER: begin
          if (pixel_last) begin  // The core has read px/py for the last time.
            if (!row_last) begin
              x_cnt <= x_cnt + 11'd1;
              px_q4_28 <= add_sum;
            end else if (!frame_last) begin
              x_cnt <= 11'd0;
              y_cnt <= y_cnt + 11'd1;
              px_q4_28 <= cx_q4_28;
              py_q4_28 <= add_sum;
              state <= ROW_SETUP;
            end else begin
              state <= IDLE;
            end
          end
        end
        default: ;
      endcase
    end

    if (!rst_n) begin
      step <= 32'sh00147000;
      width <= 11'd800;
      height <= 11'd480;
      max_iter <= 10'd15;  // 16 iterations.
      mode_sync <= 2'b0;
      req_sync <= 3'b0;
      pad_prev <= 10'b0;
      pan_y <= 1'b0;
      tail <= 1'b0;
      pan_cnt <= 8'd0;
      cx_q4_28 <= 32'sd0;
      cy_q4_28 <= 32'sd0;
      julia <= 1'b0;
      jx <= 28'sd0;
      jy <= 28'sd0;
      state <= IDLE;
    end
  end

  // Dropping the low 4 fractional bits converts Q4.28 to signed Q4.24
  // (rounding toward minus infinity).
  wire signed [27:0] px = px_q4_28[31:4];
  wire signed [27:0] py = py_q4_28[31:4];
  wire [10:0] iteration_count;
  // Mandelbrot: z0 = 0, c = pixel. Julia: z0 = pixel, c = (jx, jy).
  wire signed [27:0] core_zx0 = px & {28{julia}};
  wire signed [27:0] core_zy0 = py & {28{julia}};
  wire signed [27:0] core_cx  = julia ? jx : px;
  wire signed [27:0] core_cy  = julia ? jy : py;
  wire escaped;

  mandelbrot_core core (
    .clk(clk),
    .rst_n(rst_n),
    .start(core_start),
    .zx0(core_zx0),
    .zy0(core_zy0),
    .cx(core_cx),
    .cy(core_cy),
    .max_iteration(max_iter),
    .busy(core_busy),
    .last(core_last),
    .done(core_done),
    .iteration_count(iteration_count),
    .escaped(escaped)
  );

  // Points that do not escape are black, regardless of their iteration count.
  // Escaped points are their escape iteration, 1 .. 1024 (11 bits).
  wire [10:0] pixel = escaped ? iteration_count : 11'd0;

  // Stream FIFO, the only pixel output (both modes). A frame start clears
  // it, and the result of a pixel that was still running when the frame
  // (re)started is dropped, so a stream read after a start returns that
  // frame's pixels from the first one. Entries hold the 11-bit pixel; the
  // stream sends it zero-extended to 16 bits, so it never reads as 0xFFFF.
  localparam [2:0] FIFO_DEPTH = 3'd4;
  reg [10:0] fifo_mem [0:3];
  reg [1:0] fifo_rd;
  reg [1:0] fifo_wr;
  reg [2:0] fifo_count;
  reg       rd_valid;    // spi_rd_data[31:16] is a FIFO entry (not 0xFFFF).
  reg       taken;       // The FIFO head was loaded for sending, but is not
                         // yet known to have been sent.

  // The pixel that finishes this cycle (core_done) is counted as well, so the
  // pixel started now always has a free entry when it finishes.
  assign fifo_room = fifo_count + {2'd0, core_done} < FIFO_DEPTH;

  // Stream requests, per 16-bit pixel. The SPI side loads both bytes of the
  // pixel in spi_rd_data for sending (take, after loading the low byte) and,
  // one byte later, confirms it was sent (pop, after loading the high byte
  // of the next pixel). So entry 0 may be "taken" while spi_rd_data already
  // holds entry 1. A pop does not reload spi_rd_data: the SPI side has
  // already loaded that pixel's high byte, and its low byte must match. A
  // fetch (the start of a stream read) forgets an unconfirmed take, so a
  // pixel that was loaded but not completely sent before CS_N went high is
  // sent again. 0xFFFF filler is never taken or popped.
  wire stream_req = spi_rd && spi_req_addr == 4'd7;
  wire stream_pop = stream_req && spi_req_pop;
  wire fifo_pop   = stream_pop && taken;
  wire taken_next = stream_req && spi_req_take && rd_valid;
  wire fifo_push  = core_done && !drop_pixel && !frame_start;
  wire [2:0] count_after_pop = fifo_count - {2'd0, fifo_pop};
  wire [1:0] head_ptr = fifo_rd + {1'd0, fifo_pop} + {1'd0, taken_next};
  wire head_avail = count_after_pop > {2'd0, taken_next};

  // core_done counts too: the core is no longer busy in that cycle, but its
  // pixel only reaches fifo_count on the next edge.
  wire busy = state != IDLE || ((core_busy || core_done) && !drop_pixel);

  // Frame interrupt on uo_out[0], active low and registered (glitch free):
  // high after reset and while idle, low from the edge that samples a frame
  // start (Start press or SPI ctrl start) until the edge after the frame
  // has ended (finished, or stopped and its running pixel done) and every
  // pixel has been read from the stream FIFO. A pixel counts as read once
  // its low byte has been clocked out. A restart keeps it low.
  reg frame_irq_n;
  always @(posedge clk) begin
    frame_irq_n <= !rst_n || !(frame_start || busy || fifo_count != 3'd0);
  end
  wire [31:0] status = {21'd0, fifo_count, 5'd0, julia, spi_mode, busy};

  reg [31:0] reg_rd;
  always @* begin
    case (spi_req_addr)
      4'd0:    reg_rd = cx_q4_28;
      4'd1:    reg_rd = cy_q4_28;
      4'd2:    reg_rd = step;
      4'd3:    reg_rd = {22'd0, max_iter};
      4'd4:    reg_rd = {21'd0, width};
      4'd5:    reg_rd = {21'd0, height};
      4'd8:    reg_rd = {jx, 4'd0};
      4'd9:    reg_rd = {jy, 4'd0};
      default: reg_rd = status;  // 4'd7 (stream) is handled separately.
    endcase
  end

  always @(posedge clk) begin
    if (fifo_push) fifo_mem[fifo_wr] <= pixel;
  end

  // spi_rd_data has no reset: the SPI side only sends it after a read
  // request has loaded it.
  always @(posedge clk) begin
    if (frame_start || julia_change) drop_pixel <= core_busy;
    else if (core_done) drop_pixel <= 1'b0;

    if (stream_req) begin
      if (!stream_pop)
        spi_rd_data <= {head_avail ? {5'd0, fifo_mem[head_ptr]} : 16'hffff,
                        16'd0};
    end else if (spi_rd) begin
      spi_rd_data <= reg_rd;
    end

    if (!rst_n) drop_pixel <= 1'b0;
  end

  always @(posedge clk) begin
    if (!rst_n || frame_start) begin
      fifo_rd <= 2'd0;
      fifo_wr <= 2'd0;
      fifo_count <= 3'd0;
      rd_valid <= 1'b0;
      taken <= 1'b0;
    end else begin
      if (fifo_push) fifo_wr <= fifo_wr + 2'd1;
      if (fifo_pop) fifo_rd <= fifo_rd + 2'd1;
      fifo_count <= fifo_count + {2'd0, fifo_push} - {2'd0, fifo_pop};
      if (spi_rd) begin
        if (!stream_pop) rd_valid <= stream_req && head_avail;
        taken <= taken_next;
      end
    end
  end

  // uo_out[0] is the frame interrupt, the other dedicated outputs are
  // unused. MISO drives only while CS_N is low; all other bidirectional pins
  // are inputs.
  assign uo_out  = {7'd0, frame_irq_n};
  assign uio_out = {5'b0, spi_miso, 2'b0};
  assign uio_oe  = {5'b0, !uio_in[0], 2'b0};

  wire _unused = &{ena, ui_in[3:0], uio_in[7:4], uio_in[2], 1'b0};

endmodule
