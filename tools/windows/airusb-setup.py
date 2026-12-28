#!/usr/bin/env python3
"""AirUSB all-in-one Windows installer.

Self-contained PyInstaller build: bundles the signed usbip-win2 installer and
the AirPrint bridge, so a customer only needs to double-click one exe.

Modes:
    (no args)      GUI installer (elevates itself via UAC if needed)
    --install      silent install (must already be elevated)
    --attach       re-discover board and re-attach printer
    --net-print    add a network printer queue (RAW 9100); no USB/IP, iPhone unaffected
    --uninstall    remove scheduled task, USB/IP attach, firewall rule and share
    --bridge       run the bundled AirPrint IPP/mDNS bridge (used by scheduled task)
"""

import ctypes
import hashlib
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

LOG_DIR = Path(os.environ.get("LOCALAPPDATA", ".")) / "AirUSB"
LOG_FILE = LOG_DIR / "setup.log"
BRIDGE_LOG_FILE = LOG_DIR / "bridge.log"
TASK_NAME = "AirUSB AirPrint Bridge"
FIREWALL_RULE = "AirUSB AirPrint (IPP 631)"
SHARE_NAME = "AirUSB"
NET_PORT_NAME = "AirUSB_Board"
USBIP = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "USBip" / "usbip.exe"
USBIP_UNINSTALL = USBIP.parent / "unins000.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PS_UTF8 = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "


def base_dir():
    return Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).parent


def log_setup():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("airusb-setup")


LOG = log_setup()


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate():
    exe = sys.executable
    args = " ".join(f'"{a}"' for a in sys.argv[1:])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args or None, None, 1)
    if rc <= 32:
        LOG.warning("elevation cancelled or failed (ShellExecuteW=%s)", rc)


WORK_LOCK_NAME = "Local\\AirUSB-Setup-Work"


def acquire_work_lock():
    """Cross-process lock so two installer windows/flows never fight over USB/IP.

    Returns an opaque handle on success or None when another AirUSB installer
    task is already running in this user session.
    """
    if os.name != "nt":
        return 0
    try:
        k32 = ctypes.windll.kernel32
        create = k32.CreateMutexW
        create.restype = ctypes.c_void_p
        create.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.SetLastError(0)
        handle = create(None, False, WORK_LOCK_NAME)
        if not handle:
            return 0
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        LOG.warning("cannot create work lock; continuing without it", exc_info=True)
        return 0


def release_work_lock(handle):
    if handle:
        try:
            k32 = ctypes.windll.kernel32
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(handle)
        except Exception:
            pass


def attach_parent_console():
    """Let the windowed exe print CLI results to the calling terminal, if any."""
    if sys.stdout is not None or os.name != "nt":
        return
    try:
        if ctypes.windll.kernel32.AttachConsole(-1):
            sys.stdout = open("CONOUT$", "w", errors="replace")
            sys.stderr = open("CONOUT$", "w", errors="replace")
    except Exception:
        pass


def report_cli(text, title="AirUSB"):
    """Show a CLI result to the console or, when none exists, a message box."""
    LOG.info("%s", text)
    if sys.stdout is not None:
        try:
            print(text, flush=True)
            return
        except Exception:
            pass
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, str(text), title, 0x40)  # MB_ICONINFORMATION
        except Exception:
            pass


def run(cmd, check=False, timeout=20):
    """Run a command with a hard timeout; never raises TimeoutExpired."""
    LOG.info("run: %s", cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
    try:
        r = subprocess.run(
            cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        LOG.warning("timeout after %ss: %s", timeout, cmd)
        r = subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s")
    except OSError as exc:
        LOG.warning("cannot start %s: %s", cmd, exc)
        r = subprocess.CompletedProcess(cmd, 127, "", str(exc))
    if check and r.returncode != 0:
        raise RuntimeError(f"command failed ({r.returncode}): {r.stderr or r.stdout}")
    return r


def run_tree(cmd, timeout=120):
    """Run a process and kill its whole tree on timeout. Returns (code, output)."""
    LOG.info("run(timeout=%ss): %s", timeout, " ".join(map(str, cmd)))
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
        )
    except OSError as exc:
        return 127, str(exc)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, ((out or "") + (err or "")).strip()
    except subprocess.TimeoutExpired:
        LOG.warning("timeout after %ss, killing process tree %s", timeout, proc.pid)
        run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=8)
        try:
            proc.communicate(timeout=3)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        return 124, f"timeout after {timeout}s"


def ps_quote(text):
    return "'" + str(text).replace("'", "''") + "'"


def verify_bundled(name):
    """Verify a bundled file against SHA256SUMS.txt when present."""
    sums_file = base_dir() / "SHA256SUMS.txt"
    if not sums_file.exists():
        return
    expected = None
    for line in sums_file.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lower() == name.lower():
            expected = parts[0].lower()
            break
    if not expected:
        LOG.warning("no checksum entry for %s", name)
        return
    actual = hashlib.sha256((base_dir() / name).read_bytes()).hexdigest()
    if actual.lower() != expected:
        raise RuntimeError(f"{name} 校验失败（文件可能损坏），请重新下载安装包")
    LOG.info("checksum OK: %s", name)


def board_http(ip, path="", method="GET", timeout=3):
    """Call the ESPHome web API on the board, bypassing any Windows proxy."""
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://{ip}/{path}", data=b"" if method == "POST" else None,
                                 method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception:
        return None, ""


