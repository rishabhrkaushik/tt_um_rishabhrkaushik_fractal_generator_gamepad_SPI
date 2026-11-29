// SPDX-License-Identifier: Apache-2.0
// Verilator pin-level harness for test_stream.py (test 11).
//
// Drives tt_um_rishabhrkaushik_fractal_generator_gamepad_SPI only through its pins, like the real board: a
// bit-banged SPI master (mode 0, SCK = clk / 2) on uio[0..3] and the
// gamepad Pmod (latch/clk/data on ui_in[4..6], Pmod clock = clk / 8), with
// ui_in[7] selecting the control mode. All input changes happen while clk is
// low (half way through a cycle).
//
// Commands, one per line on stdin (# starts a comment):
//   mode 0|1           ui_in[7]: 0 gamepad, 1 SPI; waits for the synchronizer
//   pad HEX            send one 12-bit gamepad report, then latch
//   w ADDR HEX         SPI register write (ADDR 0 .. 15)
//   r ADDR             SPI register read, prints "r ADDR HEX"
//   ticks N            run N clock cycles
//   mark LABEL         prints "mark LABEL CYCLE" (the current cycle)
//   stream N FILE      read the SPI pixel stream until N pixels arrived
//                      (0xFFFF filler is skipped) and write them to FILE as
//                      little-endian uint16; prints "stream N CYCLES"
// Progress goes to stderr; every result line goes to stdout.

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#include "Vtt_um_rishabhrkaushik_fractal_generator_gamepad_SPI.h"
#include "verilated.h"

namespace {

constexpr int CS = 0, MOSI = 1, MISO = 2, SCK = 3;
constexpr int PAD_LATCH = 4, PAD_CLK = 5, PAD_DATA = 6, MODE = 7;
constexpr int PAD_HALF = 4;   // Pmod clock half period, in clk cycles.
constexpr int STREAM_SLOTS = 256;  // Pixel slots per stream transaction.

struct Harness {
  Vtt_um_rishabhrkaushik_fractal_generator_gamepad_SPI* top;
  uint64_t cycle = 0;
  uint8_t ui = 0;
  uint8_t uio = 1 << CS;

  explicit Harness(Vtt_um_rishabhrkaushik_fractal_generator_gamepad_SPI* t) : top(t) {}

  // Inputs change while clk is low; then one rising and falling edge.
  void apply() {
    top->ui_in = ui;
    top->uio_in = uio;
    top->eval();
  }
  void tick(uint64_t n = 1) {
    for (uint64_t i = 0; i < n; i++) {
      top->clk = 1;
      top->eval();
      top->clk = 0;
      top->eval();
      cycle++;
    }
  }
  void set(uint8_t& reg, int bit, int v) {
    reg = (reg & ~(1u << bit)) | ((v & 1u) << bit);
    apply();
  }

  void reset() {
    top->ena = 1;
    top->clk = 0;
    top->rst_n = 0;
    apply();
    tick(10);
    top->rst_n = 1;
    apply();
    tick(4);
  }

  // One SPI bit (mode 0): MOSI set while SCK is low, both sides sample on
  // the rising edge, the slave shifts MISO on the falling edge.
  int spi_bit(int b) {
    set(uio, MOSI, b);
    tick();
    int miso = (top->uio_out >> MISO) & 1;
    set(uio, SCK, 1);
    tick();
    set(uio, SCK, 0);
    return miso;
  }
  uint8_t spi_byte(uint8_t out) {
    uint8_t in = 0;
    for (int i = 7; i >= 0; i--) in = (in << 1) | spi_bit((out >> i) & 1);
    return in;
  }
  void cs(int low) {
    set(uio, CS, !low);
    tick();
  }

  void spi_write(int addr, uint32_t v) {
    cs(1);
    spi_byte(addr & 0xF);
    for (int i = 3; i >= 0; i--) spi_byte((v >> (8 * i)) & 0xff);
    cs(0);
    tick(2);
  }
  uint32_t spi_read(int addr) {
    cs(1);
    spi_byte(0x80 | (addr & 0xF));
    spi_byte(0);  // Dummy.
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) v = (v << 8) | spi_byte(0);
    cs(0);
    tick(2);
    return v;
  }

