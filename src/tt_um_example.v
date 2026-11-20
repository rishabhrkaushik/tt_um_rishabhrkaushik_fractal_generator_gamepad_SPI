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

  // Temporary fixed coordinate (-0.156040409, 1.083555546), rounded to Q4.12.
  // Replace these constants with the coordinate-generating logic later.
  localparam signed [15:0] cx = -16'sd639;
  localparam signed [15:0] cy = 16'sd4438;
  wire [7:0] iteration_count;
  wire escaped;

  mandelbrot_core #(.max_iteration(max_iteration)) core (
    .cx(cx),
    .cy(cy),
    .iteration_count(iteration_count),
    .escaped(escaped)
  );

  // Points that do not escape are black, regardless of their iteration count.
  assign uo_out  = escaped ? iteration_count : 8'd0;
  assign uio_out = 0;
  assign uio_oe  = 0;

  wire _unused = &{ena, clk, rst_n, ui_in, uio_in, 1'b0};

endmodule