def board_info(ip):
    """Return (alive, rssi_dbm_or_None) from the board's status page and sensor."""
    code, _ = board_http(ip, "", "GET", 3)
    if code != 200:
        return False, None
    code, body = board_http(ip, "sensor/Wi-Fi%20Signal", "GET", 3)
    rssi = None
    if code == 200:
        try:
            rssi = json.loads(body).get("value")
        except Exception:
            pass
    return True, rssi


def board_switch(ip, name, action):
    """Toggle an ESPHome switch by display name (legacy firmware compatibility)."""
    from urllib.parse import quote
    code, _ = board_http(ip, f"switch/{quote(name)}/{action}", "POST", 4)
    LOG.info("board switch %s %s -> HTTP %s", name, action, code)
    return code == 200


def board_button(ip, name):
    """Press a one-shot ESPHome button; returns HTTP status (None if connection dropped)."""
    from urllib.parse import quote
    code, _ = board_http(ip, f"button/{quote(name)}/press", "POST", 4)
    LOG.info("board button %s -> HTTP %s", name, code)
    return code


def local_subnet_hosts():
    """Return (local_ip, candidate_hosts) for the default-route IPv4 subnet.

    Uses the real prefix length, capped at /24 (254 hosts) so discovery stays
    fast and safely below the Windows select() descriptor limit.
    """
    r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
             "$i=(Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric | Select-Object -First 1).InterfaceIndex; "
             "(Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $i -ErrorAction SilentlyContinue | "
             "Where-Object {$_.IPAddress -notlike '169.254.*'} | Select-Object -First 1) | "
             "ForEach-Object { \"$($_.IPAddress)/$($_.PrefixLength)\" }"], timeout=12)
    text = r.stdout.strip()
    if not text:
        raise RuntimeError("无法获取本机局域网 IP（Wi-Fi 是否已连接？）")
    first = text.splitlines()[0].strip()
    if "/" not in first:
        first = f"{first}/24"
    try:
        iface = ipaddress.ip_interface(first)
    except ValueError as exc:
        raise RuntimeError(f"无法解析本机网络地址：{first!r}") from exc
    net = iface.network
    if net.num_addresses > 256:
        net = ipaddress.ip_network(f"{iface.ip}/24", strict=False)
    local_ip = str(iface.ip)
    hosts = [str(h) for h in net.hosts() if str(h) != local_ip]
    return local_ip, hosts


def discover_boards(wait=1.5):
    """Find AirUSB boards by probing TCP 3240 on the local subnet."""
    _, hosts = local_subnet_hosts()
    socks = []
    for ip in hosts:
        s = socket.socket()
        s.setblocking(False)
        try:
            s.connect_ex((ip, 3240))
            socks.append((ip, s))
        except OSError:
            s.close()
    import select
    end_at = time.time() + wait
    open_ips = []
    while socks and time.time() < end_at:
        _, writable, _ = select.select([], [s for _, s in socks], [], 0.2)
        ready = {id(s) for s in writable}
        remaining = []
        for ip, s in socks:
            if id(s) in ready:
                try:
                    if s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                        open_ips.append(ip)
                except OSError:
                    pass
                s.close()
            else:
                remaining.append((ip, s))
        socks = remaining
    for _, s in socks:
        s.close()
    return sorted(open_ips)


def install_usbip_win2(say=LOG.info):
    if USBIP.exists():
        LOG.info("usbip-win2 already installed at %s", USBIP)
        return
    arch = os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64").upper()
    name = "USBip-0.9.8.1-arm64.exe" if arch == "ARM64" else "USBip-0.9.8.1-x64.exe"
    src = base_dir() / name
    if not src.exists():
        raise RuntimeError(f"安装包缺少 {name}，请重新下载完整的 AirUSB-Setup-x64.zip")
    verify_bundled(name)
    say("→ 正在安装 usbip-win2 驱动（最多等待 120 秒）...")
    code, out = run_tree([str(src), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"], timeout=120)
    if code == 124:
        raise RuntimeError("usbip-win2 驱动安装超时（120 秒），已结束安装进程。请重启电脑后重试")
    if code != 0:
        raise RuntimeError(f"usbip-win2 安装失败（退出码 {code}）：{out[-300:]}")
    for _ in range(10):
        if USBIP.exists():
            break
        time.sleep(1)
    if not USBIP.exists():
        raise RuntimeError("usbip-win2 安装完成但未找到 usbip.exe，请重启电脑后重试")
    LOG.info("usbip-win2 installed")


def remove_firewall_rule():
    run(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FIREWALL_RULE}"], timeout=10)


def configure_network_and_firewall():
    run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
         "$p=Get-NetConnectionProfile | Where-Object {$_.IPv4Connectivity -ne 'NoTraffic'} | Select-Object -First 1; "
         "if($p -and $p.NetworkCategory -eq 'Public'){Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private}"],
        timeout=15)
    show = run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE}"], timeout=10)
    if show.returncode != 0:
        run(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}", "dir=in",
             "action=allow", "protocol=TCP", "localport=631", "profile=private"], timeout=10)
    LOG.info("Network profile and firewall configured")


def usbip_list(server, timeout=8):
    try:
        r = run([str(USBIP), "list", "-r", server], timeout=timeout)
        return r.returncode == 0, r.stdout
    except Exception:
        return False, ""


