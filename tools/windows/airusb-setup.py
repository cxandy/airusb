#!/usr/bin/env python3
"""AirUSB all-in-one Windows installer.

Self-contained PyInstaller build: bundles the signed usbip-win2 installer and
the AirPrint bridge, so a customer only needs to double-click one exe.

Modes:
    (no args)      GUI installer (elevates itself via UAC if needed)
    --install      silent install (must already be elevated)
    --attach       re-discover board and re-attach printer
    --bridge       run the bundled AirPrint IPP/mDNS bridge (used by scheduled task)
"""

import ctypes
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

LOG_DIR = Path(os.environ.get("LOCALAPPDATA", ".")) / "AirUSB"
LOG_FILE = LOG_DIR / "setup.log"
TASK_NAME = "AirUSB AirPrint Bridge"
USBIP = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "USBip" / "usbip.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def base_dir():
    return Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).parent


def log_setup():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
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
    ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1)


def run(cmd, check=False, timeout=20):
    LOG.info("run: %s", cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
    return subprocess.run(
        cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=timeout,
        check=check,
    )


def board_http(ip, path="", method="GET", timeout=3):
    """Call the ESPHome web API on the board, bypassing any Windows proxy."""
    import urllib.request
    import urllib.error
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://{ip}/{path}", data=b"" if method == "POST" else None,
                                 method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def board_info(ip):
    """Return (alive, rssi_dbm_or_None) from the board's status page and sensor."""
    import json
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
    """Toggle an ESPHome switch by display name, e.g. 'USB-A Port Power'."""
    from urllib.parse import quote
    path = f"switch/{quote(name)}/{action}"
    code, body = board_http(ip, path, "POST", 4)
    LOG.info("board switch %s %s -> HTTP %s", name, action, code)
    return code == 200


def local_subnet():
    r = run(["powershell", "-NoProfile", "-Command",
             "$i=(Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric | Select-Object -First 1).InterfaceIndex; "
             "(Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $i | Where-Object {$_.IPAddress -notlike '169.254.*'} | Select-Object -First 1).IPAddress"])
    ip = r.stdout.strip()
    if not ip or ip.count(".") != 3:
        raise RuntimeError("Cannot determine local IPv4 address (Wi-Fi connected?)")
    return ip, ".".join(ip.split(".")[:3])


def discover_boards(wait=1.5):
    """Find AirUSB boards by probing TCP 3240 on the local /24 subnet."""
    local_ip, prefix = local_subnet()
    socks = []
    for n in range(1, 255):
        ip = f"{prefix}.{n}"
        if ip == local_ip:
            continue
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


def install_usbip_win2():
    if USBIP.exists():
        LOG.info("usbip-win2 already installed at %s", USBIP)
        return
    arch = os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64")
    name = "USBip-0.9.8.1-arm64.exe" if arch == "ARM64" else "USBip-0.9.8.1-x64.exe"
    src = base_dir() / name
    if not src.exists():
        raise RuntimeError(f"Bundled installer missing: {name}")
    LOG.info("Installing %s ...", name)
    r = run([str(src), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"], timeout=300)
    if r.returncode != 0 or not USBIP.exists():
        raise RuntimeError(f"usbip-win2 install failed (exit {r.returncode}): {r.stderr or r.stdout}")
    LOG.info("usbip-win2 installed")


def configure_network_and_firewall():
    run(["powershell", "-NoProfile", "-Command",
         "$p=Get-NetConnectionProfile | Where-Object {$_.IPv4Connectivity -ne 'NoTraffic'} | Select-Object -First 1; "
         "if($p -and $p.NetworkCategory -eq 'Public'){Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private}"])
    run(["netsh", "advfirewall", "firewall", "add",
         "rule", "name=AirUSB AirPrint (IPP 631)", "dir=in", "action=allow",
         "protocol=TCP", "localport=631", "profile=private"])
    LOG.info("Network profile and firewall configured")


def usbip_list(server, timeout=8):
    try:
        r = run([str(USBIP), "list", "-r", server], timeout=timeout)
        return True, r.stdout
    except subprocess.TimeoutExpired:
        return False, ""


def kill_orphan_usbip(say=LOG.info):
    """Remove stale usbip.exe daemon processes holding the libusbK driver lock."""
    try:
        r = run(["taskkill", "/F", "/T", "/IM", "usbip.exe"], timeout=10)
        say("→ 清理残留 usbip 进程：" + (r.stdout + r.stderr).strip().replace("\r\n", " "))
    except subprocess.TimeoutExpired:
        say("→ 清理残留 usbip 进程超时")


def power_cycle_usb(server, say=LOG.info):
    """Use ESPHome's USB-A Port Power switch to replug the USB device."""
    say("→ 通过 ESPHome 对 USB-A 口断电重插 ...")
    if board_switch(server, "USB-A Port Power", "turn_off"):
        time.sleep(2)
        board_switch(server, "USB-A Port Power", "turn_on")
        time.sleep(6)


def restart_board(server, say=LOG.info):
    """Reboot the board via ESPHome's Restart Device switch."""
    say("→ 通过 ESPHome 远程重启板子 ...")
    if board_switch(server, "Restart Device", "turn_on"):
        for _ in range(15):
            time.sleep(2)
            alive, _ = board_info(server)
            if alive:
                say("→ 板子已重新上线")
                return
    say("→ 等待板子上线超时")


def wait_for_export(server, bus_id="1-1", tries=3, delay=3):
    for _ in range(tries):
        ok, out = usbip_list(server)
        if ok and bus_id in out:
            return True, out
        time.sleep(delay)
    return False, ""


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
            raise RuntimeError(f"发现多台 AirUSB：{', '.join(boards)}，请手动指定")
        else:
            raise RuntimeError("局域网内未发现 AirUSB 板子，请确认板子已连上同一 Wi-Fi")

    # 1. Board alive + Wi-Fi signal
    alive, rssi = board_info(server)
    say(f"① 板子 {server}：{'在线' if alive else 'Web 页面无响应'}"
        + (f"，Wi-Fi {rssi} dBm" if rssi is not None else ""))
    if not alive:
        boards = discover_boards()
        if boards:
            server = boards[0]
            alive, rssi = board_info(server)
            say(f"① 重新发现板子 {server}：{'在线' if alive else '无响应'}")
        if not alive:
            raise RuntimeError("板子 Web 页面无响应，请检查 Wi-Fi 或在路由器里查看其 IP")

    # 2. USB device enumerated / exported
    ok, out = usbip_list(server)
    if ok and bus_id in out:
        dev = next((l.strip() for l in out.splitlines() if bus_id in l), bus_id)
        say(f"② 打印机已就绪：{dev}")
    else:
        say("② 板子尚未枚举出 USB 打印机，开始自动恢复 ...")
        power_cycle_usb(server, say)
        ok, out = wait_for_export(server, bus_id)
        if not ok:
            restart_board(server, say)
            ok, out = wait_for_export(server, bus_id, tries=5, delay=2)
        if not ok:
            raise RuntimeError("板子仍无法枚举 USB 打印机：请检查 USB-A 接线与 5V 供电，"
                               f"或打开 http://{server}/ 查看状态")
        say("② 自动恢复成功，打印机现已导出")

    # 3. Clean stale local sessions / orphan usbip.exe daemons before attaching
    say("③ 清理残留的 USB/IP 会话 ...")
    try:
        run([str(USBIP), "detach", "-p", "1"], timeout=8)
    except subprocess.TimeoutExpired:
        pass
    kill_orphan_usbip(say)

    # 4. Attach with a short timeout; on timeout kill child tree and retry once
    for attempt in range(2):
        proc = subprocess.Popen(
            [str(USBIP), "attach", "-r", server, "-b", bus_id, "--once"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NO_WINDOW,
        )
        try:
            stdout, stderr = proc.communicate(timeout=20)
            msg = (stdout + stderr).decode("utf-8", errors="replace").strip()
            say("④ " + msg)
            if proc.returncode == 0:
                break
        except subprocess.TimeoutExpired:
            say("④ 连接超时（20 秒），结束残留进程并重新枚举 ...")
            try:
                run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=8)
            except subprocess.TimeoutExpired:
                pass
            kill_orphan_usbip(say)
            power_cycle_usb(server, say)
            ok, out = wait_for_export(server, bus_id)
            if not ok:
                raise RuntimeError(f"重插后板子仍未导出打印机，请查看板子状态页 http://{server}/")
    else:
        raise RuntimeError(f"连接打印机失败，请查看板子状态页 http://{server}/")

    run([str(USBIP), "port", "--stash", "1"], timeout=10)
    say("⑤ 已保存持久化重连")
    return server


def register_airprint_task(printer="Brother MFC-7420"):
    exe = sys.executable
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Scheduled task requires the packaged exe")
    tr = f'"{exe}" --bridge --printer "{printer}" --port 631'
    r = run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr,
             "/SC", "ONLOGON", "/RL", "HIGHEST", "/F"])
    if r.returncode != 0:
        raise RuntimeError(f"Failed to create scheduled task: {r.stderr or r.stdout}")
    run(["schtasks", "/Run", "/TN", TASK_NAME])
    LOG.info("AirPrint bridge task registered and started")


def share_printer(printer="Brother MFC-7420"):
    run(["powershell", "-NoProfile", "-Command",
         f"if(Get-Printer -Name '{printer}' -ErrorAction SilentlyContinue)"
         f"{{Set-Printer -Name '{printer}' -Shared $true -ShareName 'AirUSB'}}"])


def printers():
    r = run(["powershell", "-NoProfile", "-Command",
             "Get-Printer | Where-Object {$_.PortName -notlike 'PORTPROMPT*'} | "
             "Select-Object -ExpandProperty Name"])
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


def do_install(with_airprint=True, server=None, status=None):
    def say(msg):
        LOG.info(msg)
        if status:
            status(msg)

    if not is_admin():
        raise RuntimeError("Administrator privileges required")
    say("1/5 安装 USB/IP 驱动 (usbip-win2) ...")
    install_usbip_win2()
    say("2/5 扫描局域网内的 AirUSB 板子 ...")
    server = attach_board(server, status=say)
    say(f"已连接 AirUSB ({server})")
    say("3/5 配置网络与防火墙 ...")
    configure_network_and_firewall()
    ps = printers()
    printer = next((p for p in ps if "Brother" in p or "AirUSB" in p), ps[0] if ps else "")
    if printer:
        share_printer(printer)
    if with_airprint:
        say("4/5 安装 iPhone AirPrint 桥接服务 ...")
        register_airprint_task(printer)
    else:
        say("4/5 跳过 iPhone AirPrint 桥接服务")
    say("5/5 完成")
    return f"安装完成！\n板子：{server}\n打印机：{printer or '请检查 Windows 打印机列表'}\n" + (
        "iPhone 打印：在同一 Wi-Fi 的打印列表中选择 AirUSB 打印机。" if with_airprint else ""
    )


def run_bridge(argv):
    script = base_dir() / "airprint-bridge.py"
    if not script.exists():
        raise RuntimeError(f"bridge script missing: {script}")
    sys.argv = [str(script)] + argv
    try:
        import runpy
        runpy.run_path(str(script), run_name="__main__")
    except Exception:
        LOG.exception("AirPrint bridge crashed")
        raise


def main():
    args = sys.argv[1:]
    LOG.info("started: argv=%s frozen=%s", args, getattr(sys, "frozen", False))
    if "--bridge" in args:
        i = args.index("--bridge")
        run_bridge(args[i + 1:])
        return
    if not is_admin():
        elevate()
        return
    if "--install" in args:
        print(do_install(with_airprint="--no-airprint" not in args,
                         server=args[args.index("--server") + 1] if "--server" in args else None))
        return

    import tkinter as tk
    from tkinter import scrolledtext

    root = tk.Tk()
    root.title("AirUSB 一键安装")
    root.geometry("720x460")
    tk.Label(root, text="AirUSB — 无线 USB 打印机安装", font=("Microsoft YaHei UI", 14, "bold")).pack(pady=(14, 6))
    tk.Label(root, text="请保持电脑与 AirUSB 板子在同一 Wi-Fi，然后点下方按钮。",
             font=("Microsoft YaHei UI", 10)).pack()
    out = scrolledtext.ScrolledText(root, width=72, height=14, font=("Consolas", 9))
    out.pack(padx=14, pady=10, fill="both", expand=True)

    def status(msg):
        out.insert("end", msg + "\n")
        out.see("end")
        root.update_idletasks()

    def worker(with_airprint):
        buttons[0]["state"] = buttons[1]["state"] = buttons[2]["state"] = "disabled"
        try:
            result = do_install(with_airprint, status=status)
            status(result)
        except Exception as exc:
            LOG.exception("install failed")
            status("失败：" + str(exc) + f"\n详细日志：{LOG_FILE}")
        finally:
            buttons[0]["state"] = buttons[1]["state"] = buttons[2]["state"] = "normal"

    def recover_worker():
        for b in buttons:
            b["state"] = "disabled"
        try:
            boards = discover_boards()
            if not boards:
                raise RuntimeError("未发现 AirUSB 板子，请检查 Wi-Fi")
            server = boards[0]
            alive, rssi = board_info(server)
            status(f"板子 {server}：{'在线' if alive else '无响应'}"
                   + (f"，Wi-Fi {rssi} dBm" if rssi is not None else ""))
            power_cycle_usb(server, status)
            ok, _ = wait_for_export(server)
            if not ok:
                restart_board(server, status)
                ok, _ = wait_for_export(server, tries=5, delay=2)
            status("恢复完成：打印机已重新枚举" if ok else "仍未枚举出打印机，请检查 USB-A 接线与供电")
        except Exception as exc:
            LOG.exception("recovery failed")
            status("恢复失败：" + str(exc) + f"\n详细日志：{LOG_FILE}")
        finally:
            for b in buttons:
                b["state"] = "normal"

    def start(with_airprint):
        threading.Thread(target=worker, args=(with_airprint,), daemon=True).start()

    bar = tk.Frame(root)
    bar.pack(pady=(0, 14))
    buttons = [
        tk.Button(bar, text="一键安装（电脑 + iPhone）", command=lambda: start(True), width=24),
        tk.Button(bar, text="仅电脑打印 / 扫描", command=lambda: start(False), width=20),
        tk.Button(bar, text="重新连接打印机", command=lambda: start(False), width=18),
        tk.Button(bar, text="重启板子 / 重新枚举 USB", command=lambda: threading.Thread(target=recover_worker, daemon=True).start(), width=24),
    ]
    for b in buttons:
        b.pack(side="left", padx=4)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOG.exception("AirUSB setup crashed")
        raise
