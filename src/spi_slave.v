/* SPDX-License-Identifier: Apache-2.0 */
`default_nettype none
`timescale 1ns / 1ps

// SPI slave for the Mandelbrot register file and pixel stream.
//
// The shift logic runs on SCK itself (not oversampled by clk), so the SPI
// clock is not limited by the system clock: it handles the RP2040's fastest
// SPI master clock (clk_peri / 2 = 62.5 MHz at the default 125 MHz).
//
// SPI format: mode 0 (CPOL = 0, CPHA = 0) or mode 3 (CPOL = 1, CPHA = 1),
// no configuration needed. MOSI is sampled on the rising SCK edge and MISO
// changes on the falling edge, MSB first. CS_N must stay low for the whole
// transaction; raising it ends the transaction and resets the byte framing.
//
// Transaction (bytes):
//   byte 0       command: bit 7 = 1 read, 0 write; bits 3:0 = address;
//                bits 6:4 should be 0.
//   write        4 data bytes per register, MSB first. A burst continues at
//                the next address after each 4 bytes.
//   read         1 dummy byte, then 4 data bytes per register, MSB first,
//                with the same auto-increment.
//   stream read  address 7: 1 dummy byte, then 2 bytes per 16-bit pixel,
//                MSB first; the address does not advance. A pixel only
//                counts as sent once both of its bytes have been clocked
//                out, so a transaction that ends part way through a pixel
//                gets that whole pixel again on the next stream read.
// MISO is 0 during the command and dummy bytes and during writes.
//
// Clock domain crossing: every register access is handed to the clk domain
// through req_toggle (synchronized there) with req_write/req_addr/req_pop and
// wr_data held stable for at least 8 SCK periods afterwards. Read data comes
// back in rd_data, which the clk domain loads within 4 clk periods of a
// request, and is sampled 8 SCK periods after the request. Both need
// clk > SCK / 2 (SCK up to 100 MHz with the 50 MHz design clock).
//
// None of the hand-off registers are reset by CS_N, so a request made on the
// last SCK edge of a transaction survives CS_N going high.
module spi_slave (
    input  wire        rst_n,      // Asynchronous here; synchronous to clk.
    input  wire        cs_n,
    input  wire        sck,
    input  wire        mosi,
    output wire        miso,

    output reg         req_toggle, // Changes once per request.
    output reg         req_write,  // 1: write wr_data to req_addr.
    output reg  [3:0]  req_addr,   // Register to write, or to load into rd_data.
    output reg         req_take,   // Stream: the pixel in rd_data was loaded
                                   // (both bytes) to be sent; fetch the next.
    output reg         req_pop,    // Stream: the previous stream pixel has
                                   // been sent completely (rd_data is kept).
    output reg  [31:0] wr_data,
    input  wire [31:0] rd_data     // Stream reads use bits 31:16.
);
  localparam [3:0] ADDR_STREAM = 4'd7;

  // Byte framing restarts whenever CS_N is high.
  wire frame_rst = cs_n | ~rst_n;

  reg [2:0] bit_cnt;   // Bits of the current byte received so far.
  reg [6:0] rx;        // First 7 bits of the current byte.
  reg [7:0] tx;        // Byte being sent; bit 7 goes out next.
  reg       in_cmd;    // The current byte is the command.
  reg       is_read;
  reg [3:0] addr;      // Register being transferred.
  reg [1:0] byte_idx;  // Byte of that register or stream pixel (0 = MSB).
  reg       sending_stream;  // A stream pixel has been loaded completely in
                             // this transaction.
  reg       miso_q;

  wire [7:0] rx_byte  = {rx, mosi};  // Complete byte on its 8th rising edge.
  wire       byte_end = &bit_cnt;
  wire       stream   = addr == ADDR_STREAM;
  wire [3:0] addr_inc = stream ? addr : addr + 4'd1;
  wire       reg_done = byte_idx == 2'd3;  // Last byte of a register.

  reg [7:0] rd_byte;
  always @* begin
    case (byte_idx)
      2'd0:    rd_byte = rd_data[31:24];
      2'd1:    rd_byte = rd_data[23:16];
      2'd2:    rd_byte = rd_data[15:8];
      default: rd_byte = rd_data[7:0];
    endcase
  end

  always @(posedge sck) begin
    rx <= rx_byte[6:0];
  end

  always @(posedge sck or posedge frame_rst) begin
    if (frame_rst) begin
      bit_cnt  <= 3'd0;
      tx       <= 8'd0;
      in_cmd   <= 1'b1;
      is_read  <= 1'b0;
      addr     <= 4'd0;
      byte_idx <= 2'd0;
      sending_stream <= 1'b0;
    end else begin
      bit_cnt <= bit_cnt + 3'd1;
      tx <= {tx[6:0], 1'b0};
      if (byte_end) begin
        in_cmd <= 1'b0;
        if (in_cmd) begin
          is_read <= rx_byte[7];
          addr <= rx_byte[3:0];
          // tx shifts in zeros, so a read sends a 0 dummy byte next.
        end else if (is_read) begin
          // The byte loaded here goes out during the next byte. rd_data was
          // requested 8 SCK periods ago (on the command byte, the previous
          // register's last byte, or the previous stream pixel's low byte).
          // A stream pixel is byte_idx 0 (high byte) and 1 (low byte).
          tx <= rd_byte;
          if (stream) begin
            byte_idx <= {1'b0, ~byte_idx[0]};
            if (byte_idx[0]) sending_stream <= 1'b1;
          end else begin
            byte_idx <= byte_idx + 2'd1;
            if (reg_done) addr <= addr_inc;
          end
        end else begin
          byte_idx <= byte_idx + 2'd1;
          if (reg_done) addr <= addr_inc;
        end
      end
    end
  end

  // Requests to the clk domain.
  always @(posedge sck or negedge rst_n) begin
    if (!rst_n) begin
      req_toggle <= 1'b0;
      req_write  <= 1'b0;
      req_addr   <= 4'd0;
      req_take   <= 1'b0;
      req_pop    <= 1'b0;
    end else if (byte_end) begin
      if (in_cmd) begin
        if (rx_byte[7]) begin
          // Read: fetch the first register, or peek at the stream head.
          req_toggle <= ~req_toggle;
          req_write  <= 1'b0;
          req_addr   <= rx_byte[3:0];
          req_take   <= 1'b0;
          req_pop    <= 1'b0;
        end
      end else if (is_read) begin
        if (stream && byte_idx[0]) begin
          // The low byte of a pixel was just loaded: the whole pixel is
          // taken, fetch the next one. The taken pixel is only confirmed
          // by the next request, so a pixel still unsent when CS_N rises is
          // sent again by the next read.
          req_toggle <= ~req_toggle;
          req_write  <= 1'b0;
          req_addr   <= ADDR_STREAM;
          req_take   <= 1'b1;
          req_pop    <= 1'b0;
        end else if (stream) begin
          // The high byte of a pixel was just loaded, so the previous pixel
          // (if any in this transaction) has been sent completely.
          if (sending_stream) begin
            req_toggle <= ~req_toggle;
            req_write  <= 1'b0;
            req_addr   <= ADDR_STREAM;
            req_take   <= 1'b0;
            req_pop    <= 1'b1;
          end
        end else if (reg_done) begin
          // Last byte of a register taken: fetch the next register.
          req_toggle <= ~req_toggle;
          req_write  <= 1'b0;
          req_addr   <= addr_inc;
          req_take   <= 1'b0;
          req_pop    <= 1'b0;
        end
      end else if (reg_done) begin
        // Fourth data byte received: write the register.
        req_toggle <= ~req_toggle;
        req_write  <= 1'b1;
        req_addr   <= addr;
        req_take   <= 1'b0;
        req_pop    <= 1'b0;
      end
    end
  end

  // Write data, one byte at a time. It only changes 8 SCK periods after a
  // write request, which leaves the clk domain time to read it.
  always @(posedge sck) begin
    if (byte_end && !in_cmd && !is_read) wr_data <= {wr_data[23:0], rx_byte};
  end

  // MISO changes on the falling edge. In mode 0 the first bit is the reset
  // value (0) before any edge; in mode 3 the first falling edge loads it.
  always @(negedge sck or posedge frame_rst) begin
    if (frame_rst) miso_q <= 1'b0;
    else           miso_q <= tx[7];
  end

  assign miso = miso_q;

endmodule
