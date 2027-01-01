# AirUSB

**Make your USB devices wireless with a ~$5 ESP32-S3 board.**

![ESP32-S3](https://img.shields.io/badge/ESP32--S3-supported-blue)
![ESPHome](https://img.shields.io/badge/ESPHome-2026.3%2B-green)
![USB/IP](https://img.shields.io/badge/protocol-USB%2FIP-orange)
![License](https://img.shields.io/badge/license-GPL--3.0-lightgrey)
![Status](https://img.shields.io/badge/audio%20%26%20low--speed-experimental-yellow)

Printers, scanners, label printers, USB audio and more: plug the device into the board and use it from any PC on your Wi-Fi with its normal drivers.

**USB speeds:** USB 1.1 Full-Speed (12 Mbit/s) and USB 2.0 devices running at full speed, plus USB 1.0 Low-Speed (1.5 Mbit/s) HID devices through the bit-banged host. No High-Speed (480 Mbit/s): the ESP32-S3 has a full-speed USB controller.

The board can also run [AirPrint and AirPlay 1 audio](#airprint-and-airplay-experimental) directly. Both are experimental and opt-in. Native iPhone audio requires a compatible local receiver key.

## Tested devices

| Device | Type | Status |
|---|---|---|
| Epson L3210 | Ink-tank printer + scanner | ✅ print and scan |
| Brother MFC-7420 | Monochrome laser printer + scanner | ✅ AirPrint (HBP) print and USB/IP; scan via USB/IP |
| Xprinter XP-420B | Thermal label printer | ✅ |
| USB audio DAC (001f:0b21) | USB sound card | ✅ playback (experimental) |
| USB headset | Audio | ✅ playback (experimental) |
| Generic HID UPS | Low-Speed HID | ✅ via `ls_usb_hid` (experimental) |
| Logitech M105 mouse | Low-Speed HID | ✅ enumerates via `ls_usb_hid` |

Most USB printers and scanners should work: the board forwards raw USB, so the PC's own driver does the work. Tested something else? Open an issue and we'll add it.

AirUSB is open-source ESPHome firmware that turns an ESP32-S3 into a Wi-Fi
USB/IP server. Plug a USB device into the board; a Windows or
Linux PC on the same network attaches it as if it were plugged in locally, with
the manufacturer's normal drivers.

## Features

- 🖨️ **Printers and scanners over Wi-Fi**: print and scan with the stock drivers (CUPS/SANE on Linux, vendor drivers on Windows). No custom driver, no print server software.
- ⚡ **Fast for a $5 chip**: 400-700 KB/s on a good 2.4 GHz link (see below).
- 🔊 **USB audio over Wi-Fi** (*experimental*): isochronous transfers; tested with a USB DAC, speakers and headsets use the same path.
- 🐁 **Low-Speed USB host for HID devices such as UPS units** (*experimental*): a bit-banged driver in [`components/ls_usb_hid`](components/ls_usb_hid).
- 📡 **Discovery**: advertises itself over mDNS as `_usbip._tcp`; standard USB/IP on TCP 3240.
- 🔄 **Over-the-air updates** through ESPHome OTA after the first flash.
- 🛡️ **Self-healing**: stall recovery, stale-session takeover, optional VBUS power-cycle for a wedged device.
- 💡 **Status LED and restart button**: an optional single-color LED shows Wi-Fi and USB activity, and a 3-second hold on a GPIO0 button restarts the board (see [Wiring](#wiring)).

## What makes it different

- **Cheap, small and standard.** One ESP32-S3 board and a USB-A socket. It speaks plain USB/IP, so the PC side is the stock Linux `usbip` or [usbip-win2](https://github.com/vadimgrn/usbip-win2); nothing proprietary is required.
- **Throughput that was worked on.** The first working version (April 2026) printed at 120-130 KB/s. Single-submit URBs, a task pipeline, asynchronous bulk IN, a pre-allocated DMA transfer pool and Wi-Fi/TCP tuning brought it to 400-700 KB/s, close to what full-speed USB (12 Mbit/s) leaves after protocol overhead. The ESP32-S3 is a full-speed host; it has no high-speed USB. The steps and measurements are in [HOW-IT-WORKS.md](HOW-IT-WORKS.md).
- **Isochronous audio (experimental).** Besides bulk and control transfers, the firmware can forward isochronous endpoints, so a USB DAC can play from a PC over Wi-Fi (speakers and headsets use the same mechanism but are less tested). Playback from Linux (PipeWire) is tested; microphones and Windows are not. See [USB audio](#usb-audio-experimental).
- **Low-Speed devices via a bit-banged host (experimental).** Instead of the S3's USB controller, [`ls_usb_hid`](components/ls_usb_hid/README.md) drives the D+/D- pins directly from software to enumerate Low-Speed HID devices such as UPS units. It is a separate component, not part of the USB/IP firmware.
- **Honest about limits.** One device, one PC at a time, 2.4 GHz only, no encryption. See [Limitations](#limitations).

## Timeline

Started April 2026: first wireless print on April 6, 2026 at 120-130 KB/s. This public repository begins on December 4, 2026 with a squashed history of that work.

## Also in the ready-made AirUSB (not in this repository)

The commercial AirUSB device, built on this firmware, adds things that are not part of this open-source tree: **captive-portal Wi-Fi setup** from a phone (no reflashing to change networks), **Epson app support** (the Epson mobile apps use a separate SNMP handshake), and a one-click Windows app. See [airusb.app](https://airusb.app). The open-source firmware here uses plain ESPHome Wi-Fi configuration.

## Hardware

- An ESP32-S3 dev board **with octal PSRAM**, for example ESP32-S3-DevKitC-1
  **N16R8** (16 MB flash, 8 MB PSRAM). An N8R8 works too: set
  `flash_size: 8MB` in `airusb.yaml`. Boards without PSRAM, or with quad
  PSRAM (R2), need their own config.
- Or an **ESP32-S3 Super Mini** (4 MB flash, 2 MB PSRAM): use
  `airusb-supermini.yaml` instead. Its single USB-C port is the USB host, so you
  flash it first, then plug the device in through a USB-C OTG adapter and
  power the board from its 5V pin.
- A USB-A female socket (breakout board or salvaged).
- A 5 V supply that can power the board and the device's USB bus (≥1 A
  recommended). Printers have their own mains supply and draw little from VBUS.
- Optional: a USB load switch (SY6280, TPS2051, AP2553…) between 5 V and the
  socket's VBUS. It adds current limiting and lets the firmware power-cycle a
  stuck device.
- Optional: a single-color status LED (3.3 V, with a series resistor) and a
  momentary push button to GND for restarting the board by hand.

## Wiring

| USB-A socket | ESP32-S3                                                       |
|--------------|----------------------------------------------------------------|
| VBUS (pin 1) | 5 V, or the load switch output (switch EN → GPIO4)              |
| D− (pin 2)   | GPIO19                                                         |
| D+ (pin 3)   | GPIO20                                                         |
| GND (pin 4)  | GND                                                            |

| Optional part | Connection                                                      |
|---------------|-----------------------------------------------------------------|
| Status LED    | GPIO18 → 330 Ω–1 kΩ → LED anode; LED cathode → GND (high = on)  |
| Restart button | GPIO0 → button → GND (internal pull-up; low = pressed)         |

The status LED is enabled by default on GPIO18 (`status_led_gpio`): solid while
Wi-Fi is connected and idle, slow blink (1 Hz) while Wi-Fi is not connected
(setup AP or reconnecting), fast blink (5 Hz) while USB data is moving
(USB/IP, AirPrint, RAW 9100), and a rapid blink (6 Hz) once the restart button
has been held long enough. The button uses `restart_button_gpio` (default
`0`): hold it for `restart_hold_time` (default `3 s`) and release to restart;
releasing earlier does nothing. GPIO0 is also the ESP32-S3 BOOT strapping pin,
so holding the button while powering on still enters ROM download mode (used
for the first serial flash); the firmware waits for release before restarting,
so the reset boots normally. If a part is not fitted, simply leave that pin
unconnected; custom boards can change the pin or hold time by overriding these
substitutions in their own YAML.

Keep D+/D− short and twisted together. GPIO19/20 are the S3's native USB
pins, so the board's native "USB" connector can't be used for anything else
while this firmware runs. Use the "UART"/"COM" connector for flashing and
logs. On some DevKitC boards you can skip the socket and plug a USB-OTG
adapter into the native USB connector, but only if the board feeds 5 V to that
connector (on some boards this means bridging a solder jumper).

The VBUS-enable pin is set by the `vbus_gpio` substitution (default `4`). It
is optional: if VBUS is wired straight to 5 V, leave the default or point it
at any unused pin.

## Build and flash

No `secrets.yaml` is needed: the firmware contains no personal Wi-Fi or OTA
password. Wi-Fi is configured on the device after flashing (see below), so the
same image works for everyone and can be built by GitHub Actions.

You can either download a ready-made image from
[firmware-latest](https://github.com/cxandy/airusb/releases/tag/firmware-latest)
(flash `*.factory.bin` at offset 0 with `esptool.py`, e.g. via ESP Web Tools
using the `*-manifest.json` files), or build locally with
[ESPHome](https://esphome.io) 2026.3 or newer (`pip install esphome`):

```sh
esphome run airusb.yaml                # first time: over USB, on the UART port
```

Later updates can go over Wi-Fi (`esphome run airusb.yaml` and choose the
network target, or upload `*.ota.bin` through the board's web page). The first
flash has to be over serial, because the configuration uses QIO flash at 80 MHz,
which needs a new bootloader.

### First-boot Wi-Fi setup

With no saved network, the board starts an open **`AirUSB Setup`** access point
and a captive portal. Connect your phone or PC to that AP; the setup page opens
automatically (or visit `http://192.168.4.1/`). Pick your 2.4 GHz network and
enter its password — the credentials are stored on the board, and it reboots
into normal operation. To change networks later, use the Wi-Fi settings on the
board's web page (`http://airusb-XXXXXX.local/`).

When the board is online, it appears as `airusb-XXXXXX.local`, where XXXXXX is
the end of its MAC address. Open `http://airusb-XXXXXX.local/` for the
ESPHome status page (uptime, Wi-Fi signal, restart, USB port power). The web UI
is embedded in the firmware, so the page works on a LAN without internet access.

GitHub Actions builds the generic firmware on every push to `main`, publishes
`firmware-latest`, and on `vX.Y.Z` tags creates a versioned release with
`manifest.json` (an index of the OTA images). OTA has no password; use it only
on a trusted LAN, as noted in [Limitations](#limitations).

## AirPrint and AirPlay (experimental)

These optional builds run the receiver directly on the ESP32-S3. Use an
N16R8 board with 8 MB of PSRAM and a trusted local network with multicast
discovery enabled, then use the desired profile in place of `airusb.yaml`
(and configure Wi-Fi on first boot as described above).

| Profile | What to plug in | What to expect |
|---|---|---|
| [airusb-airprint.yaml](airusb-airprint.yaml) | Epson ESC/P-R or Brother HBP USB printer, or any printer for RAW 9100 | A4 printing through the system print dialog, plus a RAW 9100 (JetDirect) port |
| [airusb-airplay.yaml](airusb-airplay.yaml) | USB Audio Class 1 speaker or DAC | AirPlay 1 audio with the receiver requirements below |
| [airusb-apple.yaml](airusb-apple.yaml) | Either device, one at a time | The board advertises the service for the attached device |

The standard and SuperMini profiles leave both services out. USB/IP stays
available in all three optional builds. Detach a PC using the printer before
printing with AirPrint or RAW 9100. An active print job blocks new USB/IP
imports until the job finishes. [Importing a speaker on Linux](#use-it-from-linux) pauses
AirPlay. The receiver returns about three seconds after the PC detaches.

### AirPrint

With the printer attached, choose its entry in the Mac, iPhone or iPad print
dialog and select A4 plain paper. The board reads the IEEE 1284 device ID at
enumeration and advertises only the capabilities of the attached printer:

- **Epson ESC/P-R** (`ESCPR1`, e.g. L3210): one-sided A4 in color or
  grayscale, 300 or 360 dpi, with 3 mm margins. A Mac printed successfully on
  an L3210 in the bench test.
- **Brother HBP** (`CMD:PJL,HBP`, e.g. MFC-7420): one-sided A4 monochrome at
  600 dpi using the brlaser-compatible 4832×6816 px printable window. This
  wire format and crop were physically verified on an MFC-7420 in the
  WiFi-PrintServer validation build. Other Brother models that report HBP are
  candidates; the MFC-7420's non-standard device-ID length prefix is handled.

Each job accepts one Apple Raster (`image/urf`) document of up to 6 MiB of
compressed data and 200 pages; only one job is active at a time. The sender
renders PDFs and images; the board converts Apple Raster to ESC/P-R or HBP.
A completed job means the USB printer accepted the data. Use USB/IP with the
manufacturer's driver for scanning or other paper sizes, and detach it before
printing.

**RAW 9100 (JetDirect / AppSocket).** The same `airusb-airprint.yaml` build
also listens on TCP 9100 and forwards the received bytes unmodified to the
attached printer interface, so any Printer Class USB device (PCL, PostScript,
ESC/P-R, Brother HBP, label printers, plain text) can be used as a RAW network
printer from Windows, macOS or Linux with the manufacturer's driver. RAW is
available even when the printer's IEEE-1284 ID does not match an AirPrint
converter, and it is advertised as `_pdl-datastream._tcp` (`rp=raw`). The
channel is unidirectional: there is no PJL back-channel or status readback,
and a job only starts when neither USB/IP nor an AirPrint job owns the port
(concurrent jobs are rejected). Add the printer as "Raw" / "JetDirect-Socket"
port 9100 and disable bidirectional support in the driver when it asks. This
passes the driver's own printer language through; A4 raster conversion and
iPhone/iPad printing stay with AirPrint above.

### AirPlay 1 audio

**iPhone playback requires a compatible receiver key.** The examples build
without a key and accept only senders that support clear RAOP audio. For
native Apple senders, configure an authorized, compatible 2048-bit RSA
receiver PEM in `airusb-airplay.yaml`. The combined profile inherits it.

```yaml
usbip:
  airplay:
    name: "Kitchen speaker"
    key_file: airplay-receiver.pem
```

Keep the unencrypted PEM local. The build embeds it in the firmware, so
keep the resulting images private too. A random test key works only with a
matching test sender. This repository ships no receiver key.

Connect a stereo USB Audio Class 1 device supporting 16-bit PCM at 44.1 or
48 kHz. Select the configured speaker in the sender's audio output menu.
An iPhone played through a 48 kHz-only AB13X USB adapter in the keyed bench
test. The receiver handles Apple Lossless and L16 stereo at 44.1 kHz,
including conversion to 48 kHz for the USB output. AirPlay 2, video,
multi-room sync, microphones and USB hubs are outside this receiver's scope.

### Local tests

Run `sh tests/host/run.sh` on Linux with GCC/G++, Python 3, NumPy,
cryptography, ffmpeg, OpenSSL and mbedTLS development headers. CUPS
`ipptool` adds interoperability checks when installed. The tests use
loopback, generated documents and a temporary key pair. No board, printer
or Apple account is required.

The Linux connector tests simulate Bonjour discovery, audio selection and
repeat connections without loading a driver or changing any USB bindings.
The print tests inspect Epson output pixel by pixel, including the colored
test bands, and independently decode multi-page Brother HBP block streams
against the expected 604-byte rows. The audio tests compare samples from encrypted Apple Lossless
and L16 streams, exercise the 48 kHz converter and simulate packet loss,
reordering and a 350 ms delivery pause.
The physical bench tests used separate print and audio builds. The combined
profile builds on ESPHome 2026.3.2. The host tests exercise its services individually.

## Use it from Windows (usbip-win2)

**Easiest: standalone installer (no Python, PowerShell, or internet needed).**
Download [`AirUSB-Setup-x64.zip`](https://github.com/cxandy/airusb/releases/download/firmware-latest/AirUSB-Setup-x64.zip)
from the `firmware-latest` release, unzip it, and double-click `AirUSB-Setup.exe`. It bundles the signed
[usbip-win2](https://github.com/vadimgrn/usbip-win2) (BSD-2-Clause) driver
installer and the iPhone AirPrint bridge, asks for administrator permission once,
finds the AirUSB board on the LAN automatically, attaches the printer, makes the
connection persistent, and registers the AirPrint bridge to start at logon.
Pick **"一键安装（电脑 + iPhone）"** or **"仅电脑打印 / 扫描"** (the latter skips
printer sharing, the firewall rule and the bridge task) — no IP address or
command line required. The installer bundles usbip-win2 for both x64 and ARM64.
**"重新连接打印机"** re-runs discovery and attach; **"重新枚举 / 修复连接"**
additionally power-cycles the board's USB-A port and reboots it when the printer
is not enumerated. **"卸载 / 还原本机"** removes the bridge task, USB/IP attach
and persistent reconnect, firewall rule and `AirUSB` share again, while keeping
the installed printer drivers. Logs are written to
`%LOCALAPPDATA%\AirUSB\setup.log` and `bridge.log`; the GUI has an
"打开日志文件夹" button. (The exe is unsigned; Windows SmartScreen may ask you
to choose "More info → Run anyway" on the first run.)

**Network printing without borrowing the USB device.** While USB/IP attaches the
printer to the PC, the board's own iPhone AirPrint/RAW services are blocked —
the device cannot serve two hosts. **"网络打印：不占用 USB"** instead adds a
Standard TCP/IP queue (RAW 9100) pointing straight at the board: the PC prints
over the network, iPhone AirPrint keeps working, and jobs from both sides are
simply serialized by the printer itself. Use the USB/IP modes only when you
need PC scanning (a scan session borrows the device; "卸载 / 还原本机" returns
it). `--uninstall` also removes the network queue and its `AirUSB_Board` port.
The modes can be switched in either order: USB/IP mode always shares and
bridges the USB queue and unshares the network queue automatically, so both
queues can coexist on the PC. The Windows test page printed through this path
on the bench MFC-7420 while the board still served IPP on 631.

For scripted use, `AirUSB-Setup.exe --install` (add `--no-airprint` for PC-only,
`--server <ip>` for a specific board), `--attach`, `--net-print` (add
`--driver "Name"` to pick another installed driver) and `--uninstall` (add
`--remove-driver` to also uninstall usbip-win2) run the same steps from an
elevated prompt.

`tools/windows/` also contains the individual pieces for manual or ARM64 setups:

- `USBip-0.9.8.1-x64.exe` / `USBip-0.9.8.1-arm64.exe` (signed upstream installers)
- `LICENSE-usbip-win2.txt`, `SHA256SUMS.txt`
- `install-and-attach.ps1`, `discover-airusb.ps1`, `uninstall-airusb.ps1` (PowerShell setup, LAN discovery and restore)
- `start-airprint-bridge.ps1`, `airprint-bridge.py`, `requirements-airprint.txt` (AirPrint bridge)
- `airusb-setup.py`, `build-installer.ps1` (source and build script for the standalone installer)

**PowerShell one-click setup** (alternative to the standalone installer):
in an elevated PowerShell, run `.\tools\windows\install-and-attach.ps1`. It
scans the local network for a USB/IP server on port 3240 (optionally pass
`-Server <ip-or-hostname>`), installs usbip-win2 silently, attaches bus `1-1`,
and stashes port 1 so the printer reconnects automatically after a reboot.
To undo a manual install, run `.\tools\windows\uninstall-airusb.ps1` from an
elevated PowerShell (add `-RemoveDriver` to also uninstall usbip-win2).

**Manual steps** (also from an elevated terminal, since attaching installs a
kernel driver):

1. Run the matching installer in `tools/windows/` (or the signed installer from
   usbip-win2's Releases page). It installs the `usbip` CLI under
   `C:\Program Files\USBip\` and a GUI.
2. List the devices on the board:
   `usbip list -r airusb-XXXXXX.local` (or the board's IP address).
3. Attach the device (the bus ID is normally `1-1`):
   `usbip attach -r airusb-XXXXXX.local -b 1-1`
4. Windows detects the printer and installs its driver as if it were plugged in.
   Check with `usbip port` and `Get-Printer`. To reconnect automatically after a
   reboot, run `usbip port --stash 1`; detach with `usbip detach -p <port>`.

Only one PC can use the board at a time. If a job hangs, check `usbip port`,
detach and re-attach, or press the **USB-A Port Replug** / **Restart Device** buttons
on the board's web page (or hold the GPIO0 restart button for 3 seconds and release).

### Print from iPhone / iPad (AirPrint via the Windows PC)

The `airusb-airprint.yaml` and `airusb-apple.yaml` builds print directly from
iPhone and iPad for Epson ESC/P-R and Brother HBP printers (including the
MFC-7420), with no PC involved. For other USB printers, or while running the
standard `airusb.yaml` firmware without native AirPrint, a small AirPrint
bridge in [`tools/windows/`](tools/windows) lets the iPhone print through the
PC's installed printer driver:

```powershell
.\tools\windows\start-airprint-bridge.ps1
```

Run it as Administrator while the printer is attached via usbip-win2. It shares
the printer over SMB, opens TCP 631 on Private networks, installs its Python
dependencies (`PyMuPDF`, `Pillow`, `pywin32`, `zeroconf`), and starts
`airprint-bridge.py`: an IPP server that advertises `_ipp._tcp` over mDNS,
receives PDFs from iOS, renders them, and sends them to Windows GDI. The iPhone
then sees **`AirUSB Brother MFC-7420`** in the native print dialog like any
other AirPrint printer. Keep the PC and the iPhone on the same LAN, with the
AirUSB board attached.

## Use it from Linux

The [Linux connector](scripts/usbip-connect.sh) finds AirUSB boards via
Bonjour on the local network. It needs Python 3.9+, the Linux USB/IP tools
and `avahi-browse` from `avahi-utils` or `avahi-tools`. Run these commands
from the repository root. Listing devices works without admin access.

```sh
./scripts/usbip-connect.sh --list
sudo ./scripts/usbip-connect.sh --audio-only
```

On an AirPlay build, the second command hands the USB speaker to the PC.
Select the **USB audio** output in Linux sound settings. A DAC may appear
under its USB product name, such as **WJK USB Audio** for the tested AB13X.
To return it to AirPlay, find the speaker's port with `sudo usbip port`
and use `sudo usbip detach -p PORT` with that port number.

| Connector option | Devices to attach |
|---|---|
| No option | All available AirUSB devices, including speakers |
| `--audio-only` | Only USB audio devices |
| `--keep-airplay` | Skip audio devices, useful for print and scan workflows |
| `--host 192.0.2.10` | One board by IPv4 address, bypassing Bonjour. Replace the example address with your board's IP. |

The helper uses the stock USB/IP port 3240 and bus ID `1-1`. It skips devices
already attached to this PC. Use it on a trusted LAN. An active AirPlay
speaker advertises both `_usbip._tcp` and `_raop._tcp`. Listing that speaker
leaves playback running.

### Manual attachment

You can also use the stock client. Substitute the actual hostname of your board.

```sh
sudo modprobe vhci-hcd
usbip list -r airusb-XXXXXX.local
sudo usbip attach -r airusb-XXXXXX.local -b 1-1
sudo usbip port
```

The `usbip` tool is in `linux-tools` / `usbip` / `usbip-utils`, depending on
your distribution.

## USB audio (experimental)

USB DACs and USB headsets/speakers work too (isochronous transfers). Turn it on
in `airusb.yaml`:

```yaml
usbip:
  usb_audio: true
```

This gives the USB controller's periodic FIFO room for audio packets (up to
384 bytes, i.e. 48 kHz stereo 24-bit). It's off by default, so printers and
scanners keep the stock FIFO split.

- Linux PipeWire playback was tested with a USB DAC, including a 48 kHz
  stereo AB13X on a board running the AirPlay build. The firmware keeps
  about 40 ms of audio queued to ride out Wi-Fi hiccups.
- Not tested yet: microphones (audio in), Windows (usbip-win2).
- A Wi-Fi stall longer than about 40 ms can still cause a short dropout.
- Audio is sensitive to Wi-Fi quality: a good 2.4 GHz signal helps.

## Low-Speed HID host (experimental)

[`components/ls_usb_hid`](components/ls_usb_hid/README.md) is a bit-banged
Low-Speed USB host (GPIO19/20, no USB PHY) that can read HID devices such as
UPS units. A ready-to-build example is in
[`examples/esphome-hid-poll`](examples/esphome-hid-poll). It is not wired into
`airusb.yaml`, because it takes over the same pins as the USB/IP firmware and
disables interrupts during packets.

## Limitations

- **One device, one PC at a time.** There's a single USB port and no hub
  support. When a second PC tries to attach while the device is in use, it's
  refused. A new attach from the same PC, or after the old session has died,
  takes over the stale session.
- **No low-speed devices through USB/IP** (most mice, keyboards and UPSes). The
  USB/IP server handles full-speed devices only; printers, scanners and flash
  drives are full-speed. For Low-Speed HID devices see the experimental
  [`ls_usb_hid`](components/ls_usb_hid/README.md) component.
- **2.4 GHz Wi-Fi only** (an ESP32-S3 limitation). Expect up to about
  400 KB/s, depending on signal and congestion.
- **RAW 9100 is unidirectional and trusted-LAN only.** It forwards bytes
  verbatim to the printer without parsing jobs, authentication or encryption;
  driver status queries and PJL back-channel reads are not answered. Only one
  of USB/IP, AirPrint (IPP 631) and RAW 9100 can own the printer at a time.
- Use only on a trusted LAN. USB/IP and IPP have no authentication or
  encryption. The audio receiver has no pairing or sender access controls.

## How it works

See [HOW-IT-WORKS.md](HOW-IT-WORKS.md): the architecture, the speed work, and what it's built on.

## Don't want to build one?

AirUSB is also sold ready-made: a small case with phone-based Wi-Fi setup
(no reflashing to change networks), a one-click Windows app, Epson mobile
app support and more. See [airusb.app](https://airusb.app).

## License

GPL-3.0. See [LICENSE](LICENSE).

Based on [tiehfood/esphome-usbip-printer](https://github.com/tiehfood/esphome-usbip-printer) (GPL-3.0). Thanks to its author for the starting point.

The optional AirPlay receiver uses Apple's [ALAC decoder](components/usbip/ALAC-README.txt)
under [Apache 2.0](components/usbip/LICENSE-ALAC-Apache-2.0.txt). Its protocol
implementation draws on the MIT-licensed work of Philippe and James Laird
in squeezelite-esp32, libraop and HairTunes. See the
[RAOP notices](components/usbip/LICENSE-RAOP-MIT.txt).
