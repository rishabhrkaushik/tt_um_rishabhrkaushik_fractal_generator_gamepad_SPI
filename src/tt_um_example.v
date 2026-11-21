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
  wire pad_start;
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
    .start(pad_start),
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
  // Holding a button acts once; repeated reports with the button still held
  // do not act again.
  reg [4:0] pad_prev;  // {start, up, down, left, right} from the previous cycle.
  wire start_pressed = pad_start && !pad_prev[4];
  wire up_pressed    = pad_up    && !pad_prev[3];
  wire down_pressed  = pad_down  && !pad_prev[2];
  wire left_pressed  = pad_left  && !pad_prev[1];
  wire right_pressed = pad_right && !pad_prev[0];

  // Coordinate increment, signed Q4.28: round(0.0025 * 2^28). It is both the
  // distance cx/cy move per D-pad press and the distance between pixels.
  reg signed [31:0] step;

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
  // a row, y increases from row to row. When the frame is finished, or cx/cy
  // change, the scan stops and waits for the next Start press. Start during a
  // frame restarts it.
  //
  // The left edge of a row is reached without a multiplier: px is loaded with
  // cx and then step is subtracted width/2 times (ROW_SETUP, width/2 + 1
  // cycles). Before the first row py is moved down by height/2 steps in the
  // same way, in parallel. Each pixel then takes one core run (33 cycles).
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
  // takes 1 load cycle + 2 * max_iteration iteration cycles.
  wire core_start = state == RENDER && !core_busy;

  always @(posedge clk) begin
    if (!rst_n) begin
      step <= 32'sd671089;
      width <= 10'd800;
      height <= 9'd480;
      pad_prev <= 5'b0;
      cx_q4_28 <= 32'sd0;
      cy_q4_28 <= 32'sd0;
      state <= IDLE;
      x_cnt <= 10'd0;
      y_cnt <= 9'd0;
      setup_y <= 1'b0;
      px_q4_28 <= 32'sd0;
      py_q4_28 <= 32'sd0;
    end else begin
      pad_prev <= {pad_start, pad_up, pad_down, pad_left, pad_right};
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
      end else if (move_x || move_y) begin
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

  mandelbrot_core #(.max_iteration(max_iteration)) core (
    .clk(clk),
    .rst_n(rst_n),
    .start(core_start),
    .cx(px),
    .cy(py),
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
