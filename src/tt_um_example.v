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

  localparam integer max_iteration = 16;

  // Gamepad Pmod on ui_in[4] (latch), ui_in[5] (clk) and ui_in[6] (data).
  wire pad_up;
  wire pad_down;
  wire pad_left;
  wire pad_right;

  gamepad_pmod_single gamepad (
    .clk(clk),
    .rst_n(rst_n),
    .pmod_latch(ui_in[4]),
    .pmod_clk(ui_in[5]),
    .pmod_data(ui_in[6]),
    .b(),
    .y(),
    .select(),
    .start(),
    .up(pad_up),
    .down(pad_down),
    .left(pad_left),
    .right(pad_right),
    .a(),
    .x(),
    .l(),
    .r(),
    .is_present()
  );

  // A press is a 0 -> 1 change of a button in the latched gamepad report.
  // Holding a button moves the coordinate once; repeated reports with the
  // button still held do not move it again.
  reg [3:0] pad_prev;  // {up, down, left, right} from the previous cycle.
  wire up_pressed    = pad_up    && !pad_prev[3];
  wire down_pressed  = pad_down  && !pad_prev[2];
  wire left_pressed  = pad_left  && !pad_prev[1];
  wire right_pressed = pad_right && !pad_prev[0];

  // Coordinate increment, signed Q4.28: round(0.0025 * 2^28).
  reg signed [31:0] step;

  // Coordinates, signed Q4.28. Both start at 0 + 0i. Up/down move cy and
  // right/left move cx by one step per press. Values wrap at +/-8.
  reg signed [31:0] cx_q4_28;
  reg signed [31:0] cy_q4_28;
  always @(posedge clk) begin
    if (!rst_n) begin
      step <= 32'sd671089;
      pad_prev <= 4'b0;
      cx_q4_28 <= 32'sd0;
      cy_q4_28 <= 32'sd0;
    end else begin
      pad_prev <= {pad_up, pad_down, pad_left, pad_right};
      // Opposite presses in the same report cancel out.
      if (right_pressed != left_pressed) begin
        cx_q4_28 <= right_pressed ? cx_q4_28 + step : cx_q4_28 - step;
      end
      if (up_pressed != down_pressed) begin
        cy_q4_28 <= up_pressed ? cy_q4_28 + step : cy_q4_28 - step;
      end
    end
  end

  // Dropping the low 16 fractional bits converts Q4.28 to signed Q4.12
  // (rounding toward minus infinity).
  wire signed [15:0] cx = cx_q4_28[31:16];
  wire signed [15:0] cy = cy_q4_28[31:16];
  wire [7:0] iteration_count;
  wire escaped;
  wire core_busy;
  wire core_done;

  // Free-running: start a new point whenever the core is idle. Each point takes
  // 1 load cycle + 2 * max_iteration iteration cycles (2 cycles per iteration).
  wire core_start = !core_busy;

  mandelbrot_core #(.max_iteration(max_iteration)) core (
    .clk(clk),
    .rst_n(rst_n),
    .start(core_start),
    .cx(cx),
    .cy(cy),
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
