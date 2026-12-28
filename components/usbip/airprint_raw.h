// AirUSB, GPL-3.0. Unidirectional RAW/JetDirect (TCP 9100) stream pump.
#pragma once

#include <cstddef>
#include <cstdint>

namespace esphome::usbip::airprint {

class RawSink {
 public:
  // Must accept every chunk (up to 4096 bytes) or the job is aborted.
  virtual bool write(const uint8_t *data, size_t size) = 0;
  virtual ~RawSink() = default;
};

struct RawResult {
  size_t bytes{};
  bool error{};
};

// Returns false when the device behind the job has gone; lets a worker stop
// without waiting for the client to close the connection.
using RawAlive = bool (*)(void *);

// Reads from fd until EOF, idle timeout or sink failure. The caller keeps
// ownership of fd. An idle connection ends the job normally so whatever was
// already forwarded is flushed to the printer.
RawResult pump_raw(int fd, RawSink &sink, uint32_t idle_ms, RawAlive alive = nullptr, void *ctx = nullptr);

}  // namespace esphome::usbip::airprint
