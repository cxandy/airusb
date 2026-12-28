#include "esphome/core/defines.h"
#ifdef USE_USBIP_AIRPRINT

#include "airprint.h"
#include "airprint_http.h"
#include "airprint_raw.h"
#include "local_usb_control.h"
#include "airprint_raster.h"
#include "usbip_component.h"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <utility>
#include <sys/socket.h>
#include <unistd.h>
#include "esphome/core/application.h"
#include "esphome/core/log.h"
#include "esp_mac.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "mdns.h"
#ifdef ESP_PLATFORM
#include "lwip/sockets.h"
#endif

namespace esphome::usbip::airprint {
namespace {
constexpr const char *TAG = "airprint";
// A RAW client may pause while the printer feeds paper. End the job only after
// this much silence with no bytes arriving.
constexpr uint32_t RAW_IDLE_MS = 30000;

bool read_id(usb_host_client_handle_t client, usb_device_handle_t dev, uint8_t iface, char *id, size_t capacity) {
  LocalControl control(8 + 255);
  auto *t = control.transfer();
  if (!t) return false;
  constexpr uint8_t request[] = {0xa1, 0, 0, 0, 0, 0, 255, 0};
  t->device_handle = dev;
  t->bEndpointAddress = 0;
  t->num_bytes = 8 + 255;
  memcpy(t->data_buffer, request, sizeof(request));
  t->data_buffer[5] = iface;

  if (control.submit(client, 2000) && t->actual_num_bytes > 10) {
    const uint8_t *p = t->data_buffer + 8;
    const size_t got = size_t(t->actual_num_bytes) - 8;
    // IEEE 1284 normally starts with a two-byte big-endian length. Some
    // devices (e.g. Brother MFC-7420) return a bogus prefix instead, so skip
    // any leading bytes up to the first known ID field.
    size_t start = 0;
    if (got >= 2) {
      const unsigned declared = (unsigned(p[0]) << 8) | p[1];
      if (declared == got - 2 || declared == got) start = 2;
    }
    if (!start) {
      for (size_t k = 0; k + 4 <= got && k < 16; ++k) {
        if (!memcmp(p + k, "MFG:", 4) || !memcmp(p + k, "MDL:", 4) ||
            (k + 13 <= got && !memcmp(p + k, "MANUFACTURER:", 13))) {
          start = k;
          break;
        }
      }
    }
    const size_t length = std::min(got - start, size_t(255));
    if (start < got && length > 3 && length < capacity) {
      memcpy(id, p + start, length);
      id[length] = '\0';
      return true;
    }
  }
  return false;
}

bool advertise(const Printer &p) {
  const bool hbp = p.kind == PrinterKind::Hbp;
  char product[52];
  snprintf(product, sizeof(product), "(%s)", p.model);
  mdns_txt_item_t txt[] = {
      {"txtvers", "1"}, {"qtotal", "1"}, {"rp", "ipp/print"}, {"ty", p.description},
      {"product", product}, {"pdl", FORMATS}, {"URF", hbp ? URF_HBP : URF}, {"kind", "document"},
      {"Color", hbp ? "F" : "T"}, {"Duplex", "F"}, {"Scan", "F"}, {"Fax", "F"}, {"priority", "50"},
      {"usb_MFG", p.make}, {"usb_MDL", p.model}, {"PaperMax", "legal-A4"}, {"Copies", "F"},
      {"Transparent", "T"}, {"Binary", "T"}, {"note", "AirUSB"}, {"UUID", p.uuid + 9},
  };
  char instance[64];
  snprintf(instance, sizeof(instance), "%.42s @ %.17s", p.description, App.get_name().c_str());
  if (mdns_service_add(instance, "_ipp", "_tcp", 631, txt, sizeof(txt) / sizeof(*txt)) != ESP_OK)
    return false;
  // iOS browses this subtype when choosing a printer.
  if (mdns_service_subtype_add_for_host(nullptr, "_ipp", "_tcp", nullptr, "_universal") != ESP_OK) {
    mdns_service_remove("_ipp", "_tcp");
    return false;
  }
  ESP_LOGI(TAG, "Advertising %s on %s", instance, p.uri);
  return true;
}

bool advertise_raw(const Printer &p) {
  char product[52];
  snprintf(product, sizeof(product), "(%s)", p.model);
  char admin[96];
  snprintf(admin, sizeof(admin), "http://%s.local/", App.get_name().c_str());
  mdns_txt_item_t txt[] = {
      {"txtvers", "1"}, {"qtotal", "1"}, {"rp", "raw"}, {"ty", p.description},
      {"product", product}, {"note", "AirUSB"}, {"adminurl", admin}, {"priority", "50"},
      {"pdl", "application/octet-stream"}, {"UUID", p.uuid + 9},
  };
  char instance[64];
  snprintf(instance, sizeof(instance), "%.42s @ %.17s", p.description, App.get_name().c_str());
  if (mdns_service_add(instance, "_pdl-datastream", "_tcp", 9100, txt, sizeof(txt) / sizeof(*txt)) != ESP_OK)
    return false;
  ESP_LOGI(TAG, "Advertising RAW 9100: %s", instance);
  return true;
}
}  // namespace

Service &Service::get() {
  static Service instance;
  return instance;
}

void Service::device_added(usb_host_client_handle_t client, usb_device_handle_t dev, const USBDevice &info) {
  // Use only a bulk OUT endpoint belonging to the printer interface. A
  // multifunction device can also expose a scanner with its own bulk pipes.
  // AirPrint needs a converter-compatible IEEE-1284 device ID (ESC/P-R or
  // Brother HBP); RAW 9100 works with any printer interface.
  for (unsigned i = 0; i < info.num_interfaces && i < 8; i++) {
    const auto &iface = info.interfaces[i];
    if (iface.interface_class != 7) continue;
    for (unsigned j = 0; j < info.num_endpoints && j < 16; j++) {
      const auto &ep = info.endpoints[j];
      if (ep.iface != iface.interface_number || ep.alt || (ep.attributes & 3) != 2 ||
          (ep.address & 0x80) || !ep.address) continue;
      char id[256]{};
      const bool have_id = read_id(client, dev, iface.interface_number, id, sizeof(id));
      uint8_t mac[6]{};
      if (esp_read_mac(mac, ESP_MAC_WIFI_STA) != ESP_OK) memset(mac, 0, sizeof(mac));
      const char *hostname = App.get_name().c_str();
      Printer p;
      const bool airprint = have_id && identify(id, hostname, mac, p);
      if (!airprint) {
        describe(have_id ? id : nullptr, hostname, mac, p);
        ESP_LOGI(TAG, "RAW 9100 printer: %s (no AirPrint converter)", p.description);
      }
      std::lock_guard<std::mutex> lock(mutex_);
      if (!server_started_) {
        server_started_ = xTaskCreatePinnedToCore([](void *ctx) { static_cast<Service *>(ctx)->serve_(); },
                                                 "ipp", 8192, this, 3, nullptr, 1) == pdPASS;
        if (!server_started_) {
          ESP_LOGE(TAG, "Could not start printer listener");
          return;
        }
      }
      p.generation = ++generation_;
      printer_ = p;
      ep_ = ep.address;
      dev_ = dev;
      return;
    }
  }
}

void Service::device_removed() {
  std::lock_guard<std::mutex> lock(mutex_);
  dev_ = nullptr;
  ++generation_;
}

bool Service::available(uint32_t generation) const {
  std::lock_guard<std::mutex> lock(mutex_);
  return dev_ && generation == generation_ && port_.available();
}

void Service::serve_() {
  Listener ipp, raw;
  Printer current;
  bool ipp_announced = false, raw_announced = false;
  for (;;) {
    Printer p;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (dev_) p = printer_;
    }
    if (current.generation != p.generation) {
      if (ipp_announced) mdns_service_remove("_ipp", "_tcp");
      if (raw_announced) mdns_service_remove("_pdl-datastream", "_tcp");
      ipp_announced = raw_announced = false;
      ipp.stop();
      raw.stop();
      current = p;
    }
    if (!current.generation) {
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }
    if (!raw.port() && !raw.open(9100)) {
      ESP_LOGW(TAG, "Could not listen on TCP 9100, retrying");
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    if (!raw_announced) {
      raw_announced = advertise_raw(current);
      if (!raw_announced) {
        vTaskDelay(pdMS_TO_TICKS(1000));
        continue;
      }
    }
    if (current.airprint_supported) {
      if (!ipp.port() && !ipp.open(631)) {
        ESP_LOGW(TAG, "Could not listen on TCP 631, retrying");
        vTaskDelay(pdMS_TO_TICKS(2000));
        continue;
      }
      if (!ipp_announced) {
        ipp_announced = advertise(current);
        if (!ipp_announced) {
          vTaskDelay(pdMS_TO_TICKS(1000));
          continue;
        }
      }
      int fd = ipp.next();
      if (fd >= 0) serve_client(fd, protocol_, current, *this);
    }
    int fd = raw.next();
    if (fd >= 0 && !start_raw_(fd, current.generation)) {
      ESP_LOGW(TAG, "RAW 9100: printer busy, rejecting job");
      struct linger sl = {1, 0};
      setsockopt(fd, SOL_SOCKET, SO_LINGER, &sl, sizeof(sl));
      close(fd);
    }
  }
}

bool Service::start_raw_(int fd, uint32_t generation) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!dev_ || generation != generation_ || !port_.claim(Port::Owner::RAW)) return false;
  job_generation_ = generation;
  raw_fd_ = fd;
  if (xTaskCreatePinnedToCore([](void *ctx) {
        static_cast<Service *>(ctx)->print_raw_();
        vTaskDelete(nullptr);
      }, "raw9100", 6144, this, 3, nullptr, 1) == pdPASS) return true;
  raw_fd_ = -1;
  job_generation_ = 0;
  port_.release(Port::Owner::RAW);
  return false;
}

