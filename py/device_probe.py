from __future__ import annotations

import ctypes
import datetime
import os
import re
from dataclasses import dataclass, field
from enum import Enum

from . import native_win as nat
from .settings import AppSettings
from .vendor_log_watcher import VendorLogWatcher


class Tone(int, Enum):
    GOOD = 0
    WARN = 1
    BAD = 2
    NEUTRAL = 3
    BUSY = 4


class Health(str, Enum):
    UNKNOWN = "Unknown"
    WORKING = "Working"
    NO_PICTURE = "NoPicture"
    DISPLAY_OFF = "DisplayOff"
    APP_STOPPED = "AppStopped"
    DRIVER_PROBLEM = "DriverProblem"
    UNPLUGGED = "Unplugged"


@dataclass(frozen=True)
class DisplayInfo:
    device_name: str
    adapter: str
    adapter_id: str
    monitor: str
    has_monitor: bool
    attached: bool
    primary: bool
    x: int
    y: int
    width: int
    height: int
    hz: int
    is_usb: bool

    @property
    def short_name(self) -> str:
        return self.device_name.replace("\\\\.\\", "")

    @property
    def mode(self) -> str:
        if self.width <= 0:
            return "\u2014"
        return f"{self.width} \u00d7 {self.height}" + (f" @ {self.hz} Hz" if self.hz > 1 else "")

    @property
    def position(self) -> str:
        return f"{self.x}, {self.y}" if (self.attached and self.width > 0) else "\u2014"


@dataclass
class Snapshot:
    taken: datetime.datetime = field(default_factory=datetime.datetime.now)
    usb_root: nat.PnpDevice | None = None
    usb_interfaces: list[nat.PnpDevice] = field(default_factory=list)
    display_interface: nat.PnpDevice | None = None
    virtual_bus: nat.PnpDevice | None = None
    virtual_outputs: list[nat.PnpDevice] = field(default_factory=list)
    app_processes: list[tuple[int, datetime.datetime | None]] = field(default_factory=list)
    displays: list[DisplayInfo] = field(default_factory=list)

    @property
    def usb_present(self) -> bool:
        return self.usb_root is not None

    @property
    def app_running(self) -> bool:
        return len(self.app_processes) > 0

    @property
    def usb_display(self) -> DisplayInfo | None:
        return next((d for d in self.displays if d.is_usb and d.attached and d.width > 0), None)

    @property
    def usb_display_detached(self) -> DisplayInfo | None:
        return next((d for d in self.displays if d.is_usb and d.has_monitor and not d.attached), None)

    @property
    def drivers_ok(self) -> bool:
        return (self.display_interface is None or self.display_interface.ok) and len(self.virtual_outputs) > 0 and all(
            v.ok for v in self.virtual_outputs
        )

    @property
    def health(self) -> Health:
        if not self.usb_present:
            return Health.UNPLUGGED
        if self.usb_display is not None:
            return Health.WORKING
        if not self.usb_root.ok or not self.drivers_ok:  # type: ignore[union-attr]
            return Health.DRIVER_PROBLEM
        if not self.app_running:
            return Health.APP_STOPPED
        if self.usb_display_detached is not None:
            return Health.DISPLAY_OFF
        return Health.NO_PICTURE

    @staticmethod
    def describe(h: Health) -> tuple[str, str, Tone]:
        return {
            Health.WORKING: ("USB monitor is working", "", Tone.GOOD),
            Health.NO_PICTURE: (
                "Adapter connected, but no picture",
                "The USB adapter is plugged in and WinUsbDisplay is running, but Windows has no monitor on it.",
                Tone.WARN,
            ),
            Health.DISPLAY_OFF: (
                "USB monitor is switched off in Windows",
                "Windows sees the USB monitor but it isn't part of the desktop. Click \u201cExtend desktop\u201d.",
                Tone.WARN,
            ),
            Health.APP_STOPPED: (
                "WinUsbDisplay isn't running",
                "The vendor app that sends the picture to the adapter isn't running.",
                Tone.BAD,
            ),
            Health.DRIVER_PROBLEM: (
                "Adapter driver problem",
                "Windows reports a problem with one of the adapter's drivers (see Status below).",
                Tone.BAD,
            ),
            Health.UNPLUGGED: (
                "USB adapter not detected",
                "Plug the USB display adapter in, or try a different USB port or cable.",
                Tone.NEUTRAL,
            ),
        }.get(h, ("Checking\u2026", "", Tone.NEUTRAL))

    @staticmethod
    def is_auto_fixable(h: Health) -> bool:
        return h in (Health.NO_PICTURE, Health.APP_STOPPED, Health.DRIVER_PROBLEM)


def _monitor_name(m: nat.DISPLAY_DEVICEW) -> str:
    path = m.DeviceID or ""
    friendly = None
    if path.startswith("\\\\?\\"):
        p = path[4:]
        brace = p.find("#{")
        if brace > 0:
            p = p[:brace]
        dev = nat.describe_device(p.replace("#", "\\"))
        friendly = dev.name if dev else None
    if friendly:
        mm = re.search(r"\(([^()]+)\)\s*$", friendly)
        if mm:
            return mm.group(1)
        if not friendly.lower().startswith("generic"):
            return friendly
    return m.DeviceString.strip() or "Monitor"


