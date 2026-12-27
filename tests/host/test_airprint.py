"""Run IPP/CUPS against the firmware's loopback printer and check the raster streams."""
from http.client import HTTPConnection
from pathlib import Path
import re
import shutil
import socket
from struct import pack, unpack_from
import subprocess
import sys
import tempfile
import time


def attr(tag, name, value):
    name = name.encode("ascii")
    if isinstance(value, str):
        value = value.encode("ascii")
    if isinstance(value, int):
        value = pack(">I", value)
    return bytes([tag]) + pack(">H", len(name)) + name + pack(">H", len(value)) + value


def page(dpi=300, rgb=True):
    """White A4 with one band of solid colour, then a row of literal pixels."""
    width, height = (2480, 3508) if dpi == 300 else (2976, 4209)
    header = bytes([24 if rgb else 8, int(rgb), 1, 4]) + bytes(8)
    header += pack(">III", width, height, dpi) + bytes(8)
    pixel = bytes([13, 45, 210]) if rgb else bytes([91])
    # Skip 100 white lines, draw ten lines, and finish the band with literals.
    rows = bytearray([99, 128, 9, 127]) + pixel + bytes([128, 0, 129]) + pixel * 128 + bytes([128])
    left = height - 111
    while left:
        repeat = min(left, 256)
        rows += bytes([repeat - 1, 128])
        left -= repeat
    return header + rows


def hbp_page(content=True):
    """600 dpi grayscale A4. Content rows probe the brlaser HBP crop window."""
    width, height = 4960, 7016
    header = bytes([8, 0, 1, 4]) + bytes(8)
    header += pack(">III", width, height, 600) + bytes(8)

    def repeat(count, value):
        out = bytearray()
        while count:
            n = min(count, 128)
            out += bytes([n - 1, value])
            count -= n
        return out

    rows = bytearray([132, 128])  # 133 white lines above the printable window
    if content:
        # Black outside the left/right crop margins plus a black bar inside:
        # page pixels 80..880 map to HBP pixels 16..816.
        row = repeat(64, 0) + repeat(16, 255) + repeat(1, 0) + repeat(800, 0)
        row += repeat(4015, 255) + repeat(64, 0)
        rows += bytes([9]) + row  # ten identical content lines
        left = height - 133 - 10
    else:
        left = height - 133
    while left:
        repeat = min(left, 256)
        rows += bytes([repeat - 1, 128])
        left -= repeat
    return header + rows


def hbp_page_300():
    """300 dpi grayscale A4: checks nearest-neighbour mapping into HBP rows."""
    width, height, dpi = 2480, 3508, 300
    header = bytes([8, 0, 1, 4]) + bytes(8)
    header += pack(">III", width, height, dpi) + bytes(8)

    def pixels(count, value):
        out = bytearray()
        while count:
            n = min(count, 128)
            out += bytes([n - 1, value])
            count -= n
        return out

    rows = bytearray([66, 128])  # 67 white rows
    rows += bytes([0]) + pixels(width, 0)  # row 67: black
    rows += bytes([0, 128])  # row 68: white
    # row 69: x=100..199 black
    rows += bytes([0]) + pixels(100, 255) + pixels(100, 0) + bytes([128])
    left = height - 70
    while left:
        n = min(left, 256)
        rows += bytes([n - 1, 128])
        left -= n
    return header + rows


def hbp_page_srgb():
    """600 dpi sRGB A4: pure green probes luma conversion and dithering."""
    width, height, dpi = 4960, 7016, 600
    header = bytes([24, 1, 1, 4]) + bytes(8)
    header += pack(">III", width, height, dpi) + bytes(8)
    rows = bytearray([132, 128])  # 133 white rows
    # 64 white pixels, 64 pure-green pixels, then white to the right edge.
    rows += bytes([0, 63, 255, 255, 255, 63, 0, 255, 0, 128])
    left = height - 134
    while left:
        n = min(left, 256)
        rows += bytes([n - 1, 128])
        left -= n
    return header + rows


def document(*pages, count=None):
    if count is None:
        count = len(pages)
    return b"UNIRAST\0" + pack(">I", count) + b"".join(pages)


