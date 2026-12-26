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


def run(cmd, check=False, timeout=300):
    LOG.info("run: %s", cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
    return subprocess.run(
        cmd, shell=isinstance(cmd, str), capture_output=True, text=True,
        encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=timeout,
        check=check,
    )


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
    end_at = __import__("time").time() + wait
    open_ips = []
    while socks and __import__("time").time() < end_at:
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


def attach_board(server=None, bus_id="1-1"):
    if not USBIP.exists():
        raise RuntimeError("usbip-win2 is not installed")
    if not server:
        boards = discover_boards()
        if len(boards) == 1:
            server = boards[0]
        elif len(boards) > 1:
            raise RuntimeError(f"Multiple AirUSB boards found: {', '.join(boards)}; specify one")
        else:
            raise RuntimeError("No AirUSB board found on the LAN. Check Wi-Fi and try again.")
    LOG.info("Using AirUSB board at %s", server)
    r = run([str(USBIP), "list", "-r", server])
    LOG.info("%s", r.stdout.strip())
    r = run([str(USBIP), "attach", "-r", server, "-b", bus_id, "--once"])
    LOG.info("%s", (r.stdout + r.stderr).strip())
    run([str(USBIP), "port", "--stash", "1"])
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
    server = attach_board(server)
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
    root.geometry("620x460")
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

    def start(with_airprint):
        threading.Thread(target=worker, args=(with_airprint,), daemon=True).start()

    bar = tk.Frame(root)
    bar.pack(pady=(0, 14))
    buttons = [
        tk.Button(bar, text="一键安装（电脑 + iPhone）", command=lambda: start(True), width=24),
        tk.Button(bar, text="仅电脑打印 / 扫描", command=lambda: start(False), width=20),
        tk.Button(bar, text="重新连接打印机", command=lambda: start(False), width=18),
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