  void pad_report(uint32_t bits) {
    for (int i = 11; i >= 0; i--) {
      set(ui, PAD_DATA, (bits >> i) & 1);
      tick(PAD_HALF);
      set(ui, PAD_CLK, 1);
      tick(PAD_HALF);
      set(ui, PAD_CLK, 0);
    }
    set(ui, PAD_DATA, 0);
    tick(PAD_HALF);
    set(ui, PAD_LATCH, 1);
    tick(PAD_HALF);
    set(ui, PAD_LATCH, 0);
    tick(12);  // Receiver + press logic settle.
  }

  uint64_t stream(uint64_t n, const std::string& file) {
    std::vector<uint16_t> px;
    px.reserve(n);
    uint64_t c0 = cycle, next_report = 0;
    while (px.size() < n) {
      cs(1);
      spi_byte(0x87);
      spi_byte(0);
      uint64_t want = n - px.size();
      int slots = want < STREAM_SLOTS ? (int)want : STREAM_SLOTS;
      for (int s = 0; s < slots; s++) {
        uint16_t v = spi_byte(0) << 8;
        v |= spi_byte(0);
        if (v != 0xFFFF) px.push_back(v);
      }
      cs(0);
      tick(2);
      if (px.size() * 20 >= next_report * n) {
        fprintf(stderr, "progress %llu/%llu cycle %llu\n",
                (unsigned long long)px.size(), (unsigned long long)n,
                (unsigned long long)cycle);
        next_report++;
      }
    }
    if (px.size() > n) {
      fprintf(stderr, "error: %zu pixels for %llu\n", px.size(),
              (unsigned long long)n);
      exit(2);
    }
    FILE* f = fopen(file.c_str(), "wb");
    if (!f) {
      perror(file.c_str());
      exit(2);
    }
    fwrite(px.data(), sizeof(uint16_t), px.size(), f);
    fclose(f);
    return cycle - c0;
  }
};

}  // namespace

int main(int argc, char** argv) {
  Verilated::commandArgs(argc, argv);
  auto* top = new Vtt_um_rishabhrkaushik_fractal_generator_gamepad_SPI;
  Harness h(top);
  h.reset();

  std::string line;
  while (std::getline(std::cin, line)) {
    auto hash = line.find('#');
    if (hash != std::string::npos) line.resize(hash);
    std::istringstream in(line);
    std::string cmd;
    if (!(in >> cmd)) continue;
    if (cmd == "mode") {
      int m;
      in >> m;
      h.set(h.ui, MODE, m);
      h.tick(4);
    } else if (cmd == "pad") {
      std::string hex;
      in >> hex;
      h.pad_report(std::stoul(hex, nullptr, 16));
    } else if (cmd == "w") {
      int a;
      std::string hex;
      in >> a >> hex;
      h.spi_write(a, std::stoul(hex, nullptr, 16));
    } else if (cmd == "r") {
      int a;
      in >> a;
      printf("r %d %08x\n", a, h.spi_read(a));
      fflush(stdout);
    } else if (cmd == "ticks") {
      uint64_t n;
      in >> n;
      h.tick(n);
    } else if (cmd == "mark") {
      std::string label;
      in >> label;
      printf("mark %s %llu\n", label.c_str(),
             (unsigned long long)h.cycle);
      fflush(stdout);
    } else if (cmd == "stream") {
      uint64_t n;
      std::string file;
      in >> n >> file;
      uint64_t c = h.stream(n, file);
      printf("stream %llu %llu\n", (unsigned long long)n,
             (unsigned long long)c);
      fflush(stdout);
    } else {
      fprintf(stderr, "unknown command: %s\n", cmd.c_str());
      return 2;
    }
  }
  printf("cycles %llu\n", (unsigned long long)h.cycle);
  top->final();
  delete top;
  return 0;
}