bool Service::start(RequestBody &body, uint32_t generation) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!dev_ || generation != generation_ || !port_.claim(Port::Owner::PRINTER)) return false;
  job_generation_ = generation;
  job_hbp_ = printer_.kind == PrinterKind::Hbp;
  job_ = std::move(body);
  if (xTaskCreatePinnedToCore([](void *ctx) {
        static_cast<Service *>(ctx)->print_();
        vTaskDelete(nullptr);
      }, "escpr", 6144, this, 3, nullptr, 1) == pdPASS) return true;
  body = std::move(job_);
  port_.release(Port::Owner::PRINTER);
  return false;
}

void Service::print_() {
  bool ok = false;
  if (usb_host_transfer_alloc(4096, 0, &bulk_) == ESP_OK) {
    bulk_->context = xTaskGetCurrentTaskHandle();
    bulk_->callback = [](usb_transfer_t *t) { xTaskNotifyGive(static_cast<TaskHandle_t>(t->context)); };
    auto write = [](void *ctx, const uint8_t *bytes, size_t n) {
      return static_cast<Service *>(ctx)->write_(bytes, n);
    };
    auto result = print_raster(job_.data.get() + job_.offset, job_.size - job_.offset, write, this, job_hbp_);
    usb_host_transfer_free(bulk_);
    bulk_ = nullptr;
    ok = !result.error;
    if (ok) ESP_LOGI(TAG, "Sent %lu pages, %u bytes", (unsigned long) result.pages, (unsigned) result.bytes);
    else ESP_LOGW(TAG, "Print job aborted: %s", result.error);
  } else {
    ESP_LOGE(TAG, "No USB transfer buffer for print job");
  }
  job_ = {};
  protocol_.complete(ok);
  port_.release(Port::Owner::PRINTER);
}