def params(port):
    url = f"ipp://127.0.0.1:{port}/ipp/print"
    address = ("127.0.0.1", port)

    def http(method="POST", body=None, chunked=False, path="/ipp/print", status=200):
        conn = HTTPConnection(*address, timeout=5)
        if chunked:
            body = [body[i:i+37] for i in range(0, len(body), 37)]
        conn.request(method, path, body, {"Content-Type": "application/ipp"}, encode_chunked=chunked)
        response = conn.getresponse()
        assert response.status == status, response.status
        content = response.read()
        if method == "POST" and status == 200:
            assert response.getheader("Content-Type") == "application/ipp"
        conn.close()
        return content

    def ipp(op, attrs=b"", doc=b"", status=0, chunked=False):
        body = pack(">HHIB", 0x0200, op, 17, 1)
        body += attr(0x47, "attributes-charset", "utf-8")
        body += attr(0x48, "attributes-natural-language", "en")
        body += attr(0x45, "printer-uri", url) + attrs + b"\x03" + doc
        r = http(body=body, chunked=chunked)
        assert unpack_from(">HHI", r) == (0x0200, status, 17), (op, r[:8])
        assert r[-1] == 3
        return r

    return url, address, http, ipp


def check_output(data, expected):
    assert data.startswith(b"\0\0\0\x1b\x01@EJL 1284.4\n") and b"ESCPR" in data
    assert data.count(b"sttp") == data.count(b"endp") == len(expected)
    assert data.count(b"endj") == 1
    pages = data.split(b"sttp")[1:]
    for i, (printed, (dpi, rgb)) in enumerate(zip(pages, expected)):
        payload, end = printed.split(b"endp", 1)
        assert end[0] == int(i + 1 < len(expected))
        rows = payload.split(b"dsnd")[1:]
        assert len(rows) == (13 if dpi == 300 else 11)
        for row_number, row in enumerate(rows):
            x, y, encoding, size = unpack_from(">HHBH", row)
            assert x == 0 and y == (78 if dpi == 300 else 58) + row_number
            assert encoding == 1
            # Independently unpack Epson RLE and check every scaled pixel.
            line = bytearray()
            pos = 7
            while pos < 7 + size:
                code = row[pos]
                pos += 1
                if code < 128:
                    length = (code + 1) * 3
                    line += row[pos:pos+length]
                    pos += length
                else:
                    line += row[pos:pos+3] * (257 - code)
                    pos += 3
            assert pos == 7 + size
            pixels = 112 if dpi == 300 else 86
            colour = bytes([13, 45, 210]) if rgb else bytes([91, 91, 91])
            assert line == colour * pixels + b"\xff\xff\xff" * (2892 - pixels)


