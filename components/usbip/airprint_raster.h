// AirUSB, GPL-3.0. Apple Raster (URF) to Epson ESC/P-R or Brother HBP, A4 plain paper.
#pragma once
#include <cstddef>
#include <cstdint>

namespace esphome::usbip::airprint {

using Write = bool (*)(void *arg, const uint8_t *bytes, size_t size);
struct RasterResult {
  uint32_t pages{};
  uint32_t rows{};
  size_t bytes{};
  const char *error{};
};

// A complete, spooled URF document. Reject unsupported jobs before sending
// any data to USB. A false return from the sink stops conversion immediately.
// hbp selects Brother HBP (600 dpi 1-bit output in the 4832x6816 printable
// window; 300/360 dpi input is scaled and sRGB24 is converted to grayscale);
// otherwise Epson ESC/P-R color at 300/360 dpi.
RasterResult print_raster(const uint8_t *data, size_t size, Write write, void *arg, bool hbp = false);

}  // namespace esphome::usbip::airprint