void Service::print_raw_() {
  struct UsbSink : RawSink {
    Service *service;
    explicit UsbSink(Service *s) : service(s) {}
    bool write(const uint8_t *data, size_t size) override { return service->write_raw_(data, size); }
  };
  int fd;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    fd = raw_fd_;
  }
  bool ok = false;
  size_t bytes = 0;
  if (usb_host_transfer_alloc(4096, 0, &bulk_) == ESP_OK) {
    bulk_->context = xTaskGetCurrentTaskHandle();
    bulk_->callback = [](usb_transfer_t *t) { xTaskNotifyGive(static_cast<TaskHandle_t>(t->context)); };
    auto alive = [](void *ctx) {
      auto *s = static_cast<Service *>(ctx);
      std::lock_guard<std::mutex> lock(s->mutex_);
      return s->dev_ != nullptr && s->job_generation_ == s->generation_;
    };
    UsbSink sink(this);
    auto result = pump_raw(fd, sink, RAW_IDLE_MS, alive, this);
    bytes = result.bytes;
    ok = !result.error;
    usb_host_transfer_free(bulk_);
    bulk_ = nullptr;
  } else {
    ESP_LOGE(TAG, "No USB transfer buffer for RAW job");
  }
  close(fd);
  {
    std::lock_guard<std::mutex> lock(mutex_);
    raw_fd_ = -1;
    job_generation_ = 0;
  }
  if (ok) ESP_LOGI(TAG, "RAW 9100: sent %u bytes", (unsigned) bytes);
  else ESP_LOGW(TAG, "RAW 9100: job aborted after %u bytes", (unsigned) bytes);
  port_.release(Port::Owner::RAW);
}

bool Service::write_raw_(const uint8_t *data, size_t size) {
  const size_t capacity = size_t(bulk_->data_buffer_size);
  while (size) {
    const size_t chunk = std::min(size, capacity);
    memcpy(bulk_->data_buffer, data, chunk);
    bulk_->num_bytes = chunk;
    {
      std::lock_guard<std::mutex> lock(mutex_);
      if (!dev_ || job_generation_ != generation_) return false;
      bulk_->device_handle = dev_;
      bulk_->bEndpointAddress = ep_;
      if (usb_host_transfer_submit(bulk_) != ESP_OK) return false;
    }
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    if (bulk_->status != USB_TRANSFER_STATUS_COMPLETED) return false;
    if (bulk_->actual_num_bytes <= 0 || size_t(bulk_->actual_num_bytes) > chunk) return false;
    data += bulk_->actual_num_bytes;
    size -= size_t(bulk_->actual_num_bytes);
  }
  return true;
}

bool Service::write_(const uint8_t *data, size_t size) {
  if (size > bulk_->data_buffer_size) return false;
  memcpy(bulk_->data_buffer, data, size);
  bulk_->num_bytes = size;
  {
    // Do not hold the device lock while waiting for a printer to feed paper.
    // On unplug the host callback finishes the transfer with NO_DEVICE.
    std::lock_guard<std::mutex> lock(mutex_);
    if (!dev_ || job_generation_ != generation_) return false;
    bulk_->device_handle = dev_;
    bulk_->bEndpointAddress = ep_;
    if (usb_host_transfer_submit(bulk_) != ESP_OK) return false;
  }
  ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
  return bulk_->status == USB_TRANSFER_STATUS_COMPLETED && bulk_->actual_num_bytes == int(size);
}

}  // namespace esphome::usbip::airprint
#endif
