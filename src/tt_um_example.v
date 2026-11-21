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

  // Capture signed Q4.4 coordinates on each rising edge.
  reg signed [7:0] cx_q4_4;
  reg signed [7:0] cy_q4_4;
  always @(posedge clk) begin
    if (!rst_n) begin
      cx_q4_4 <= 8'sd0;
      cy_q4_4 <= 8'sd0;
    end else begin
      cx_q4_4 <= ui_in;
      cy_q4_4 <= uio_in;
    end
  end

  // Appending eight fractional zeroes converts Q4.4 to signed Q4.12.
  wire signed [15:0] cx = {cx_q4_4, 8'b0};
  wire signed [15:0] cy = {cy_q4_4, 8'b0};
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
  assign uio_oe  = 8'b0;  // All bidirectional pins are coordinate inputs.

  wire _unused = &{ena, 1'b0};

endmodule
