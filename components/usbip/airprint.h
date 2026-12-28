// AirUSB, GPL-3.0. USB printer ownership, IPP/RAW discovery and print workers.
#pragma once

#include "airprint_ipp.h"
#include "usb/usb_host.h"
#include <mutex>

namespace esphome::usbip {
struct USBDevice;

namespace airprint {

class Service : public Output {
 public:
  static Service &get();
  void device_added(usb_host_client_handle_t client, usb_device_handle_t dev, const USBDevice &info);
  void device_removed();
  bool claim_usbip() { return port_.claim(Port::Owner::USBIP); }
  void release_usbip() { port_.release(Port::Owner::USBIP); }
  bool available(uint32_t generation) const override;
  bool start(RequestBody &body, uint32_t generation) override;

 private:
  Service() = default;
  void serve_();
  void print_();
  void print_raw_();
  bool start_raw_(int fd, uint32_t generation);
  bool write_(const uint8_t *data, size_t size);
  bool write_raw_(const uint8_t *data, size_t size);

  Port port_;
  Protocol protocol_;
  mutable std::mutex mutex_;
  Printer printer_{};
  usb_device_handle_t dev_{};
  uint8_t ep_{};
  uint32_t generation_{};
  bool server_started_{};
  int raw_fd_{-1};

  // Owned by one worker at a time (IPP or RAW) from start until its final USB
  // completion. Port ownership keeps the workers mutually exclusive.
  RequestBody job_;
  uint32_t job_generation_{};
  bool job_hbp_{};
  usb_transfer_t *bulk_{};
};

}  // namespace airprint
}  // namespace esphome::usbip