def kill_orphan_usbip(say=LOG.info):
    """Remove stale usbip.exe daemon processes holding the libusbK driver lock."""
    r = run(["taskkill", "/F", "/T", "/IM", "usbip.exe"], timeout=10)
    text = (r.stdout + r.stderr).strip().replace("\r\n", " ")
    if text:
        say("→ 清理残留 usbip 进程：" + text[:160])


def power_cycle_usb(server, say=LOG.info):
    """Replug USB-A: one button press on the board (off->2s->on), legacy switch fallback."""
    if board_button(server, "USB-A Port Replug") == 200:
        say("→ 已触发「USB-A Port Replug」按钮（板子内部断电重插）")
        time.sleep(6)
        return
    say("→ 旧版固件：通过 USB-A Port Power 开关断电重插 ...")
    board_switch(server, "USB-A Port Power", "turn_off")
    time.sleep(2)
    board_switch(server, "USB-A Port Power", "turn_on")
    time.sleep(5)


def wait_board_online(server, timeout=30, say=LOG.info):
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive, rssi = board_info(server)
        if alive:
            return True, rssi
        time.sleep(2)
    return False, None


def restart_board(server, say=LOG.info):
    """Reboot via ESPHome's Restart Device button (or legacy switch); always wait for recovery."""
    code = board_button(server, "Restart Device")
    if code == 404:
        board_switch(server, "Restart Device", "turn_on")
    say("→ 已触发重启按钮，等待板子重新上线 ...")
    time.sleep(4)
    alive, rssi = wait_board_online(server, timeout=30, say=say)
    say("→ 板子已重新上线" if alive else "→ 等待板子上线超时")
    return alive


def wait_for_export(server, bus_id="1-1", tries=5, delay=2):
    """Wait until the board exports the USB device (only call when board is online)."""
    for _ in range(tries):
        ok, out = usbip_list(server)
        if ok and bus_id in out:
            return True, out
        time.sleep(delay)
    return False, ""


def clean_pc_session(say=LOG.info):
    """Clean stale PC-side sessions BEFORE touching the board."""
    say("① 清理本机残留 USB/IP 会话 ...")
    if USBIP.exists():
        # Only detach ports that are actually attached. `usbip detach -p 1` on
        # an empty host can wait on the driver for seconds, which made cleanup
        # look like a hang when nothing was attached.
        for port in usbip_imported_ports():
            run([str(USBIP), "detach", "-p", str(port)], timeout=6)
    kill_orphan_usbip(say)


def reenumerate_usb(server, say=LOG.info):
    """Escalate: USB-A power cycle -> board reboot, waiting for board online between steps."""
    power_cycle_usb(server, say)
    ok, _ = wait_for_export(server, tries=4, delay=1.5)
    if ok:
        return True
    say("→ 断电重插后仍未枚举，改为重启板子 ...")
    if restart_board(server, say):
        return wait_for_export(server, tries=5, delay=2)[0]
    return False


def try_attach(server, bus_id="1-1", say=LOG.info, timeout=30):
    """Run usbip attach with a short timeout; always kill its process tree on timeout."""
    try:
        proc = subprocess.Popen(
            [str(USBIP), "attach", "-r", server, "-b", bus_id, "--once"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW,
        )
    except OSError as exc:
        say(f"无法运行 usbip attach：{exc}")
        return False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        msg = (stdout + stderr).decode("utf-8", errors="replace").strip()
        say(msg or "attach 结束")
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        say(f"attach 超时（{timeout} 秒），结束进程树 ...")
        run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=8)
        try:
            proc.communicate(timeout=3)
        except Exception:
            pass
        return False


def attach_board(server=None, bus_id="1-1", status=None):
    def say(msg):
        LOG.info(msg)
        if status:
            status(msg)

    if not USBIP.exists():
        raise RuntimeError("usbip-win2 未安装")
    if not server:
        boards = discover_boards()
        if len(boards) == 1:
            server = boards[0]
        elif len(boards) > 1:
            raise RuntimeError(f"发现多台 AirUSB：{', '.join(boards)}，请用 --server 指定")
        else:
            raise RuntimeError("局域网内未发现 AirUSB 板子，请确认板子已连上同一 Wi-Fi")

    # 1. PC side first: a stale daemon locks the driver and blocks attach before TCP connect
    clean_pc_session(say)

    # 2. Board online + Wi-Fi signal
    alive, rssi = board_info(server)
    say(f"② 板子 {server}：{'在线' if alive else 'Web 页面无响应'}"
        + (f"，Wi-Fi {rssi} dBm" if rssi is not None else ""))
    if not alive:
        boards = discover_boards()
        if len(boards) == 1:
            server = boards[0]
            alive, rssi = board_info(server)
            say(f"② 重新发现板子 {server}：{'在线' if alive else '无响应'}")
        elif len(boards) > 1:
            raise RuntimeError(f"原地址无响应，发现多台 AirUSB：{', '.join(boards)}，请用 --server 指定")
        if not alive:
            raise RuntimeError("板子 Web 页面无响应，请检查 Wi-Fi 或在路由器里查看其 IP")
    if rssi is not None and rssi < -65:
        say(f"⚠ Wi-Fi 信号较弱（{rssi} dBm），建议将板子靠近路由器")

    # 3. USB device enumerated / exported (retry briefly before power-cycling)
    ok, out = False, ""
    for attempt in range(3):
        ok, out = usbip_list(server)
        if ok and bus_id in out:
            break
        if attempt < 2:
            time.sleep(1.5)
    if ok and bus_id in out:
        dev = next((l.strip() for l in out.splitlines() if bus_id in l), bus_id)
        say(f"③ 打印机已枚举：{dev}")
    else:
        say("③ 板子尚未枚举出 USB 打印机，开始恢复 ...")
        if not reenumerate_usb(server, say):
            raise RuntimeError("板子仍无法枚举 USB 打印机：请检查 USB-A 接线与 5V 供电，"
                               f"或打开 http://{server}/ 查看状态")
        say("③ 恢复成功，打印机现已导出")

    # 4. Attach (one recovery retry: clean PC + re-enumerate board)
    if not try_attach(server, bus_id, say):
        say("④ 首次连接失败，清理会话并重新枚举后重试 ...")
        clean_pc_session(say)
        if not reenumerate_usb(server, say):
            raise RuntimeError(f"重新枚举后仍未导出打印机，请查看板子状态页 http://{server}/")
        if not try_attach(server, bus_id, say):
            raise RuntimeError("连接打印机失败：请查看 "
                               f"http://{server}/ 与 {LOG_FILE}；"
                               "如果这里反复超时，请重启电脑后重新运行安装器")

    ports = usbip_imported_ports()
    if ports:
        run([str(USBIP), "port", "--stash", *[str(p) for p in ports]], timeout=10)
        say("⑤ 已保存持久化重连")
    return server


