#!/usr/bin/env python3
"""Minimal AirPrint (IPP over HTTP + mDNS) bridge for a Windows USB printer.

Lets an iPhone print through the Windows PC's print driver (e.g. a Brother
MFC-7420 attached over AirUSB / usbip-win2). iPhone sends a PDF via IPP; this
bridge renders each page with PyMuPDF and prints it through Windows GDI using
the installed printer driver (which handles the printer's proprietary language).

Usage:
    python airprint-bridge.py --printer "Brother MFC-7420" --port 631
"""

import argparse
import ctypes
import logging
import socket
import struct
import threading
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pymupdf
import win32con
import win32gui
import win32print
from PIL import Image
from zeroconf import DNSPointer, DNSOutgoing, ServiceInfo, Zeroconf

# Apple's AirPrint / CUPS subtypes must PTR to <instance>._ipp._tcp.local.
SUBTYPES = ("_universal._sub._ipp._tcp.local.", "_cups._sub._ipp._tcp.local.")

gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class DOCINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.INT),
        ("lpszDocName", wintypes.LPCWSTR),
        ("lpszOutput", wintypes.LPCWSTR),
        ("lpszDatatype", wintypes.LPCWSTR),
        ("fwType", wintypes.DWORD),
    ]

LOG = logging.getLogger("airprint-bridge")

# IPP tags
OP_ATTRS = 0x01
JOB_ATTRS = 0x02
END_ATTRS = 0x03
TAG_INT = 0x21
TAG_BOOL = 0x22
TAG_ENUM = 0x23
TAG_RESOLUTION = 0x32
TAG_RANGE = 0x33
TAG_TEXT = 0x41       # textWithoutLanguage
TAG_NAME = 0x42       # nameWithoutLanguage
TAG_KEYWORD = 0x44
TAG_URI = 0x45
TAG_CHARSET = 0x47
TAG_LANG = 0x48       # naturalLanguage
TAG_MIME = 0x49       # mimeMediaType

OP_PRINT_JOB = 0x0002
OP_VALIDATE_JOB = 0x0004
OP_CANCEL_JOB = 0x0008
OP_GET_JOBS = 0x000A
OP_GET_PRINTER_ATTRIBUTES = 0x000B
OP_CREATE_JOB = 0x0005
OP_SEND_DOCUMENT = 0x0006

STATUS_OK = 0x0000
STATUS_CLIENT_ERROR_BAD_REQUEST = 0x0400
STATUS_CLIENT_ERROR_NOT_SUPPORTED = 0x0405


def ipp_attr(tag, name, value):
    out = bytes([tag])
    nb = name.encode("utf-8")
    out += struct.pack("!H", len(nb)) + nb
    if tag in (TAG_INT, TAG_ENUM):
        items = value if isinstance(value, (list, tuple)) else [value]
        vals = b"".join(struct.pack("!I", int(v)) for v in items)
        out += struct.pack("!H", len(vals)) + vals
    elif tag == TAG_BOOL:
        out += struct.pack("!HB", 1, 1 if value else 0)
    elif tag == TAG_RANGE:
        out += struct.pack("!Hii", 8, value[0], value[1])
    elif tag == TAG_RESOLUTION:
        x, y, units = value
        out += struct.pack("!HiiB", 9, x, y, units)
    elif isinstance(value, (list, tuple)):
        for item in value:
            vb = item.encode("utf-8") if isinstance(item, str) else item
            out += struct.pack("!H", len(vb)) + vb
    else:
        vb = value.encode("utf-8") if isinstance(value, str) else value
        out += struct.pack("!H", len(vb)) + vb
    return out


