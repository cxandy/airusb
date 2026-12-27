#include "airprint_raw.h"

#include <cerrno>
#include <sys/socket.h>
#ifdef ESP_PLATFORM
#include "lwip/sockets.h"
#endif

namespace esphome::usbip::airprint {
namespace {
constexpr uint32_t SLICE_MS = 200;
}

RawResult pump_raw(int fd, RawSink &sink, uint32_t idle_ms, RawAlive alive, void *ctx) {
  RawResult result;
  uint8_t buf[4096];
  uint32_t idle = 0;
  for (;;) {
    if (alive && !alive(ctx)) {
      result.error = true;
      return result;
    }
    fd_set set;
    FD_ZERO(&set);
    FD_SET(fd, &set);
    timeval timeout{};
    timeout.tv_sec = 0;
    timeout.tv_usec = SLICE_MS * 1000;
    const int ready = select(fd + 1, &set, nullptr, nullptr, &timeout);
    if (ready < 0) {
#ifdef ESP_PLATFORM
      if (errno == EINTR) continue;
#endif
      result.error = true;
      return result;
    }
    if (ready == 0) {
      idle += SLICE_MS;
      if (idle_ms && idle >= idle_ms) return result;
      continue;
    }
    const auto n = recv(fd, reinterpret_cast<char *>(buf), sizeof(buf), 0);
    if (n == 0) return result;
    if (n < 0) {
#ifdef ESP_PLATFORM
      if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
#endif
      result.error = true;
      return result;
    }
    idle = 0;
    if (!sink.write(buf, static_cast<size_t>(n))) {
      result.error = true;
      return result;
    }
    result.bytes += static_cast<size_t>(n);
  }
}

}  // namespace esphome::usbip::airprint
