`default_nettype none
`timescale 1ns / 1ps

// Unit test bench for src/spi_slave.v on its own (no register file, no
// clk). cocotb (test_spi_slave.py) drives the SPI pins and plays the clk
// domain: it answers each request on rd_data. See README.md in this folder.
module tb_spi_slave ();

  initial begin
    $dumpfile("tb_spi_slave.fst");
    $dumpvars(0, tb_spi_slave);
    #1;
  end

  reg         rst_n;
  reg         cs_n;
  reg         sck;
  reg         mosi;
  wire        miso;
  wire        req_toggle;
  wire        req_write;
  wire [3:0]  req_addr;
  wire        req_take;
  wire        req_pop;
  wire [31:0] wr_data;
  reg  [31:0] rd_data;

  // Waveform aids, not part of the design:
  //   rise_no    rising SCK edges since CS_N fell: N after edge rN of the
  //              tables in README.md (0 while CS_N is high).
  //   rise_total rising SCK edges since time 0, never reset.
  reg [15:0] rise_no = 16'd0;
  reg [31:0] rise_total = 32'd0;
  always @(posedge sck or posedge cs_n) begin
    if (cs_n) rise_no <= 16'd0;
    else      rise_no <= rise_no + 16'd1;
  end
  always @(posedge sck) rise_total <= rise_total + 32'd1;

  spi_slave dut (
    .rst_n(rst_n),
    .cs_n(cs_n),
    .sck(sck),
    .mosi(mosi),
    .miso(miso),
    .req_toggle(req_toggle),
    .req_write(req_write),
    .req_addr(req_addr),
    .req_take(req_take),
    .req_pop(req_pop),
    .wr_data(wr_data),
    .rd_data(rd_data)
  );

endmodule