def exercise(port, spool):
    url, address, http, ipp = params(port)

    # A client may leave speculative connections parked before sending a job.
    with socket.create_connection(address, timeout=5):
        def attributes(*names):
            return ipp(11, b"".join(attr(0x44, "" if i else "requested-attributes", name)
                                    for i, name in enumerate(names)))

        catalog = b"media-col-database"
        desc = b"printer-name"
        default = b"copies-default"
        for r in (attributes(), attributes("all")):
            assert catalog not in r and desc in r and default in r
        r = attributes("all", "media-col-database")
        assert b"EPSON L3210 Series" in r and b"media-col-database" in r and b"image/urf" in r
        assert b"RS300-360" in r and b"SRGB24" in r and b"ESCPR1" in r
        r = attributes("none")
        assert catalog not in r and desc not in r and default not in r
        r = attributes("media-col-database")
        assert catalog in r and b"iso_a4_210x297mm" in r and desc not in r and default not in r
        r = attributes("printer-description")
        assert catalog not in r and desc in r and default not in r
        r = attributes("job-template")
        assert catalog not in r and desc not in r and default in r
        r = ipp(11, attr(0x44, "requested-attributes", "printer-state"), chunked=True)
        assert attr(0x23, "printer-state", 3) in r and b"media-col" not in r
        assert b"Ready" in http("GET")
    http("GET", path="/missing", status=404)
    ipp(4, attr(0x49, "document-format", "application/pdf"), status=0x040a)
    ipp(4, attr(0x21, "copies", 2), status=0x040b)
    ipp(4, attr(0x44, "sides", "two-sided-long-edge"), status=0x040b)
    ipp(4, attr(0x49, "document-format", "image/urf"))
    ipp(2, doc=b"Not URF", status=0x0411)
    assert not spool.exists()

    def job(n):
        return attr(0x21, "job-id", n)

    def state(n):
        return attr(0x23, "job-state", n)

    assert state(3) in ipp(5)
    ipp(5, status=0x0507)
    assert job(1) in ipp(10)
    ipp(8, job(1))
    assert state(7) in ipp(9, job(1))
    assert job(1) not in ipp(10)
    assert job(1) in ipp(10, attr(0x44, "which-jobs", "completed"))
    assert job(2) in ipp(5)
    ipp(6, job(1), status=0x0406)
    ipp(6, job(2) + attr(0x22, "last-document", b"\x00"), status=0x040b)
    sample = document(page(), page(360, False))
    ipp(6, job(2) + attr(0x22, "last-document", b"\x01"), sample, chunked=True)
    assert state(9) in ipp(9, job(2))
    check_output(spool.read_bytes(), [(300, True), (360, False)])
    ipp(2, doc=document(page(360), count=0))
    assert state(9) in ipp(9, attr(0x45, "job-uri", url + "/3"))
    check_output(spool.read_bytes(), [(360, True)])
    # An incomplete second page must never print even the valid first page.
    ipp(2, doc=sample[:-1])
    assert state(8) in ipp(9, job(4)) and spool.read_bytes() == b""
    ipp(2, doc=document(page()[:4] + bytes(28) + page()[32:]))
    assert state(8) in ipp(9, job(5)) and spool.read_bytes() == b""
    print("PASS: IPP jobs, active and idle sockets, grayscale, RGB, A4 scaling and multi-page ESC/P-R")

    if shutil.which("ipptool"):
        fixture = spool.with_suffix(".urf")
        fixture.write_bytes(document(page()))
        for test in ("get-printer-attributes", "validate-job"):
            subprocess.run(["ipptool", "-T", "5", "-t", "-d", "filetype=image/urf",
                            url, test + ".test"], check=True, timeout=15)
        for mode, test in (("-C", "print-job"), ("-L", "print-job-and-wait"), ("-C", "create-job")):
            spool.unlink()
            subprocess.run(["ipptool", mode, "-T", "5", "-t", "-d", "filetype=image/urf",
                            "-f", str(fixture), url, test + ".test"], check=True, timeout=15)
            check_output(spool.read_bytes(), [(300, True)])
    else:
        print("SKIP: optional CUPS ipptool checks")


def ipp_attributes(response):
    """Parse flat IPP attributes, carrying repeated attribute names."""
    assert response[-1] == 3
    pos, name, attrs = 8, b"", []
    while pos < len(response) - 1:
        tag = response[pos]
        pos += 1
        if tag < 0x10:
            continue
        size = unpack_from(">H", response, pos)[0]
        pos += 2
        key = response[pos:pos+size]
        pos += size
        size = unpack_from(">H", response, pos)[0]
        pos += 2
        value = response[pos:pos+size]
        pos += size
        if key:
            name = key
        attrs.append((tag, name, value))
    assert pos == len(response) - 1
    return attrs