def register_airprint_task(printer):
    exe = sys.executable
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Scheduled task requires the packaged exe")
    tr = f'"{exe}" --bridge --printer "{printer}" --name "AirUSB {printer}" --port 631'
    # Stop a bridge instance left over from a previous install first: the
    # printer name may have changed (network queue vs USB queue), and the old
    # process would otherwise keep holding TCP 631 with stale arguments.
    run(["schtasks", "/End", "/TN", TASK_NAME], timeout=10)
    r = run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr,
             "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"], timeout=15)
    if r.returncode != 0:
        raise RuntimeError(f"创建 AirPrint 桥接计划任务失败：{(r.stderr or r.stdout).strip()}")
    # A bridge must run for days: clear schtasks' default 72 h execution limit
    # (it silently kills the AirPrint bridge after 3 days without a logon) and
    # keep it running on battery power for laptops.
    run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
         f"$t=Get-ScheduledTask -TaskName {ps_quote(TASK_NAME)} -ErrorAction SilentlyContinue; "
         "if($t){$t.Settings.ExecutionTimeLimit='PT0S'; "
         "$t.Settings.AllowStartIfOnBatteries=$true; "
         "$t.Settings.DisallowStartIfOnBatteries=$false; "
         "$t.Settings.StopIfGoingOnBatteries=$false; $t | Set-ScheduledTask}"], timeout=20)
    run(["schtasks", "/Run", "/TN", TASK_NAME], timeout=15)
    deadline = time.time() + 8
    while time.time() < deadline:
        time.sleep(1)
        check = run(["powershell", "-NoProfile", "-Command",
                     "(Get-NetTCPConnection -LocalPort 631 -State Listen -ErrorAction SilentlyContinue | Measure-Object).Count"],
                    timeout=10)
        if check.stdout.strip() not in ("", "0"):
            LOG.info("AirPrint bridge task registered and listening on TCP 631")
            return True
        # The task may still be starting; keep waiting a little.
    LOG.warning("AirPrint bridge task registered but TCP 631 is not listening yet")
    return False


def share_printer(printer):
    # In USB/IP mode the shared queue must be the USB one: release the share
    # name from any other AirUSB queue (e.g. the RAW 9100 queue created by
    # --net-print) so the SMB share name is not held by the wrong printer.
    r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
             f"Get-Printer | Where-Object {{$_.Name -ne {ps_quote(printer)} -and $_.Shared "
             f"-and $_.ShareName -eq {ps_quote(SHARE_NAME)}}} | "
             "ForEach-Object {Set-Printer -Name $_.Name -Shared $false}; "
             f"if(Get-Printer -Name {ps_quote(printer)} -ErrorAction SilentlyContinue)"
             f"{{Set-Printer -Name {ps_quote(printer)} -Shared $true -ShareName {ps_quote(SHARE_NAME)}}}"],
            timeout=20)
    return r.returncode == 0


def printers():
    """List installed printers as dicts (Name, PortName, DriverName, Shared, ShareName)."""
    r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
             "Get-Printer | Select-Object Name,PortName,DriverName,Shared,ShareName | ConvertTo-Json -Compress"],
            timeout=15)
    if r.returncode != 0 or not r.stdout.strip():
        return []
    try:
        data = json.loads(r.stdout)
    except ValueError:
        LOG.warning("cannot parse printer list: %r", r.stdout[:120])
        return []
    if isinstance(data, dict):
        data = [data]
    return [p for p in data if isinstance(p, dict) and p.get("Name")]


def is_virtual_printer(name):
    lowered = name.lower()
    return any(k in lowered for k in ("print to pdf", "xps", "fax", "onenote", "fineprint", "send to"))


def is_usb_queue(p):
    """True for a printer queue that sits on a USB port (the attached device)."""
    port = str(p.get("PortName") or "")
    return port.upper().startswith("USB") and port != NET_PORT_NAME


