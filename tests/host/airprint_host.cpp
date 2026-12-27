// AirUSB, GPL-3.0. Run the production IPP, RAW and raster code against file sinks.
#include "airprint_http.h"
#include "airprint_raw.h"
#include "airprint_raster.h"

#include <cassert>
#include <cstdio>
#include <cstring>
#include <utility>
#include <sys/socket.h>
#include <unistd.h>

using namespace esphome::usbip::airprint;

class FileSink : public Output {
 public:
  FileSink(Protocol &protocol, const char *path, bool hbp) : protocol_(protocol), path_(path), hbp_(hbp) {}
  bool available(uint32_t generation) const override { return generation == 1; }
  bool start(RequestBody &body, uint32_t generation) override {
    if (!available(generation)) return false;
    auto data = std::move(body.data);
    FILE *fp = fopen(path_, "wb");
    assert(fp);
    const auto write = [](void *file, const uint8_t *buf, size_t n) {
      assert(n && n <= 4096);
      return fwrite(buf, 1, n, static_cast<FILE *>(file)) == n;
    };
    auto result = print_raster(data.get() + body.offset, body.size - body.offset, write, fp, hbp_);
    fclose(fp);
    protocol_.complete(!result.error);
    return true;
  }

 private:
  Protocol &protocol_;
  const char *path_;
  bool hbp_;
};

class FileRawSink : public RawSink {
 public:
  explicit FileRawSink(const char *path) {
    fp_ = fopen(path, "wb");
    assert(fp_);
  }
  ~FileRawSink() override { fclose(fp_); }
  bool write(const uint8_t *data, size_t n) override {
    assert(n && n <= 4096);
    return fwrite(data, 1, n, fp_) == n;
  }

 private:
  FILE *fp_;
};

int run_raw(const char *path) {
  Listener listener;
  if (!listener.open(0)) return 1;
  printf("%u\n", listener.port());
  fflush(stdout);
  while (true) {
    int fd = listener.next();
    if (fd < 0) continue;
    RawResult result;
    {
      FileRawSink sink(path);
      result = pump_raw(fd, sink, 1000);
    }
    close(fd);
    printf("done %zu %d\n", result.bytes, result.error ? 1 : 0);
    fflush(stdout);
  }
}

int main(int argc, char **argv) {
  assert(argc == 2 || argc == 3);
  Port port;
  assert(port.claim(Port::Owner::RAW));
  assert(!port.claim(Port::Owner::USBIP));
  assert(!port.claim(Port::Owner::PRINTER));
  assert(!port.claim(Port::Owner::RAW));
  port.release(Port::Owner::USBIP);  // wrong owner must not release RAW
  assert(!port.available());
  port.release(Port::Owner::RAW);
  assert(port.available());
  assert(port.claim(Port::Owner::PRINTER));
  assert(!port.claim(Port::Owner::USBIP));
  assert(!port.claim(Port::Owner::RAW));
  port.release(Port::Owner::USBIP);
  assert(!port.available());
  port.release(Port::Owner::PRINTER);
  assert(port.claim(Port::Owner::USBIP));
  assert(!port.claim(Port::Owner::PRINTER));
  assert(!port.claim(Port::Owner::RAW));
  port.release(Port::Owner::USBIP);
  assert(port.available());
  if (argc == 3 && !strcmp(argv[2], "raw")) return run_raw(argv[1]);

  const uint8_t mac[6] = {2, 0, 0, 0, 0, 1};
  const bool hbp = argc == 3 && !strcmp(argv[2], "hbp");
  Printer p;
  Printer generic;
  describe("MFG:HP;MDL:LaserJet 1020;CMD:PJL,PCL;", "airusb", mac, generic);
  assert(!strcmp(generic.make, "HP") && !strcmp(generic.model, "LaserJet 1020"));
  assert(!strcmp(generic.description, "HP LaserJet 1020"));
  assert(!generic.airprint_supported && generic.kind == PrinterKind::Escpr);
  assert(!strcmp(generic.uri, "ipp://airusb.local:631/ipp/print"));
  assert(strlen(generic.uuid) == 45);
  describe(nullptr, "airusb", mac, generic);
  assert(!generic.make[0] && !strcmp(generic.model, "USB Printer"));
  assert(!strcmp(generic.description, "USB Printer") && !generic.airprint_supported);
  describe("ZZZ", "airusb", mac, generic);
  assert(!strcmp(generic.description, "USB Printer"));
  describe("MANUFACTURER:Brother;MODEL:Brother HL-2040;", "airusb", mac, generic);
  assert(!strcmp(generic.description, "Brother HL-2040"));
  if (hbp) {
    assert(!identify("MFG:Brother;CMD:PJL;MDL:HL-2040;CLS:PRINTER;", "airusb", mac, p));
    // MFC-7420 IEEE-1284 ID as reported by GET_DEVICE_ID.
    assert(identify("MFG:Brother;CMD:PJL,HBP;MDL:MFC-7420;CLS:PRINTER;", "airusb", mac, p));
    assert(p.kind == PrinterKind::Hbp && p.airprint_supported);
    assert(!strcmp(p.make, "Brother") && !strcmp(p.model, "MFC-7420"));
    assert(!strcmp(p.description, "Brother MFC-7420"));
    assert(strlen(p.uuid) == 45);
  } else {
    assert(!identify("MFG:Other;MDL:X;CMD:ESCPR1;", "airusb", mac, p));
    assert(!identify("MFG:EPSON;MDL:X;CMD:ESCPR2;", "airusb", mac, p));
    assert(!identify("MFG:EPSON;MDL:X;CMD:ESCPR10;", "airusb", mac, p));
    assert(!identify("MFG:EPSON;MDL:X;CMD:PCL;", "airusb", mac, p));
    assert(identify("MFG:EPSON;MDL:L3210 Series;CMD:ESCPL2,ESCPR1;", "airusb", mac, p));
    assert(p.kind == PrinterKind::Escpr && p.airprint_supported);
    assert(!strcmp(p.description, "EPSON L3210 Series"));
    assert(strlen(p.uuid) == 45);
  }
  p.generation = 1;
  Protocol protocol;
  FileSink sink(protocol, argv[1], hbp);
  Listener listener;
  if (!listener.open(0)) return 1;
  printf("%u\n", listener.port());
  fflush(stdout);
  while (true) {
    int fd = listener.next();
    if (fd >= 0) serve_client(fd, protocol, p, sink);
  }
}