def decode_hbp_row(block, pos, ref):
    row = bytearray(ref)

    def overflow(p):
        value = 0
        while block[p] == 255:
            value += 255
            p += 1
        return value + block[p], p + 1

    edits = block[pos]
    pos += 1
    if edits == 0xFF:
        return bytes(604), pos, bytes(604)
    if edits == 0:
        return bytes(ref), pos, bytes(ref)
    assert edits <= 254
    # Offsets are relative to the cursor left by the previous edit.
    cursor, left = 0, edits
    while left:
        code = block[pos]
        pos += 1
        if code & 0x80:
            offset = (code >> 5) & 3
            count = code & 31
            if offset == 3:
                extra, pos = overflow(pos)
                offset += extra
            if count == 31:
                extra, pos = overflow(pos)
                count += extra
            count += 2
            cursor += offset
            value = block[pos]
            pos += 1
            for i in range(count):
                row[cursor + i] = value
            cursor += count
            left -= 1
        else:
            offset = code >> 3
            count = code & 7
            if offset == 15:
                extra, pos = overflow(pos)
                offset += extra
            if count == 7:
                extra, pos = overflow(pos)
                count += extra
            count += 1
            cursor += offset
            row[cursor:cursor + count] = block[pos:pos + count]
            pos += count
            cursor += count
            left -= 1
    return bytes(row), pos, bytes(row)


def decode_hbp(data):
    """Independently decode the brlaser-derived HBP job into 604-byte rows."""
    assert data[:128] == bytes(128)
    pos = 128
    head = b'\x1b%-12345X@PJL\n@PJL JOB NAME="IPP"\n'
    assert data[pos:pos + len(head)] == head
    pos += len(head)
    setup = (b"\x1b%-12345X@PJL\n"
             b"@PJL SET RAS1200MODE = FALSE\n"
             b"@PJL SET RESOLUTION = 600\n"
             b"@PJL SET ECONOMODE = OFF\n"
             b"@PJL SET SOURCETRAY = AUTO\n"
             b"@PJL SET MEDIATYPE = PLAIN\n"
             b"@PJL SET PAPER = A4\n"
             b"@PJL SET PAGEPROTECT = AUTO\n"
             b"@PJL SET ORIENTATION = PORTRAIT\n"
             b"@PJL ENTER LANGUAGE = PCL\n"
             b"\x1bE\x1b&l1X")
    assert data[pos:pos + len(setup)] == setup
    pos += len(setup)
    footer = b'\x1b%-12345X@PJL\n@PJL EOJ NAME="IPP"\n\x1b%-12345X\n'
    pages = []
    while True:
        if data[pos:pos + len(footer)] == footer:
            pos += len(footer)
            break
        assert data[pos:pos + 8] == b"\x1b*b1030m"
        pos += 8
        rows, ref = [], bytes(604)
        while True:
            if data[pos:pos + 6] == b"1030M\f":
                pos += 6
                break
            m = re.match(rb"(\d+)w", data[pos:pos + 8])
            assert m, data[pos:pos + 16]
            pos += m.end()
            length = int(m.group(1))
            assert data[pos] == 0 and 1 <= data[pos + 1] <= 64
            lines = data[pos + 1]
            pos += 2
            block = data[pos:pos + length - 2]
            assert len(block) == length - 2 and length - 2 < 16350
            pos += length - 2
            bp = 0
            for _ in range(lines):
                row, bp, ref = decode_hbp_row(block, bp, ref)
                rows.append(row)
            assert bp == len(block)
        pages.append(rows)
    assert pos == len(data)
    return pages