def wait_for_printer(before_names, timeout=30, say=LOG.info):
    """Pick the Brother/AirUSB USB queue, waiting only when Windows still has to create it."""
    def preferred(items):
        # USB/IP mode must use the queue Windows created for the attached USB
        # device. The RAW 9100 queue from --net-print ("Brother MFC-7420
        # (AirUSB)" on AirUSB_Board) also matches by name, but sharing or
        # bridging it would route jobs back to the board that is currently
        # owned by USB/IP.
        hits = [p for p in items
                if ("brother" in p["Name"].lower() or "airusb" in p["Name"].lower())
                and str(p.get("PortName") or "") != NET_PORT_NAME]
        if not hits:
            return None
        for bucket in (
            [p for p in hits if is_usb_queue(p)],
            hits,
        ):
            if bucket:
                return bucket[0]
        return None

    # Re-install / reconnect: the queue may already exist from a previous attach,
    # in which case there is nothing to wait for.
    current = printers()
    known = preferred([p for p in current if p["Name"] in before_names])
    if known:
        return known["Name"]
    deadline = time.time() + timeout
    announced = False
    while True:
        current = printers()
        new = [p for p in current if p["Name"] not in before_names]
        pick = preferred(new)
        if pick:
            return pick["Name"]
        if time.time() >= deadline:
            break
        if not announced:
            say("→ 等待 Windows 识别打印机 ...")
            announced = True
        time.sleep(1.5)
    usable = [p for p in current if not is_virtual_printer(p["Name"])
              and str(p.get("PortName") or "") != NET_PORT_NAME]
    usable.sort(key=lambda p: 0 if is_usb_queue(p) else 1)
    return usable[0]["Name"] if usable else ""


def raw_port_open(server, timeout=3):
    """Check whether the board accepts RAW/JetDirect connections on TCP 9100."""
    try:
        with socket.create_connection((server, 9100), timeout=timeout):
            return True
    except OSError:
        return False


def board_model_name(server, wait=3.0):
    """Best effort: read the printer model from the board's mDNS advertisement."""
    try:
        from zeroconf import Zeroconf, ServiceBrowser
    except Exception:
        LOG.warning("zeroconf unavailable; cannot read printer model from mDNS")
        return None
    found = []

    class Listener:
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name, timeout=1500)
                if info:
                    found.append(info)
            except Exception:
                pass

        def update_service(self, *a):
            pass

        def remove_service(self, *a):
            pass

    zc = None
    try:
        zc = Zeroconf()
        ServiceBrowser(zc, ["_pdl-datastream._tcp.local.", "_ipp._tcp.local."], Listener())
        time.sleep(wait)
    except Exception:
        return None
    finally:
        try:
            if zc is not None:
                zc.close()
        except Exception:
            pass
    for info in found:
        try:
            if server not in [str(a) for a in info.parsed_addresses()]:
                continue
            props = {}
            for k, v in (info.properties or {}).items():
                key = k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
                val = v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v or "")
                props[key] = val
            model = props.get("ty") or props.get("product")
            if model:
                return model.strip()
        except Exception:
            continue
    return None


def driver_installed(name):
    r = run(["powershell", "-NoProfile", "-Command",
             "if(Get-PrinterDriver -Name " + ps_quote(name) + " -ErrorAction SilentlyContinue){'yes'}"],
            timeout=12)
    return "yes" in (r.stdout or "")


def net_driver(model, override=None):
    """Pick an installed driver for the RAW 9100 network queue."""
    if override:
        return override
    queues = printers()
    for p in queues:
        if model and model.lower() in str(p["Name"]).lower():
            return p["DriverName"]
    for p in queues:
        if "brother" in str(p["Name"]).lower():
            return p["DriverName"]
    return "Brother Laser Leg Type1 Class Driver"


def remove_net_print(say=LOG.info):
    """Remove the RAW 9100 network queues and port created by --net-print."""
    script = (PS_UTF8 +
              "$qs=@(Get-Printer | Where-Object {$_.PortName -eq '" + NET_PORT_NAME + "'}); "
              "$names=@($qs | ForEach-Object {$_.Name}); "
              "$qs | ForEach-Object { Remove-Printer -Name $_.Name }; "
              "if(@(Get-Printer | Where-Object {$_.PortName -eq '" + NET_PORT_NAME + "'}).Count -eq 0 "
              "-and (Get-PrinterPort -Name '" + NET_PORT_NAME + "' -ErrorAction SilentlyContinue)) "
              "{ Remove-PrinterPort -Name '" + NET_PORT_NAME + "' }; "
              "$names | ConvertTo-Json -Compress")
    r = run(["powershell", "-NoProfile", "-Command", script], timeout=25)
    names = []
    text = (r.stdout or "").strip()
    if text:
        try:
            data = json.loads(text)
            names = [data] if isinstance(data, str) else [x for x in data if isinstance(x, str)]
        except ValueError:
            pass
    for name in names:
        say(f"→ 已移除网络打印队列「{name}」")
    return names