def parse_ipp(data):
    if len(data) < 8:
        raise ValueError("short IPP header")
    version_major, version_minor, operation, req_id = struct.unpack("!BBHI", data[:8])
    version = (version_major, version_minor)
    pos = 8
    groups = []
    cur = None
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == END_ATTRS:
            break
        if tag in (OP_ATTRS, JOB_ATTRS):
            cur = []
            groups.append((tag, cur))
            continue
        if cur is None:
            raise ValueError("attribute before group tag")
        if pos + 2 > len(data):
            raise ValueError("truncated attribute name")
        nlen = struct.unpack("!H", data[pos:pos + 2])[0]
        pos += 2
        name = data[pos:pos + nlen].decode("utf-8", errors="replace")
        pos += nlen
        if pos + 2 > len(data):
            raise ValueError("truncated attribute value")
        vlen = struct.unpack("!H", data[pos:pos + 2])[0]
        pos += 2
        val = data[pos:pos + vlen]
        pos += vlen
        if tag in (TAG_INT, TAG_ENUM):
            val = struct.unpack("!I", val)[0] if vlen == 4 else val
        elif tag == TAG_BOOL:
            val = bool(val[0]) if vlen == 1 else val
        cur.append((tag, name, val))
    return version, operation, req_id, groups, data[pos:]


def attr_value(groups, name, default=None):
    for _, attrs in groups:
        for _, aname, aval in attrs:
            if aname == name:
                return aval
    return default


def printer_attributes(printer_name, uri):
    attrs = [
        (TAG_CHARSET, "attributes-charset", "utf-8"),
        (TAG_LANG, "attributes-natural-language", "en"),
        (TAG_URI, "printer-uri-supported", uri),
        (TAG_KEYWORD, "ipp-versions-supported", ["1.1", "2.0"]),
        (TAG_NAME, "printer-name", printer_name),
        (TAG_TEXT, "printer-info", f"{printer_name} (AirUSB)"),
        (TAG_TEXT, "printer-make-and-model", "Brother MFC-7420"),
        (TAG_ENUM, "printer-state", 3),  # idle
        (TAG_KEYWORD, "printer-state-reasons", "none"),
        (TAG_BOOL, "printer-is-accepting-jobs", True),
        (TAG_INT, "printer-up-time", 1),
        (TAG_KEYWORD, "media-default", "iso_a4_210x297mm"),
        (TAG_KEYWORD, "media-supported", ["iso_a4_210x297mm"]),
        (TAG_KEYWORD, "media-ready", ["iso_a4_210x297mm"]),
        (TAG_BOOL, "color-supported", False),
        (TAG_KEYWORD, "sides-supported", ["one-sided"]),
        (TAG_MIME, "document-format-default", "application/pdf"),
        (TAG_MIME, "document-format-supported", "application/pdf,image/urf"),
        (TAG_MIME, "pdl-supported", "application/pdf,image/urf"),
        (TAG_KEYWORD, "urf-supported", "V1.4,CP1,IS1-4-5-19,MT1-2-3-4-5-6,RS600,W8"),
        (TAG_CHARSET, "charset-supported", "utf-8"),
        (TAG_LANG, "natural-language-configured", "en"),
        (TAG_RANGE, "copies-supported", (1, 1)),
        (TAG_RANGE, "job-k-octets-supported", (0, 65536)),
        (TAG_RESOLUTION, "printer-resolution-supported", (600, 600, 3)),
        (TAG_ENUM, "print-quality-supported", [3, 4, 5]),
        (TAG_ENUM, "orientation-requested-supported", [3, 4]),
        (TAG_KEYWORD, "compression-supported", ["none"]),
        (TAG_INT, "job-id", 1),
    ]
    # 1setOf multi-value attributes (raw concatenated ints/strings)
    ops = b"".join(struct.pack("!I", op) for op in (
        OP_PRINT_JOB, OP_VALIDATE_JOB, OP_GET_PRINTER_ATTRIBUTES,
        OP_GET_JOBS, OP_CANCEL_JOB,
    ))
    attrs.append((0x23, "operations-supported", ("__RAW__", ops)))
    return attrs


def encode_attrs(attrs):
    """Encode attribute list, allowing raw pre-encoded values (for 1setOf)."""
    out = bytearray()
    for tag, name, value in attrs:
        if isinstance(value, tuple) and len(value) == 2 and value[0] == "__RAW__":
            nname = name.encode("utf-8")
            out += bytes([tag]) + struct.pack("!H", len(nname)) + nname
            out += struct.pack("!H", len(value[1])) + value[1]
        elif tag in (TAG_CHARSET, TAG_LANG, TAG_MIME) and name in (
            "document-format-supported", "pdl-supported", "charset-supported",
        ):
            # Charset/naturalLanguage/mimeMediaType tags use 1setOf without per-value length
            nname = name.encode("utf-8")
            vbytes = value.encode("utf-8") if isinstance(value, str) else value
            out += bytes([tag]) + struct.pack("!H", len(nname)) + nname
            out += struct.pack("!H", len(vbytes)) + vbytes
        else:
            out += ipp_attr(tag, name, value)
    return bytes(out)


