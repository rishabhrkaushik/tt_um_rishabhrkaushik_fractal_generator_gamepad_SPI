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

  // Control mode, from ui_in[7] (synchronized): 0 = gamepad, 1 = SPI. It only
  // selects what controls the view: in gamepad mode SPI writes are ignored,
  // in SPI mode gamepad presses are. In both modes the pixels are only output
  // through the SPI stream, and every register can be read over SPI.
  // Registers keep their values across a mode change. Change it only while
  // no frame is rendering.
  reg [1:0] mode_sync;
  wire spi_mode = mode_sync[1];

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
  // do not act again. Presses are ignored in SPI mode.
  // {y, a, b, x, start, up, down, left, right} from the previous cycle.
  reg [8:0] pad_prev;
  wire pad_en = !spi_mode;
  wire y_pressed     = pad_en && pad_y     && !pad_prev[8];
  wire a_pressed     = pad_en && pad_a     && !pad_prev[7];
  wire b_pressed     = pad_en && pad_b     && !pad_prev[6];
  wire x_pressed     = pad_en && pad_x     && !pad_prev[5];
  wire start_pressed = pad_en && pad_start && !pad_prev[4];
  wire up_pressed    = pad_en && pad_up    && !pad_prev[3];
  wire down_pressed  = pad_en && pad_down  && !pad_prev[2];
  wire left_pressed  = pad_en && pad_left  && !pad_prev[1];
  wire right_pressed = pad_en && pad_right && !pad_prev[0];

  // SPI slave on the bidirectional Pmod (Pmod SPI pinout): uio[0] CS_N,
  // uio[1] MOSI, uio[2] MISO, uio[3] SCK. See spi_slave.v for the protocol.
  // Register map (32 bits each, MSB first):
  //   0 cx        signed Q4.28 frame centre, real part
  //   1 cy        signed Q4.28 frame centre, imaginary part
  //   2 step      signed Q4.28 distance between pixels; writes are clamped
  //               to 1 .. 2^30 (zero and negative values store 1), the
  //               range the gamepad keeps it in
  //   3 max_iter  escape iterations, bits 15:0; writes of 0 store 1 and
  //               0xFFFF store 0xFFFE (so 0xFFFF never appears as a pixel)
  //   4 width     bits 9:0; writes of 0 store 1
  //   5 height    bits 8:0; writes of 0 store 1
  //   6 ctrl      write bit 0: 1 starts a frame (clears the stream), 0 stops
  //               it. Read: bit 0 busy (frame or its last pixel still
  //               running), bit 1 SPI mode, bits 11:8 pixels in the stream
  //               FIFO.
  //   7 stream    read only: 16 bits (2 bytes, MSB first) per pixel, 0xFFFF
  //               when none is ready.
  // Writes to registers 0..5 stop a running frame, like gamepad changes.
  // Writes only act in SPI mode; reads (including the stream) work in both.
  wire        spi_req_toggle;
  wire        spi_req_write;
  wire [2:0]  spi_req_addr;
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
  wire wr_cx    = spi_wr && spi_req_addr == 3'd0;
  wire wr_cy    = spi_wr && spi_req_addr == 3'd1;
  wire wr_step  = spi_wr && spi_req_addr == 3'd2;
  wire wr_iter  = spi_wr && spi_req_addr == 3'd3;
  wire wr_width = spi_wr && spi_req_addr == 3'd4;
  wire wr_hght  = spi_wr && spi_req_addr == 3'd5;
  wire wr_ctrl  = spi_wr && spi_req_addr == 3'd6;
  wire spi_param_wr = spi_wr && spi_req_addr <= 3'd5;
  wire [15:0] wr_iter_value = spi_wr_data[15:0] == 16'd0     ? 16'd1     :
                              spi_wr_data[15:0] == 16'hffff ? 16'hfffe :
                              spi_wr_data[15:0];
  // A step of 0 would render every pixel at the centre and a negative one a
  // mirrored frame, so writes saturate to the gamepad's 1 .. 2^30 instead.
  wire wr_step_low  = spi_wr_data[31] || spi_wr_data[30:0] == 31'd0;
  wire wr_step_high = spi_wr_data[30] && spi_wr_data[29:0] != 30'd0;
  wire signed [31:0] wr_step_value = wr_step_low  ? 32'sd1 :
                                     wr_step_high ? 32'sh40000000 :
                                     spi_wr_data;
  // A size of 0 would make the "last column/row" compare against -1 and
  // scan 1024 columns or 512 rows, so writes of 0 store 1.
  wire [9:0] wr_width_value = spi_wr_data[9:0] == 10'd0 ? 10'd1 :
                              spi_wr_data[9:0];
  wire [8:0] wr_hght_value  = spi_wr_data[8:0] == 9'd0 ? 9'd1 :
                              spi_wr_data[8:0];

  // Coordinate increment, signed Q4.28, round(0.005 * 2^28) after reset. It
  // is both the distance cx/cy move per D-pad press and the distance between
  // pixels. X halves it (zoom in) and B doubles it (zoom out), one press at a
  // time. It stays within 1 .. 2^30 so it never reaches zero or turns
  // negative; a press that would leave that range does nothing, and SPI
  // writes are clamped to it. X and B in the same report cancel out.
  reg signed [31:0] step;
  wire step_halve  = x_pressed && !b_pressed && step[31:1] != 31'd0;
  wire step_double = b_pressed && !x_pressed && !step[30];
  wire step_change = step_halve || step_double;
  wire signed [31:0] step_next = wr_step     ? wr_step_value :
                                 step_halve  ? step >>> 1 :
                                 step_double ? step <<< 1 : step;

  // Escape iterations per pixel, 16 after reset. A doubles it and Y halves it,
  // one press at a time, within 1 .. 32768 (always a power of two, unless SPI
  // set another value); a press that would leave that range, or halve an odd
  // value, does nothing. A and Y in the same report cancel out. The core
  // reads it when it starts a pixel.
  reg [15:0] max_iter;
  wire iter_double = a_pressed && !y_pressed && !max_iter[15];
  wire iter_halve  = y_pressed && !a_pressed && !max_iter[0];
  wire iter_change = iter_double || iter_halve;
  wire [15:0] max_iter_next = wr_iter     ? wr_iter_value :
                              iter_double ? max_iter << 1 :
                              iter_halve  ? max_iter >> 1 : max_iter;

  // Frame size in pixels, 1 .. 1023 x 1 .. 511 (SPI writes of 0 store 1).
  reg [9:0] width;
  reg [8:0] height;

  // Centre of the frame, signed Q4.28. Both start at 0 + 0i. Up/down move cy
  // and right/left move cx by one step (one pixel) per press. Opposite presses
  // in the same report cancel out. Every value written over SPI is a valid
  // Q4.28 coordinate in [-8, 8).
  //
  // All coordinate arithmetic (cx/cy moves and the frame scan below) is
  // two's-complement modulo 16: the plane wraps from just below +8 to -8
  // and vice versa, so a frame that extends past +/-8 continues from the
  // opposite edge. Pixel (col, row) is always exactly
  // ((cx + (col - width/2) * step) mod 16, (cy + (row - height/2) * step)
  // mod 16), mapped into [-8, 8).
  reg signed [31:0] cx_q4_28;
  reg signed [31:0] cy_q4_28;
  wire move_x = right_pressed != left_pressed;
  wire move_y = up_pressed != down_pressed;
  wire signed [31:0] cx_next = wr_cx         ? spi_wr_data :
                               !move_x       ? cx_q4_28 :
                               right_pressed ? cx_q4_28 + step : cx_q4_28 - step;
  wire signed [31:0] cy_next = wr_cy         ? spi_wr_data :
                               !move_y       ? cy_q4_28 :
                               up_pressed    ? cy_q4_28 + step : cy_q4_28 - step;

  // Frame start/stop from the gamepad or (in SPI mode) the ctrl register.
  wire frame_start = start_pressed || (wr_ctrl && spi_wr_data[0]);
  wire frame_stop  = move_x || move_y || step_change || iter_change ||
                     spi_param_wr || (wr_ctrl && !spi_wr_data[0]);

  // Frame scan. Pressing Start renders width x height pixels, row by row, from
  // (cx - width/2 * step, cy - height/2 * step) up to
  // (cx + (width/2 - 1) * step, cy + (height/2 - 1) * step), modulo 16 as
  // described above (width/2 rounds down, so an odd size ends at
  // + width/2 * step instead). x increases along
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
  // takes 1 load cycle + 4 * max_iter iteration cycles. A pixel only starts
  // if the stream FIFO will have room for its result, so the frame waits for
  // a slow SPI master instead of losing pixels. No pixel starts on a frame
  // start or stop: it would use the old frame's px/py, and on a start it
  // would not be dropped (drop_pixel only covers a pixel already running).
  wire fifo_room;
  wire core_start = state == RENDER && !core_busy && fifo_room &&
                    !frame_start && !frame_stop;

  always @(posedge clk) begin
    if (!rst_n) begin
      step <= 32'sd1342177;
      width <= 10'd800;
      height <= 9'd480;
      max_iter <= 16'd16;
      mode_sync <= 2'b0;
      req_sync <= 3'b0;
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
      mode_sync <= {mode_sync[0], ui_in[7]};
      req_sync <= {req_sync[1:0], spi_req_toggle};
      pad_prev <= {pad_y, pad_a, pad_b, pad_x, pad_start, pad_up, pad_down,
                   pad_left, pad_right};
      step <= step_next;
      max_iter <= max_iter_next;
      cx_q4_28 <= cx_next;
      cy_q4_28 <= cy_next;
      if (wr_width) width <= wr_width_value;
      if (wr_hght) height <= wr_hght_value;

      if (frame_start) begin
        // Start wins over a move in the same report: render the new centre.
        px_q4_28 <= cx_next;
        py_q4_28 <= cy_next;
        x_cnt <= 10'd0;
        y_cnt <= 9'd0;
        setup_y <= 1'b1;
        state <= ROW_SETUP;
      end else if (frame_stop) begin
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
  wire [15:0] iteration_count;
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

  // Points that do not escape are black, regardless of their iteration count.
  wire [15:0] pixel = escaped ? iteration_count : 16'd0;

  // Stream FIFO, the only pixel output (both modes). A frame start clears
  // it, and the result of a pixel that was still running when the frame
  // (re)started is dropped, so a stream read after a start returns that
  // frame's pixels from the first one.
  localparam [2:0] FIFO_DEPTH = 3'd4;
  reg [15:0] fifo_mem [0:3];
  reg [1:0] fifo_rd;
  reg [1:0] fifo_wr;
  reg [2:0] fifo_count;
  reg       drop_pixel;  // The running pixel belongs to an abandoned frame.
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
  wire stream_req = spi_rd && spi_req_addr == 3'd7;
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
  wire [31:0] status = {21'd0, fifo_count, 6'd0, spi_mode, busy};

  reg [31:0] reg_rd;
  always @* begin
    case (spi_req_addr)
      3'd0:    reg_rd = cx_q4_28;
      3'd1:    reg_rd = cy_q4_28;
      3'd2:    reg_rd = step;
      3'd3:    reg_rd = {16'd0, max_iter};
      3'd4:    reg_rd = {22'd0, width};
      3'd5:    reg_rd = {23'd0, height};
      default: reg_rd = status;  // 3'd7 (stream) is handled separately.
    endcase
  end

  always @(posedge clk) begin
    if (fifo_push) fifo_mem[fifo_wr] <= pixel;
  end

  always @(posedge clk) begin
    if (!rst_n) begin
      drop_pixel <= 1'b0;
      spi_rd_data <= 32'd0;
    end else begin
      if (frame_start) drop_pixel <= core_busy;
      else if (core_done) drop_pixel <= 1'b0;

      if (stream_req) begin
        if (!stream_pop)
          spi_rd_data <= {head_avail ? fifo_mem[head_ptr] : 16'hffff, 16'd0};
      end else if (spi_rd) begin
        spi_rd_data <= reg_rd;
      end
    end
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

  // The dedicated outputs are unused. MISO drives only while CS_N is low;
  // all other bidirectional pins are inputs.
  assign uo_out  = 8'd0;
  assign uio_out = {5'b0, spi_miso, 2'b0};
  assign uio_oe  = {5'b0, !uio_in[0], 2'b0};

  wire _unused = &{ena, ui_in[3:0], uio_in[7:4], uio_in[2], 1'b0};

endmodule