def do_net_print(server=None, driver=None, status=None):
    """Add a network printer queue (RAW 9100) without touching USB/IP.

    The board keeps serving iPhone AirPrint while the PC prints over the
    network; jobs are serialized by the board's owner arbitration. PC
    scanning still needs the USB/IP borrow/return modes.
    """
    def say(msg):
        LOG.info(msg)
        if status:
            status(msg)

    if not is_admin():
        raise RuntimeError("需要管理员权限")
    say("1/3 发现 AirUSB 板子 ...")
    if not server:
        boards = discover_boards()
        if len(boards) == 1:
            server = boards[0]
        elif len(boards) > 1:
            raise RuntimeError(f"发现多台 AirUSB：{', '.join(boards)}，请用 --server 指定")
        else:
            raise RuntimeError("局域网内未发现 AirUSB 板子，请确认板子已连上同一 Wi-Fi")
    alive, rssi = board_info(server)
    say(f"2/3 板子 {server}：{'在线' if alive else 'Web 页面无响应'}"
        + (f"，Wi-Fi {rssi} dBm" if rssi is not None else ""))
    if not alive:
        raise RuntimeError(f"板子无响应，请检查 http://{server}/")
    if not raw_port_open(server):
        raise RuntimeError(
            f"板子 RAW 端口未开放（{server}:9100）。\n"
            "可能原因：打印机正被 USB/IP 借用（PC 扫描 / 仅电脑模式），或正在打印其他任务。\n"
            "请先点「卸载 / 还原本机」归还 USB，稍候后再试。")
    model = board_model_name(server)
    if model:
        say(f"→ 从 mDNS 识别到打印机：{model}")
    else:
        say("→ 未识别到型号，队列将使用默认名称「AirUSB Printer」")
    say("3/3 添加网络打印队列（RAW 9100，不占用 USB）...")
    drv = net_driver(model, driver)
    if not driver_installed(drv):
        raise RuntimeError(
            f"未找到打印驱动「{drv}」。\n"
            "请先运行一次「一键安装」或「仅电脑打印 / 扫描」让 Windows 装好驱动，"
            "或用 --driver 指定一个已安装的驱动名。")
    # Create or refresh the printer port (the board IP may have changed).
    r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
             "$p=Get-PrinterPort -Name " + ps_quote(NET_PORT_NAME) +
             " -ErrorAction SilentlyContinue; if($p){$p.PrinterHostAddress}"], timeout=12)
    host = (r.stdout or "").strip()
    if host and host != server:
        say(f"→ 板子 IP 已变化（{host} → {server}），重建网络端口 ...")
        remove_net_print(say)
        host = ""
    if not host:
        run(["powershell", "-NoProfile", "-Command",
             "Add-PrinterPort -Name " + ps_quote(NET_PORT_NAME) +
             " -PrinterHostAddress '" + server + "'"], timeout=15, check=True)
    name = f"{model} (AirUSB)" if model else "AirUSB Printer"
    r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
             "$q=Get-Printer -Name " + ps_quote(name) +
             " -ErrorAction SilentlyContinue; if($q){$q.PortName}"], timeout=12)
    if (r.stdout or "").strip() and (r.stdout or "").strip() != NET_PORT_NAME:
        name += " (网络)"
    run(["powershell", "-NoProfile", "-Command",
         "if(-not (Get-Printer -Name " + ps_quote(name) + " -ErrorAction SilentlyContinue)) "
         "{Add-Printer -Name " + ps_quote(name) + " -DriverName " + ps_quote(drv) +
         " -PortName " + ps_quote(NET_PORT_NAME) + "}"], timeout=20, check=True)
    say(f"→ 网络打印机「{name}」已就绪（{server}:9100 RAW）")
    say("→ 板子原生 iPhone AirPrint 不受影响")
    return ("网络打印添加成功！\n"
            f"打印机：{name}\n"
            f"地址：{server}:9100（RAW）\n"
            "PC 扫描仍需借用 USB：点「一键安装」或「仅电脑打印 / 扫描」借用，"
            "用完点「卸载 / 还原本机」归还。")


def do_install(with_airprint=True, server=None, status=None):
    def say(msg):
        LOG.info(msg)
        if status:
            status(msg)

    if not is_admin():
        raise RuntimeError("Administrator privileges required")
    say("1/5 安装 USB/IP 驱动 (usbip-win2) ...")
    install_usbip_win2(say)
    before = {p["Name"] for p in printers()}
    say("2/5 扫描局域网内的 AirUSB 板子 ...")
    server = attach_board(server, status=say)
    say(f"已连接 AirUSB ({server})")
    if with_airprint:
        say("3/5 配置 iPhone 共享所需的网络与防火墙 ...")
        configure_network_and_firewall()
    else:
        say("3/5 仅电脑模式：跳过打印机共享与防火墙配置")
    printer = wait_for_printer(before, timeout=30, say=say)
    if not printer:
        raise RuntimeError("已连接 AirUSB，但 Windows 尚未识别到打印机。请确认打印机已开机，"
                           "稍等片刻后点「重新连接打印机」重试")
    say(f"→ Windows 已识别打印机：{printer}")
    if with_airprint:
        if share_printer(printer):
            say(f"→ 已把打印机共享为 \\\\{socket.gethostname()}\\{SHARE_NAME}")
        else:
            say("⚠ 打印机共享设置失败（不影响本机打印）")
        say("4/5 安装 iPhone AirPrint 桥接服务 ...")
        if register_airprint_task(printer):
            say("→ iPhone AirPrint 桥接已启动（TCP 631 监听中）")
        else:
            say("⚠ AirPrint 桥接任务已创建，但端口 631 尚未就绪；可稍等后查看日志")
    else:
        say("4/5 跳过 iPhone AirPrint 桥接服务")
    say("5/5 完成")
    return f"安装完成！\n板子：{server}\n打印机：{printer}\n" + (
        "iPhone 打印：在同一 Wi-Fi 的打印列表中选择 AirUSB 打印机。" if with_airprint else ""
    )


def usbip_imported_ports():
    if not USBIP.exists():
        return []
    r = run([str(USBIP), "port"], timeout=8)
    return sorted({int(m.group(1)) for m in re.finditer(r"(?im)^\s*Port\s+(\d+)\s*:", r.stdout)})