def response_full(status, req_id, op_attrs=None, job_attrs=None, message="successful-ok"):
    body = bytearray(struct.pack("!BBHI", 1, 1, status, req_id))
    body.append(OP_ATTRS)
    body += encode_attrs([
        (TAG_CHARSET, "attributes-charset", "utf-8"),
        (TAG_LANG, "attributes-natural-language", "en"),
        (TAG_TEXT, "status-message", message),
    ] + (op_attrs or []))
    if job_attrs:
        body.append(JOB_ATTRS)
        body += encode_attrs(job_attrs)
    body.append(END_ATTRS)
    return bytes(body)


def render_pdf_to_images(pdf_bytes, dpi=300):
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    images = []
    for page in doc:
        pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
        img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        images.append(img)
    doc.close()
    return images


def decode_urf(data):
    """Decode Apple Raster (image/urf) into a list of PIL images (CUPS urftopdf format)."""
    if len(data) < 12 or data[:8] != b"UNIRAST\x00":
        raise ValueError("not an Apple Raster document")
    page_count = struct.unpack(">I", data[8:12])[0]
    pos = 12
    images = []
    page = 0
    while page < (page_count or 1) and pos + 32 <= len(data):
        bpp, colorspace, duplex, quality = data[pos:pos + 4]
        _, _, width, height, dpi, _, _ = struct.unpack(">7I", data[pos + 4:pos + 32])
        pos += 32
        pixel_size = bpp // 8
        if pixel_size not in (1, 3) or width <= 0 or height <= 0 or width > 20000 or height > 20000:
            raise ValueError(f"unsupported URF page: {bpp} bpp, {width}x{height}")
        row_len = width * pixel_size
        rows = []
        cur_line = 0
        while cur_line < height and pos < len(data):
            line_repeat = data[pos] + 1
            pos += 1
            row = bytearray(row_len)
            fill = 0xFF
            out = 0
            while out < row_len and pos < len(data):
                code = data[pos]
                pos += 1
                if code == 0x80:  # -128: blank rest of line
                    row[out:] = b"\xff" * (row_len - out)
                    out = row_len
                elif code <= 127:  # 0..127: repeat next pixel (code + 1) times
                    n = code + 1
                    px = data[pos:pos + pixel_size]
                    if len(px) < pixel_size:
                        raise ValueError("truncated URF repeat")
                    pos += pixel_size
                    n = min(n, width - out // pixel_size)
                    row[out:out + n * pixel_size] = px * n
                    out += n * pixel_size
                else:  # -127..-1: copy (code - 256) literal pixels
                    n = 256 - code
                    count = min(n * pixel_size, row_len - out)
                    row[out:out + count] = data[pos:pos + count]
                    pos += count
                    out += count
            for _ in range(min(line_repeat, height - cur_line)):
                rows.append(bytes(row))
            cur_line += line_repeat
        mode = "L" if pixel_size == 1 else "RGB"
        images.append(Image.frombytes(mode, (width, height), b"".join(rows)))
        page += 1
        # page_count == 0 means read pages until EOF
        if page_count == 0 and pos + 32 > len(data):
            break
    if not images:
        raise ValueError("no URF pages decoded")
    return images


def print_images(printer_name, images, job_title="AirPrint"):
    """Print PIL images through the installed Windows printer driver via GDI."""
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(BITMAPINFO),
                                       wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                       wintypes.HANDLE, wintypes.DWORD]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.StartDocW.argtypes = [wintypes.HDC, ctypes.POINTER(DOCINFOW)]
    gdi32.StartDocW.restype = wintypes.INT
    gdi32.StartPage.argtypes = [wintypes.HDC]
    gdi32.EndPage.argtypes = [wintypes.HDC]
    gdi32.EndDoc.argtypes = [wintypes.HDC]
    gdi32.StretchBlt.argtypes = [wintypes.HDC, wintypes.INT, wintypes.INT, wintypes.INT,
                                 wintypes.INT, wintypes.HDC, wintypes.INT, wintypes.INT,
                                 wintypes.INT, wintypes.INT, wintypes.DWORD]
    gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, wintypes.INT]

    hdc = win32gui.CreateDC("WINSPOOL", printer_name, None)
    if not hdc:
        raise OSError(f"cannot open printer DC for {printer_name}")
    try:
        print_width = win32print.GetDeviceCaps(hdc, win32con.HORZRES)
        print_height = win32print.GetDeviceCaps(hdc, win32con.VERTRES)
        margin_x = int(print_width * 0.03)
        margin_y = int(print_height * 0.03)
        avail_w = max(1, print_width - 2 * margin_x)
        avail_h = max(1, print_height - 2 * margin_y)

        docinfo = DOCINFOW()
        docinfo.cbSize = ctypes.sizeof(DOCINFOW)
        docinfo.lpszDocName = job_title
        if gdi32.StartDocW(hdc, ctypes.byref(docinfo)) <= 0:
            raise OSError("StartDoc failed")
        gdi32.SetStretchBltMode(hdc, 4)  # HALFTONE
        for img in images:
            scale = min(avail_w / img.width, avail_h / img.height)
            w = max(1, int(img.width * scale))
            h = max(1, int(img.height * scale))
            x = margin_x + (avail_w - w) // 2
            y = margin_y + (avail_h - h) // 2

            rgb = img.convert("RGB")
            r, g, b = rgb.split()
            raw = Image.merge("RGB", (b, g, r)).tobytes()  # BGR byte order for DIB
            row_bytes = ((w * 3 + 3) // 4) * 4
            bits = bytearray(row_bytes * h)
            for row in range(h):
                bits[row * row_bytes:row * row_bytes + w * 3] = raw[row * w * 3:(row + 1) * w * 3]

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # top-down
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 24
            bmi.bmiHeader.biCompression = 0  # BI_RGB
            bmi.bmiHeader.biSizeImage = len(bits)

            ptr = ctypes.c_void_p()
            hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(ptr), None, 0)
            if not hbmp:
                raise OSError("CreateDIBSection failed")
            ctypes.memmove(ptr, bytes(bits), len(bits))

            memdc = gdi32.CreateCompatibleDC(hdc)
            old = gdi32.SelectObject(memdc, hbmp)
            gdi32.StartPage(hdc)
            gdi32.StretchBlt(hdc, x, y, w, h, memdc, 0, 0, w, h, 0x00CC0020)  # SRCCOPY
            gdi32.EndPage(hdc)
            gdi32.SelectObject(memdc, old)
            gdi32.DeleteDC(memdc)
            gdi32.DeleteObject(hbmp)
        gdi32.EndDoc(hdc)
    finally:
        gdi32.DeleteDC(hdc)


