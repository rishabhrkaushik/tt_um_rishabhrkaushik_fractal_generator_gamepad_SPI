/*
 * Copyright (c) 2024 Your Name
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none
`timescale 1ns / 1ps

module tt_um_example (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  // Gamepad Pmod on ui_in[4] (latch), ui_in[5] (clk) and ui_in[6] (data).
  wire pad_start;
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
    .select(),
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
  // do not act again.
  // {y, a, b, x, start, up, down, left, right} from the previous cycle.
  reg [8:0] pad_prev;
  wire y_pressed     = pad_y     && !pad_prev[8];
  wire a_pressed     = pad_a     && !pad_prev[7];
  wire b_pressed     = pad_b     && !pad_prev[6];
  wire x_pressed     = pad_x     && !pad_prev[5];
  wire start_pressed = pad_start && !pad_prev[4];
  wire up_pressed    = pad_up    && !pad_prev[3];
  wire down_pressed  = pad_down  && !pad_prev[2];
  wire left_pressed  = pad_left  && !pad_prev[1];
  wire right_pressed = pad_right && !pad_prev[0];

  // Coordinate increment, signed Q4.28, round(0.005 * 2^28) after reset. It
  // is both the distance cx/cy move per D-pad press and the distance between
  // pixels. X halves it (zoom in) and B doubles it (zoom out), one press at a
  // time. It stays within 1 .. 2^30 so it never reaches zero or turns
  // negative; a press that would leave that range does nothing. X and B in the
  // same report cancel out.
  reg signed [31:0] step;
  wire step_halve  = x_pressed && !b_pressed && step[31:1] != 31'd0;
  wire step_double = b_pressed && !x_pressed && !step[30];
  wire step_change = step_halve || step_double;
  wire signed [31:0] step_next = step_halve  ? step >>> 1 :
                                 step_double ? step <<< 1 : step;

  // Escape iterations per pixel, 16 after reset. A doubles it and Y halves it,
  // one press at a time, within 1 .. 128 (always a power of two); a press that
  // would leave that range does nothing. A and Y in the same report cancel
  // out. The core reads it when it starts a pixel.
  reg [7:0] max_iter;
  wire iter_double = a_pressed && !y_pressed && !max_iter[7];
  wire iter_halve  = y_pressed && !a_pressed && !max_iter[0];
  wire iter_change = iter_double || iter_halve;
  wire [7:0] max_iter_next = iter_double ? max_iter << 1 :
                             iter_halve  ? max_iter >> 1 : max_iter;

  // Frame size in pixels.
  reg [9:0] width;
  reg [8:0] height;

  // Centre of the frame, signed Q4.28. Both start at 0 + 0i. Up/down move cy
  // and right/left move cx by one step (one pixel) per press. Values wrap at
  // +/-8. Opposite presses in the same report cancel out.
  reg signed [31:0] cx_q4_28;
  reg signed [31:0] cy_q4_28;
  wire move_x = right_pressed != left_pressed;
  wire move_y = up_pressed != down_pressed;
  wire signed [31:0] cx_next = !move_x       ? cx_q4_28 :
                               right_pressed ? cx_q4_28 + step : cx_q4_28 - step;
  wire signed [31:0] cy_next = !move_y       ? cy_q4_28 :
                               up_pressed    ? cy_q4_28 + step : cy_q4_28 - step;

  // Frame scan. Pressing Start renders width x height pixels, row by row, from
  // (cx - width/2 * step, cy - height/2 * step) up to
  // (cx + (width/2 - 1) * step, cy + (height/2 - 1) * step): x increases along
  // a row, y increases from row to row. When the frame is finished, or cx/cy,
  // step or max_iter change, the scan stops and waits for the next Start
  // press. Start during a frame restarts it; Start together with an X/B/A/Y
  // press renders with the new step or max_iter (both are loaded before the
  // first ROW_SETUP cycle).
  //
  // The left edge of a row is reached without a multiplier: px is loaded with
  // cx and then step is subtracted width/2 times (ROW_SETUP, width/2 + 1
  // cycles). Before the first row py is moved down by height/2 steps in the
  // same way, in parallel. Each pixel then takes one core run
  // (4 * max_iter + 1 cycles, 65 after reset).
  localparam [1:0] IDLE      = 2'd0;
  localparam [1:0] ROW_SETUP = 2'd1;
  localparam [1:0] RENDER    = 2'd2;
  reg [1:0] state;
  reg [9:0] x_cnt;    // ROW_SETUP: steps taken so far. RENDER: column of px.
  reg [8:0] y_cnt;    // Row of py.
  reg setup_y;        // This ROW_SETUP also moves py (first row only).
  reg signed [31:0] px_q4_28;  // Coordinates of the next pixel to start.
  reg signed [31:0] py_q4_28;

  wire setup_x_done = x_cnt >= {1'b0, width[9:1]};
  wire setup_y_done = !setup_y || x_cnt >= {2'b0, height[8:1]};
  wire row_last     = x_cnt == width - 10'd1;
  wire frame_last   = y_cnt == height - 9'd1;

  wire core_busy;
  wire core_done;
  // Start a new pixel whenever the core is idle during RENDER. Each pixel
  // takes 1 load cycle + 4 * max_iter iteration cycles.
  wire core_start = state == RENDER && !core_busy;

  always @(posedge clk) begin
    if (!rst_n) begin
      step <= 32'sd1342177;
      width <= 10'd800;
      height <= 9'd480;
      max_iter <= 8'd16;
      pad_prev <= 9'b0;
      cx_q4_28 <= 32'sd0;
      cy_q4_28 <= 32'sd0;
      state <= IDLE;
      x_cnt <= 10'd0;
      y_cnt <= 9'd0;
      setup_y <= 1'b0;
      px_q4_28 <= 32'sd0;
      py_q4_28 <= 32'sd0;
    end else begin
      pad_prev <= {pad_y, pad_a, pad_b, pad_x, pad_start, pad_up, pad_down,
                   pad_left, pad_right};
      step <= step_next;
      max_iter <= max_iter_next;
      cx_q4_28 <= cx_next;
      cy_q4_28 <= cy_next;

      if (start_pressed) begin
        // Start wins over a move in the same report: render the new centre.
        px_q4_28 <= cx_next;
        py_q4_28 <= cy_next;
        x_cnt <= 10'd0;
        y_cnt <= 9'd0;
        setup_y <= 1'b1;
        state <= ROW_SETUP;
      end else if (move_x || move_y || step_change || iter_change) begin
        state <= IDLE;
      end else begin
        case (state)
          ROW_SETUP: begin
            if (!setup_x_done) px_q4_28 <= px_q4_28 - step;
            if (!setup_y_done) py_q4_28 <= py_q4_28 - step;
            if (setup_x_done && setup_y_done) begin
              x_cnt <= 10'd0;
              setup_y <= 1'b0;
              state <= RENDER;
            end else begin
              x_cnt <= x_cnt + 10'd1;
            end
          end
          RENDER: begin
            if (core_start) begin  // The core latches px/py this cycle.
              if (!row_last) begin
                x_cnt <= x_cnt + 10'd1;
                px_q4_28 <= px_q4_28 + step;
              end else if (!frame_last) begin
                x_cnt <= 10'd0;
                y_cnt <= y_cnt + 9'd1;
                px_q4_28 <= cx_q4_28;
                py_q4_28 <= py_q4_28 + step;
                state <= ROW_SETUP;
              end else begin
                state <= IDLE;
              end
            end
          end
          default: ;
        endcase
      end
    end
  end

  // Dropping the low 16 fractional bits converts Q4.28 to signed Q4.12
  // (rounding toward minus infinity).
  wire signed [15:0] px = px_q4_28[31:16];
  wire signed [15:0] py = py_q4_28[31:16];
  wire [7:0] iteration_count;
  wire escaped;

  mandelbrot_core core (
    .clk(clk),
    .rst_n(rst_n),
    .start(core_start),
    .cx(px),
    .cy(py),
    .max_iteration(max_iter),
    .busy(core_busy),
    .done(core_done),
    .iteration_count(iteration_count),
    .escaped(escaped)
  );

  // Hold the last finished result on the outputs while the next point runs.
  // Points that do not escape are black, regardless of their iteration count.
  reg [7:0] result;
  always @(posedge clk) begin
    if (!rst_n) begin
      result <= 8'd0;
    end else if (core_done) begin
      result <= escaped ? iteration_count : 8'd0;
    end
  end

  assign uo_out  = result;
  assign uio_out = 8'b0;
  assign uio_oe  = 8'b0;  // Bidirectional pins are unused inputs.

  wire _unused = &{ena, ui_in[7], ui_in[3:0], uio_in, 1'b0};

endmodule