def uninstall_all(remove_driver=False, status=None):
    """Undo the PC-side integration while keeping the printer's Windows drivers.

    Removes the scheduled bridge task, detaches all USB/IP devices, clears the
    persistent stash, removes the IPP firewall rule and stops sharing a printer
    that was shared as AirUSB. The usbip-win2 driver stays installed unless
    remove_driver is set; it can also be removed from Windows Installed apps.
    """
    def say(msg):
        LOG.info(msg)
        if status:
            status(msg)

    if not is_admin():
        raise RuntimeError("Administrator privileges required")
    say("① 停止并删除 iPhone AirPrint 桥接任务 ...")
    run(["schtasks", "/End", "/TN", TASK_NAME], timeout=10)
    run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], timeout=10)

    say("② 断开本机 USB/IP 打印机并清除自动重连 ...")
    if USBIP.exists():
        ports = usbip_imported_ports()
        for port in ports:
            r = run([str(USBIP), "detach", "-p", str(port)], timeout=8)
            say(f"→ 已断开端口 {port}" if r.returncode == 0 else f"→ 端口 {port} 未连接")
        # With no imported devices left, `port --stash` stores an empty list and
        # therefore removes the persistent auto-attach entries.
        if not usbip_imported_ports():
            run([str(USBIP), "port", "--stash"], timeout=8)
            left = run([str(USBIP), "list", "--persistent"], timeout=8).stdout.strip()
            if left:
                say("⚠ 仍有持久化 USB/IP 记录，请重启电脑后再检查")
    if not USBIP.exists():
        say("→ 未安装 usbip-win2，跳过")
    kill_orphan_usbip(say)

    say("③ 移除防火墙规则、打印机共享与网络打印队列 ...")
    remove_firewall_rule()
    remove_net_print(say)
    for p in printers():
        shared_as = str(p.get("ShareName") or "")
        if p.get("Shared") and shared_as.lower() == SHARE_NAME.lower():
            r = run(["powershell", "-NoProfile", "-Command", PS_UTF8 +
                     f"Set-Printer -Name {ps_quote(p['Name'])} -Shared $false"], timeout=15)
            if r.returncode == 0:
                say(f"→ 已取消共享打印机「{p['Name']}」")
            else:
                say(f"⚠ 取消共享失败：{(r.stderr or r.stdout).strip()[:120]}")

    if remove_driver:
        say("④ 卸载 usbip-win2 驱动 ...")
        if USBIP_UNINSTALL.exists():
            code, out = run_tree([str(USBIP_UNINSTALL), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"],
                                 timeout=90)
            if code == 0:
                say("→ usbip-win2 已卸载（可能需要在 Windows「应用」确认或重启）")
            else:
                say(f"⚠ usbip-win2 卸载未完成（退出码 {code}）：{out[-200:]}")
        else:
            say("→ 未找到 usbip-win2 卸载程序，跳过")
    else:
        say("④ 保留 usbip-win2 驱动（可在 Windows「应用」中自行卸载）")

    say("⑤ 本机 AirUSB 设置已还原")
    return ("还原完成：已删除 AirPrint 自启动任务、断开 USB/IP 连接并移除防火墙规则。\n"
            + ("usbip-win2 驱动已一并卸载。" if remove_driver
               else "usbip-win2 驱动与 Windows 打印机驱动已保留。"))


def run_bridge(argv):
    script = base_dir() / "airprint-bridge.py"
    if not script.exists():
        raise RuntimeError(f"bridge script missing: {script}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(BRIDGE_LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers, force=True)
    sys.argv = [str(script)] + argv
    try:
        import runpy
        runpy.run_path(str(script), run_name="__main__")
    except Exception:
        logging.getLogger("airusb-setup").exception("AirPrint bridge crashed")
        raise


def opt_value(args, flag):
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return None


def run_gui():
    import tkinter as tk
    from tkinter import messagebox, scrolledtext

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    root = tk.Tk()
    root.title("AirUSB 一键安装与修复")
    root.minsize(560, 420)
    font = "Microsoft YaHei UI"

    header = tk.Frame(root)
    header.pack(fill="x", padx=16, pady=(14, 4))
    tk.Label(header, text="AirUSB — 无线 USB 打印机", font=(font, 15, "bold")).pack()
    tk.Label(header, text="请保持电脑与 AirUSB 板子在同一 Wi-Fi，然后点下方按钮。",
             font=(font, 10)).pack(pady=(4, 0))

    out = scrolledtext.ScrolledText(root, width=64, height=13, font=("Consolas", 9), state="disabled")
    out.pack(padx=14, pady=10, fill="both", expand=True)

    messages = queue.Queue()

    def drain():
        try:
            while True:
                kind, payload = messages.get_nowait()
                if kind == "log":
                    out.configure(state="normal")
                    out.insert("end", payload + "\n")
                    out.see("end")
                    out.configure(state="disabled")
                elif kind == "busy":
                    for b in action_buttons:
                        b.configure(state="disabled" if payload else "normal")
        except queue.Empty:
            pass
        root.after(120, drain)

    def status(msg):
        messages.put(("log", msg))

    def set_busy(flag):
        messages.put(("busy", flag))

    def run_task(work):
        for b in action_buttons:
            b.configure(state="disabled")

        def wrapper():
            lock = acquire_work_lock()
            try:
                if lock is None:
                    status("另一个 AirUSB 安装/修复任务正在运行，请等它结束后再试。")
                else:
                    work()
            except Exception as exc:
                LOG.exception("task failed")
                status("失败：" + str(exc) + f"\n详细日志：{LOG_FILE}")
            finally:
                release_work_lock(lock)
                set_busy(False)

        threading.Thread(target=wrapper, daemon=True).start()

    def install(with_airprint):
        def work():
            status("开始安装 ...")
            status(do_install(with_airprint, status=status))
        run_task(work)

    def recover():
        def work():
            status("重新枚举 / 修复连接 ...")
            server = attach_board(status=status)
            status(f"修复完成：已连接到 {server}")
        run_task(work)

    def reconnect():
        def work():
            server = attach_board(status=status)
            status(f"重新连接完成：已连接到 {server}")
        run_task(work)

    def uninstall():
        if not messagebox.askyesno(
                "卸载 / 还原本机设置",
                "将删除 AirPrint 自启动任务、断开 USB/IP 打印机连接、移除防火墙规则，"
                "取消 AirUSB 的打印机共享，并删除 AirUSB 网络打印队列。\n\n"
                "Windows 打印机驱动和 usbip-win2 驱动会保留。\n\n继续吗？"):
            return

        def work():
            status("开始还原本机设置 ...")
            status(uninstall_all(status=status))
        run_task(work)

    def netprint():
        def work():
            status("添加网络打印队列 ...")
            status(do_net_print(status=status))
        run_task(work)

    def open_logs():
        try:
            os.startfile(LOG_DIR)
        except Exception as exc:
            status(f"无法打开日志目录：{exc}")

    buttons = tk.Frame(root)
    buttons.pack(fill="x", padx=14, pady=(0, 6))
    buttons.columnconfigure(0, weight=1)
    buttons.columnconfigure(1, weight=1)
    b_both = tk.Button(buttons, text="一键安装（电脑 + iPhone）", font=(font, 10, "bold"),
                       command=lambda: install(True), height=2)
    b_pc = tk.Button(buttons, text="仅电脑打印 / 扫描", font=(font, 10),
                     command=lambda: install(False), height=2)
    b_both.grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=(0, 6))
    b_pc.grid(row=0, column=1, sticky="ew", padx=(6, 0), pady=(0, 6))

    buttons2 = tk.Frame(root)
    buttons2.pack(fill="x", padx=14, pady=(0, 10))
    for c in range(3):
        buttons2.columnconfigure(c, weight=1)
    b_reconnect = tk.Button(buttons2, text="重新连接打印机", font=(font, 10),
                            command=reconnect, height=2)
    b_repair = tk.Button(buttons2, text="重新枚举 / 修复连接", font=(font, 10),
                         command=recover, height=2)
    b_uninstall = tk.Button(buttons2, text="卸载 / 还原本机", font=(font, 10),
                            command=uninstall, height=2)
    b_reconnect.grid(row=0, column=0, sticky="ew", padx=(0, 4))
    b_repair.grid(row=0, column=1, sticky="ew", padx=4)
    b_uninstall.grid(row=0, column=2, sticky="ew", padx=(4, 0))
    action_buttons = [b_both, b_pc, b_reconnect, b_repair, b_uninstall]

    buttons3 = tk.Frame(root)
    buttons3.pack(fill="x", padx=14, pady=(0, 10))
    b_net = tk.Button(buttons3, text="网络打印：不占用 USB，iPhone AirPrint 不受影响",
                      font=(font, 10), command=netprint, height=2)
    b_net.pack(fill="x")
    action_buttons.append(b_net)

    footer = tk.Frame(root)
    footer.pack(fill="x", padx=14, pady=(0, 12))
    tk.Label(footer, text="日志：%LOCALAPPDATA%\\AirUSB", font=(font, 8), fg="#666666").pack(side="left")
    tk.Button(footer, text="打开日志文件夹", font=(font, 8), command=open_logs).pack(side="right")

    drain()
    root.mainloop()


def main():
    args = sys.argv[1:]
    LOG.info("started: argv=%s frozen=%s", args, getattr(sys, "frozen", False))
    if "--bridge" in args:
        i = args.index("--bridge")
        run_bridge(args[i + 1:])
        return
    cli = any(flag in args for flag in ("--install", "--attach", "--uninstall", "--net-print"))
    if cli:
        attach_parent_console()
    if not is_admin():
        elevate()
        return
    lock = 0
    if cli:
        lock = acquire_work_lock()
        if lock is None:
            msg = "另一个 AirUSB 安装/修复任务正在运行，请等它结束后再试。"
            LOG.warning("another AirUSB installer task holds the work lock")
            report_cli(msg)
            sys.exit(2)
    try:
        if "--install" in args:
            report_cli(do_install(with_airprint="--no-airprint" not in args,
                                  server=opt_value(args, "--server")))
            return
        if "--attach" in args:
            report_cli(f"已连接 AirUSB ({attach_board(opt_value(args, '--server'))})")
            return
        if "--net-print" in args:
            report_cli(do_net_print(server=opt_value(args, "--server"),
                                    driver=opt_value(args, "--driver")))
            return
        if "--uninstall" in args:
            report_cli(uninstall_all(remove_driver="--remove-driver" in args))
            return
        run_gui()
    finally:
        release_work_lock(lock)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        LOG.exception("AirUSB setup crashed")
        report_cli(f"失败：{exc}\n详细日志：{LOG_FILE}")
        sys.exit(1)