def _enumerate_displays(virtual_prefix: str) -> list[DisplayInfo]:
    out: list[DisplayInfo] = []
    for i in range(256):
        a = nat.DISPLAY_DEVICEW()
        a.cb = ctypes.sizeof(nat.DISPLAY_DEVICEW)
        if not nat.user32.EnumDisplayDevicesW(None, i, ctypes.byref(a), 0):
            break

        attached = (a.StateFlags & nat.DISPLAY_DEVICE_ATTACHED_TO_DESKTOP) != 0
        primary = (a.StateFlags & nat.DISPLAY_DEVICE_PRIMARY_DEVICE) != 0
        is_usb = (a.DeviceID or "").upper().startswith(virtual_prefix)

        m = nat.DISPLAY_DEVICEW()
        m.cb = ctypes.sizeof(nat.DISPLAY_DEVICEW)
        has_monitor = bool(nat.user32.EnumDisplayDevicesW(a.DeviceName, 0, ctypes.byref(m), nat.EDD_GET_DEVICE_INTERFACE_NAME))

        if not attached and not (is_usb and has_monitor):
            continue

        x = y = w = h = hz = 0
        if attached:
            dm = nat.DEVMODEW()
            dm.dmSize = ctypes.sizeof(nat.DEVMODEW)
            if nat.user32.EnumDisplaySettingsW(a.DeviceName, nat.ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
                x = int(dm.dmPositionX)
                y = int(dm.dmPositionY)
                w = int(dm.dmPelsWidth)
                h = int(dm.dmPelsHeight)
                hz = int(dm.dmDisplayFrequency)

        out.append(
            DisplayInfo(
                device_name=a.DeviceName,
                adapter=a.DeviceString,
                adapter_id=a.DeviceID or "",
                monitor=_monitor_name(m) if has_monitor else "(no monitor)",
                has_monitor=has_monitor,
                attached=attached,
                primary=primary,
                x=x,
                y=y,
                width=w,
                height=h,
                hz=hz,
                is_usb=is_usb,
            )
        )
    return out


def take_snapshot(s: AppSettings) -> Snapshot:
    snap = Snapshot()
    hw = s.UsbHardwareId.upper()
    vprefix = s.VirtualDisplayPrefix.upper()

    for dev_id in nat.present_device_ids():
        u = dev_id.upper()
        if u.startswith("USB\\") and hw in u:
            d = nat.describe_device(dev_id)
            if d is None:
                continue
            if "&MI_" in u:
                snap.usb_interfaces.append(d)
            else:
                snap.usb_root = d
        elif u.startswith(vprefix):
            d = nat.describe_device(dev_id)
            if d is not None:
                snap.virtual_outputs.append(d)
        elif u.startswith("ROOT\\SYSTEM\\"):
            d = nat.describe_device(dev_id)
            if d is not None and "indirectdisplaybus" in d.name.lower():
                snap.virtual_bus = d

    snap.virtual_outputs.sort(key=lambda d: d.instance_id.lower())
    if snap.usb_root is None and snap.usb_interfaces:
        snap.usb_root = snap.usb_interfaces[0]

    snap.display_interface = (
        next((d for d in snap.usb_interfaces if "display" in d.name.lower()), None)
        or next((d for d in snap.usb_interfaces if "&MI_03" in d.instance_id.upper()), None)
        or (snap.usb_root if not snap.usb_interfaces else None)
    )

    proc_name = os.path.basename(s.VendorAppPath)
    snap.app_processes.extend(nat.find_processes_by_exe(proc_name))
    snap.displays.extend(_enumerate_displays(vprefix))
    return snap


def build_report(s: AppSettings) -> str:
    snap = take_snapshot(s)
    title, _, _ = Snapshot.describe(snap.health)
    lines = [
        f"USB Display Manager report  {snap.taken:%Y-%m-%d %H:%M:%S}  admin={nat.is_admin()}",
        f"Health: {snap.health.value} - {title}",
        f"USB root: {snap.usb_root.instance_id if snap.usb_root else '(none)'} "
        f"{snap.usb_root.name if snap.usb_root else ''} {snap.usb_root.state_text if snap.usb_root else ''}",
    ]
    for i in snap.usb_interfaces:
        lines.append(f"  iface: {i.instance_id} | {i.name} | {i.state_text}")
    lines.append(f"Display interface: {snap.display_interface.instance_id if snap.display_interface else '(none)'}")
    lines.append(
        f"Virtual bus: {snap.virtual_bus.instance_id if snap.virtual_bus else '(none)'} "
        f"{snap.virtual_bus.state_text if snap.virtual_bus else ''}"
    )
    for v in snap.virtual_outputs:
        lines.append(f"  vout: {v.instance_id} | {v.name} | {v.state_text}")
    for pid, started in snap.app_processes:
        lines.append(f"App PID {pid} started {started}")
    for x in snap.displays:
        lines.append(
            f"Display {x.short_name} | {x.monitor} | {x.adapter} | {x.mode} | pos {x.position} | "
            f"attached={x.attached} primary={x.primary} usb={x.is_usb}"
        )
    watcher = VendorLogWatcher()
    for e in watcher.poll(s.VendorLogFolder):
        lines.append(f"Event {e.time:%m-%d %H:%M:%S} {e.tone.name} {e.text}")
    return "\n".join(lines) + "\n"
