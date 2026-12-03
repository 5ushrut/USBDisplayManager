from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

from . import device_probe as probe
from . import native_win as nat
from .device_probe import Health, Snapshot, Tone
from .settings import AppSettings

_CREATE_NO_WINDOW = 0x08000000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000


def run_cmd(file: str, args: list[str], timeout_sec: float = 60.0) -> tuple[int, str]:
    try:
        res = subprocess.run(
            [file, *args],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            creationflags=_CREATE_NO_WINDOW,
        )
        out = ((res.stdout or "") + (res.stderr or "")).strip()
        return res.returncode, out
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    except Exception as ex:
        return -1, str(ex)


class Fixer:
    """Repair actions: restart the vendor app, reset the USB adapter, re-extend the desktop."""

    def __init__(self, settings: AppSettings, log: Callable[[str, Tone], None]) -> None:
        self._s = settings
        self._log = log

    @property
    def _pnputil(self) -> str:
        return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "pnputil.exe")

    @property
    def _proc_name(self) -> str:
        return os.path.basename(self._s.VendorAppPath)

    def _probe(self) -> Snapshot:
        return probe.take_snapshot(self._s)

    def _app_running(self) -> bool:
        return len(nat.find_processes_by_exe(self._proc_name)) > 0

    def smart_reconnect(self) -> bool:
        s = self._probe()
        if s.health == Health.WORKING:
            self._log("The USB monitor is already working.", Tone.GOOD)
            return True

        if s.health == Health.DISPLAY_OFF:
            self._log("Windows sees the monitor but it's not in the desktop. Extending the desktop.", Tone.BUSY)
            self.extend_desktop()
            if self._wait_healthy(8.0):
                return self._done()

        if s.usb_present and s.health in (Health.NO_PICTURE, Health.APP_STOPPED, Health.DISPLAY_OFF):
            self._log("Step 1 of 2: restarting WinUsbDisplay.", Tone.BUSY)
            self.restart_app()
            if self._wait_healthy(20.0):
                return self._done()
            self._log("Restarting the app wasn't enough.", Tone.WARN)

        if not nat.is_admin():
            self._log("Step 2 (USB reset) needs administrator rights. Click \u201cRun as administrator\u201d and try again.", Tone.WARN)
            return False

        self._log("Step 2 of 2: resetting the USB adapter and the virtual display driver.", Tone.BUSY)
        self.hard_reset()
        if self._wait_healthy(25.0):
            return self._done()

        f = self._probe()
        self._log(
            "Still no picture. The adapter is on USB but isn't giving Windows a monitor. Check the HDMI cable and that the monitor is on, then click Reconnect again."
            if f.usb_present
            else "The adapter isn't showing up on USB. Unplug it and plug it back in (try another port).",
            Tone.BAD,
        )
        return False

    def _done(self) -> bool:
        self._log("\u2713 USB monitor reconnected.", Tone.GOOD)
        return True

    def restart_app(self) -> bool:
        self.stop_app()
        time.sleep(0.8)
        return self.start_app()

    def hard_reset(self) -> bool:
        if not nat.is_admin():
            self._log("A hard reset needs administrator rights. Click \u201cRun as administrator\u201d first.", Tone.WARN)
            return False

        self.stop_app()
        snap = self._probe()

        if snap.usb_root is None:
            self._log("Adapter isn't on USB. Asking Windows to rescan for hardware.", Tone.BUSY)
            run_cmd(self._pnputil, ["/scan-devices"], 60.0)
            self._wait(lambda: self._probe().usb_present, 8.0)
            snap = self._probe()

        if snap.usb_root is not None:
            self._log("Restarting the USB adapter (its speaker and touch will blink too).", Tone.BUSY)
            self._restart_device(snap.usb_root.instance_id)

            def _usb_back() -> bool:
                p = self._probe()
                return bool(p.usb_root and p.usb_root.ok and p.display_interface and p.display_interface.ok)

            back = self._wait(_usb_back, 20.0)
            self._log(
                "USB adapter is back." if back else "USB adapter didn't come back cleanly.",
                Tone.BUSY if back else Tone.WARN,
            )
        else:
            self._log("Adapter still not found on USB.", Tone.WARN)

        for v in snap.virtual_outputs:
            parts = v.instance_id.split("\\")
            short = parts[1] if len(parts) > 1 else v.instance_id
            self._log(f"Restarting virtual display output {short}.", Tone.BUSY)
            self._restart_device(v.instance_id)

        time.sleep(1.5)
        return self.start_app()

    def extend_desktop(self) -> bool:
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "DisplaySwitch.exe")
        code, _ = run_cmd(exe, ["/extend"], 15.0)
        time.sleep(1.5)
        return code == 0

    def stop_app(self) -> bool:
        procs = nat.find_processes_by_exe(self._proc_name)
        if not procs:
            return True
        self._log("Closing WinUsbDisplay.", Tone.BUSY)
        handles = []
        for pid, _ in procs:
            h = nat.kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
            if h:
                if ctypes.windll.kernel32.TerminateProcess(h, 1):
                    handles.append(h)
                else:
                    nat.kernel32.CloseHandle(h)
            else:
                self._log(f"Couldn't close WinUsbDisplay (PID {pid}).", Tone.WARN)
        for h in handles:
            try:
                nat.kernel32.WaitForSingleObject(h, 5000)
            finally:
                nat.kernel32.CloseHandle(h)
        return not self._app_running()

    def start_app(self) -> bool:
        if self._app_running():
            return True
        path = self._s.VendorAppPath
        if not os.path.isfile(path):
            self._log(f"WinUsbDisplay.exe wasn't found at {path}.", Tone.BAD)
            return False

        self._log("Starting WinUsbDisplay.", Tone.BUSY)
        try:
            subprocess.Popen(["explorer.exe", path], creationflags=_CREATE_NO_WINDOW)
        except Exception:
            pass
        if self._wait(self._app_running, 8.0):
            return True

        try:
            os.startfile(path)
        except Exception as ex:
            self._log(f"Couldn't start WinUsbDisplay: {ex}", Tone.BAD)
            return False

        ok = self._wait(self._app_running, 6.0)
        if not ok:
            self._log("WinUsbDisplay didn't start.", Tone.BAD)
        return ok

    def _restart_device(self, instance_id: str) -> bool:
        code, out = run_cmd(self._pnputil, ["/restart-device", instance_id], 60.0)
        if code in (0, 3010):
            return True
        self._log(
            f"pnputil couldn't restart the device ({code}): {self._last_line(out)}. Trying disable + enable.",
            Tone.WARN,
        )
        run_cmd(self._pnputil, ["/disable-device", instance_id], 60.0)
        time.sleep(1.5)
        ecode, eout = run_cmd(self._pnputil, ["/enable-device", instance_id], 60.0)
        if ecode in (0, 3010):
            return True
        self._log(f"Enable failed ({ecode}): {self._last_line(eout)}", Tone.BAD)
        return False

    def _wait_healthy(self, timeout_sec: float) -> bool:
        return self._wait(lambda: self._probe().health == Health.WORKING, timeout_sec)

    @staticmethod
    def _wait(cond: Callable[[], bool], timeout_sec: float) -> bool:
        until = time.monotonic() + timeout_sec
        while True:
            if cond():
                return True
            if time.monotonic() >= until:
                return False
            time.sleep(0.75)

    @staticmethod
    def _last_line(s: str) -> str:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
        return lines[-1] if lines else ""