def make_handler(printer_name, host_ip, port, job_counter):
    base_uri = f"http://{host_ip}:{port}/printers/airusb"

    class IPPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            LOG.info("%s - %s", self.address_string(), fmt % args)

        def send_ipp(self, payload):
            self.send_response(200)
            self.send_header("Content-Type", "application/ipp")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path.startswith("/printers/airusb"):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"OK")
            else:
                self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length)
            try:
                version, op, req_id, groups, document = parse_ipp(data)
            except Exception as exc:
                LOG.warning("Malformed IPP request: %s", exc)
                self.send_ipp(response_full(STATUS_CLIENT_ERROR_BAD_REQUEST, 1, message="bad-request"))
                return

            LOG.info("IPP op=0x%04X id=%d doc_bytes=%d", op, req_id, len(document))
            job_attrs = [
                (TAG_INT, "job-id", 1),
                (TAG_ENUM, "job-state", 3),
                (TAG_KEYWORD, "job-state-reasons", "none"),
            ]

            if op == OP_GET_PRINTER_ATTRIBUTES:
                self.send_ipp(response_full(STATUS_OK, req_id,
                                            printer_attributes(printer_name, base_uri)))
                return
            if op in (OP_VALIDATE_JOB, OP_GET_JOBS, OP_CANCEL_JOB):
                self.send_ipp(response_full(STATUS_OK, req_id, job_attrs=job_attrs))
                return
            if op == OP_CREATE_JOB:
                self.send_ipp(response_full(STATUS_OK, req_id, job_attrs=[
                    (TAG_INT, "job-id", 1),
                    (TAG_ENUM, "job-state", 4),  # pending
                    (TAG_KEYWORD, "job-state-reasons", "none"),
                ]))
                return
            if op in (OP_PRINT_JOB, OP_SEND_DOCUMENT):
                if not document:
                    self.send_ipp(response_full(STATUS_CLIENT_ERROR_BAD_REQUEST, req_id,
                                                job_attrs=job_attrs, message="empty-document"))
                    return
                try:
                    fmt = attr_value(groups, "document-format", "")
                    if document[:8] == b"UNIRAST\x00" or fmt == "image/urf":
                        images = decode_urf(document)
                    elif document[:4] == b"%PDF" or fmt == "application/pdf":
                        images = render_pdf_to_images(document)
                    else:
                        raise ValueError("unsupported document format (expected PDF or image/urf)")
                    title = str(attr_value(groups, "job-name", "AirPrint"))
                    print_images(printer_name, images, title)
                    LOG.info("Printed %d page(s) to %s", len(images), printer_name)
                    self.send_ipp(response_full(STATUS_OK, req_id, job_attrs=job_attrs))
                except Exception as exc:
                    LOG.exception("Print failed: %s", exc)
                    self.send_ipp(response_full(STATUS_CLIENT_ERROR_NOT_SUPPORTED, req_id,
                                                job_attrs=job_attrs, message=str(exc)[:120]))
                return
            self.send_ipp(response_full(STATUS_CLIENT_ERROR_NOT_SUPPORTED, req_id,
                                        message="unsupported-operation"))

    return IPPHandler


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        s.close()