def exercise_hbp(port, spool):
    _, _, http, ipp = params(port)
    attrs = ipp_attributes(ipp(11))

    def values(name):
        return [(tag, value) for tag, key, value in attrs if key == name.encode()]

    assert values("printer-make-and-model") == [(0x41, b"Brother MFC-7420")]
    assert values("printer-device-id") == [(0x41, b"MFG:Brother;MDL:MFC-7420;CMD:PJL,HBP;")]
    assert values("color-supported") == [(0x22, b"\x00")]
    assert values("print-color-mode-supported") == [(0x44, b"auto"), (0x44, b"monochrome")]
    assert values("print-color-mode-default") == [(0x44, b"monochrome")]
    assert values("urf-supported") == [(0x44, b"W8"), (0x44, b"RS600")]
    assert values("printer-resolution-default") == [(0x32, pack(">IIB", 600, 600, 3))]
    assert values("printer-resolution-supported") == [(0x32, pack(">IIB", 600, 600, 3))]
    assert values("pwg-raster-document-type-supported") == [(0x44, b"sgray_8")]
    assert values("pwg-raster-document-resolution-supported") == [(0x32, pack(">IIB", 600, 600, 3))]
    assert b"Brother MFC-7420" in http("GET")

    ipp(2, doc=b"Not URF", status=0x0411)
    assert not spool.exists()
    sample = document(hbp_page(True), hbp_page(False), hbp_page_300(), hbp_page_srgb())
    ipp(2, attr(0x49, "document-format", "image/urf"), sample)
    assert attr(0x23, "job-state", 9) in ipp(9, attr(0x21, "job-id", 1))

    pages = decode_hbp(spool.read_bytes())
    assert len(pages) == 4 and all(len(p) == 6816 for p in pages)
    blank = bytes(604)
    expected = bytearray(604)
    for x in range(16, 817):
        expected[x >> 3] |= 0x80 >> (x & 7)
    assert pages[0] == [bytes(expected)] * 10 + [blank] * (6816 - 10)
    assert pages[1] == [blank] * 6816
    # 300 dpi rows 67, 68 and 69 appear at HBP rows 0..5 (twice each).
    full = bytes([255]) * 604
    bar = bytearray(604)
    for x in range(135, 335):
        bar[x >> 3] |= 0x80 >> (x & 7)
    assert pages[2] == [full, full, blank, blank, bytes(bar), bytes(bar)] + [blank] * (6816 - 6)
    # Pure green has luma 149, below the row's 200/232 thresholds but above 72/104.
    green = bytearray(604)
    green[:8] = bytes([0xAA]) * 8
    assert pages[3] == [bytes(green)] + [blank] * (6816 - 1)
    print("PASS: IPP capabilities and multi-page 600/300 dpi W8, sRGB24 URF to Brother HBP")


def launch(exe, spool, mode, check):
    args = [exe, str(spool)] + ([mode] if mode else [])
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, text=True)
    try:
        check(int(proc.stdout.readline()), spool)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def exercise_raw(port, proc, spool):
    def result_line():
        line = proc.stdout.readline()
        assert line, "RAW server exited"
        return line.split()

    def send(chunks, shutdown=True, pause=0.0):
        conn = socket.create_connection(("127.0.0.1", port), timeout=8)
        for chunk in chunks:
            conn.sendall(chunk)
            if pause:
                time.sleep(pause)
        if shutdown:
            conn.shutdown(socket.SHUT_WR)
        line = result_line()
        conn.close()
        return line

    # Client chunk boundaries must not leak into the printer stream.
    payload = bytes((i * 37 + 11) & 0xFF for i in range(10000))
    pieces = [payload[i:i + 113] for i in range(0, len(payload), 113)]
    assert send(pieces) == ["done", str(len(payload)), "0"]
    assert spool.read_bytes() == payload

    # Binary data with NUL/0xFF and a job ending in a write half-close.
    script = b"\x1b%-12345X@PJL\r\n\x00\xff\x10" * 10
    assert send([script[:7], script[7:]]) == ["done", str(len(script)), "0"]
    assert spool.read_bytes() == script

    # A pause shorter than the idle timeout stays in the same job.
    joined = b"A" * 2000 + b"B" * 3000
    assert send([joined[:2000], joined[2000:]], pause=0.4) == ["done", str(len(joined)), "0"]
    assert spool.read_bytes() == joined

    # Without a client close, the idle timeout still flushes and ends the job.
    tail = b"Z" * 17
    assert send([tail], shutdown=False) == ["done", str(len(tail)), "0"]
    assert spool.read_bytes() == tail
    print("PASS: RAW 9100 passthrough, chunk independence, idle flush and Port arbitration")


def launch_raw(exe):
    with tempfile.TemporaryDirectory() as directory:
        spool = Path(directory) / "raw.out"
        proc = subprocess.Popen([exe, str(spool), "raw"], stdout=subprocess.PIPE, text=True)
        try:
            port = int(proc.stdout.readline())
            exercise_raw(port, proc, spool)
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    launch_raw(sys.argv[1])
    for mode, check in ((None, exercise), ("hbp", exercise_hbp)):
        with tempfile.TemporaryDirectory() as directory:
            launch(sys.argv[1], Path(directory) / "printer.out", mode, check)