class Startup:
    """Start with Windows via a Task Scheduler logon task (runs elevated without a UAC prompt)."""

    TASK_NAME = "USB Display Manager"

    @classmethod
    def is_enabled(cls) -> bool:
        code, _ = run_cmd("schtasks.exe", ["/Query", "/TN", cls.TASK_NAME], 15.0)
        return code == 0

    @classmethod
    def set_enabled(cls, enable: bool, script_path: str) -> tuple[bool, str]:
        if not enable:
            code, out = run_cmd("schtasks.exe", ["/Delete", "/TN", cls.TASK_NAME, "/F"], 15.0)
            return code == 0, out

        domain = os.environ.get("USERDOMAIN", "")
        user_only = os.environ.get("USERNAME", "")
        full_user = f"{domain}\\{user_only}" if domain else user_only
        user_xml = escape(full_user)

        if getattr(sys, "frozen", False):
            cmd_xml = escape(sys.executable)
            args_xml = "--tray"
        else:
            cmd_xml = escape(nat.pythonw_executable())
            args_xml = escape(f'"{script_path}" --tray')

        xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Starts USB Display Manager in the tray when you sign in.</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{user_xml}</UserId><Delay>PT10S</Delay></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><UserId>{user_xml}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{cmd_xml}</Command><Arguments>{args_xml}</Arguments></Exec>
  </Actions>
</Task>
"""
        tmp = Path(tempfile.gettempdir()) / "UsbDisplayManager-task.xml"
        tmp.write_text(xml, encoding="utf-16")
        try:
            code, out = run_cmd("schtasks.exe", ["/Create", "/TN", cls.TASK_NAME, "/XML", str(tmp), "/F"], 15.0)
            return code == 0, out
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