def main():
    parser = argparse.ArgumentParser(description="AirPrint bridge for a Windows printer")
    parser.add_argument("--printer", default="Brother MFC-7420")
    parser.add_argument("--port", type=int, default=631)
    parser.add_argument("--name", default="AirUSB Brother MFC-7420")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ip = local_ip()
    hostname = socket.gethostname()

    server = ThreadingHTTPServer(("0.0.0.0", args.port),
                                 make_handler(args.printer, ip, args.port, [0]))
    props = {
        "txtvers": "1",
        "qtotal": "1",
        "rp": "printers/airusb",
        "ty": args.printer,
        "product": f"({args.printer})",
        "pdl": "application/pdf,image/urf",
        "urf-supported": "V1.4,CP1,IS1-4-5-19,MT1-2-3-4-5-6,RS600,W8",
        "Color": "F",
        "Duplex": "F",
        "Copies": "F",
        "PaperMax": "legal-A4",
        "kind": "document",
        "printer-state": "3",
        "printer-type": "0x0004",
        "usb_MFG": "Brother",
        "usb_MDL": "MFC-7420",
        "priority": "50",
        "adminurl": f"http://{ip}:{args.port}/",
        "note": "AirUSB",
    }
    instance = f"{args.name}._ipp._tcp.local."
    info = ServiceInfo(
        "_ipp._tcp.local.",
        instance,
        addresses=[socket.inet_aton(ip)],
        port=args.port,
        properties=props,
        server=f"{hostname}.local.",
    )
    zc = Zeroconf()
    zc.register_service(info)

    def broadcast_subtypes():
        first = True
        while True:
            out = DNSOutgoing(flags=0x8400)
            for subtype in SUBTYPES:
                out.add_answer_at_time(DNSPointer(subtype, 12, 1, 4500, instance), 0)
            try:
                zc.send(out)
            except Exception as exc:
                LOG.debug("subtype announcement failed: %s", exc)
            # Announce a few times quickly on startup for iOS discovery, then periodically.
            threading.Event().wait(0.3 if first else 10)
            first = False

    threading.Thread(target=broadcast_subtypes, daemon=True).start()

    LOG.info("AirPrint bridge for '%s' on http://%s:%d (mDNS: %s)", args.printer, ip, args.port, args.name)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        zc.unregister_service(info)
        zc.close()
        server.server_close()


if __name__ == "__main__":
    main()
