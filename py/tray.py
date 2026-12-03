from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
from typing import Callable

from . import native_win as nat

_ID_OPEN = 1001
_ID_RECONNECT = 1002
_ID_RESTART_APP = 1003
_ID_HARD_RESET = 1004
_ID_AUTO = 1005
_ID_EXIT = 1006


class TrayHelper:
    """Native Win32 tray icon, balloon tips, and WM_DEVICECHANGE/WM_DISPLAYCHANGE listener."""

    def __init__(
        self,
        icon_path: str,
        on_open: Callable[[], None],
        on_reconnect: Callable[[], None],
        on_restart_app: Callable[[], None],
        on_hard_reset: Callable[[], None],
        on_toggle_auto: Callable[[], None],
        on_exit: Callable[[], None],
        on_hw_change: Callable[[], None],
    ) -> None:
        self._icon_path = icon_path
        self._on_open = on_open
        self._on_reconnect = on_reconnect
        self._on_restart_app = on_restart_app
        self._on_hard_reset = on_hard_reset
        self._on_toggle_auto = on_toggle_auto
        self._on_exit = on_exit
        self._on_hw_change = on_hw_change

        self._hwnd: int = 0
        self._hicon: int = 0
        self._ready = threading.Event()
        self._auto_checked = True
        self._busy = False
        self._visible = False
        self._tip = "USB Display Manager"
        self._lock = threading.Lock()
        self._wndproc = nat.WNDPROC(self._proc)
        self._thread = threading.Thread(target=self._run, daemon=True, name="win32-tray")

    def start(self, visible: bool = True) -> None:
        self._visible = visible
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def set_state(self, tip: str, auto_checked: bool, busy: bool) -> None:
        with self._lock:
            self._tip = tip[:120]
            self._auto_checked = auto_checked
            self._busy = busy
            hwnd = self._hwnd
        if hwnd and self._visible:
            nid = self._make_nid(hwnd, nat.NIF_TIP)
            nid.szTip = self._tip
            nat.shell32.Shell_NotifyIconW(nat.NIM_MODIFY, ctypes.byref(nid))

    def show_balloon(self, title: str, text: str, icon_type: int = nat.NIIF_INFO) -> None:
        with self._lock:
            hwnd = self._hwnd
        if not hwnd or not self._visible:
            return
        nid = self._make_nid(hwnd, nat.NIF_INFO)
        nid.szInfoTitle = title[:63]
        nid.szInfo = (text or title)[:255]
        nid.dwInfoFlags = icon_type
        nat.shell32.Shell_NotifyIconW(nat.NIM_MODIFY, ctypes.byref(nid))

    def stop(self) -> None:
        with self._lock:
            hwnd = self._hwnd
        if hwnd:
            nat.user32.PostMessageW(hwnd, nat.WM_DESTROY, 0, 0)

    def _make_nid(self, hwnd: int, flags: int) -> nat.NOTIFYICONDATAW:
        nid = nat.NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(nat.NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = nat.WM_TRAYICON
        nid.hIcon = self._hicon
        return nid

    def _run(self) -> None:
        hinst = nat.kernel32.GetModuleHandleW(None)
        if os.path.isfile(self._icon_path):
            self._hicon = nat.user32.LoadImageW(
                None,
                self._icon_path,
                nat.IMAGE_ICON,
                0,
                0,
                nat.LR_LOADFROMFILE | nat.LR_DEFAULTSIZE,
            )

        cls_name = f"UsbDisplayManagerTray_{os.getpid()}"
        wc = nat.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(nat.WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        nat.user32.RegisterClassExW(ctypes.byref(wc))

        self._hwnd = nat.user32.CreateWindowExW(
            0, cls_name, "UsbDisplayManagerTray", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if self._hwnd and self._visible:
            nid = self._make_nid(self._hwnd, nat.NIF_MESSAGE | nat.NIF_ICON | nat.NIF_TIP)
            nid.szTip = self._tip
            nat.shell32.Shell_NotifyIconW(nat.NIM_ADD, ctypes.byref(nid))

        self._ready.set()

        msg = nat.MSG()
        while nat.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            nat.user32.TranslateMessage(ctypes.byref(msg))
            nat.user32.DispatchMessageW(ctypes.byref(msg))

    def _show_menu(self, hwnd: int) -> None:
        menu = nat.user32.CreatePopupMenu()
        if not menu:
            return
        try:
            with self._lock:
                busy = self._busy
                auto_checked = self._auto_checked

            action_flags = nat.MF_STRING | (nat.MF_GRAYED if busy else nat.MF_ENABLED)
            nat.user32.AppendMenuW(menu, nat.MF_STRING, _ID_OPEN, "Open USB Display Manager")
            nat.user32.AppendMenuW(menu, action_flags, _ID_RECONNECT, "Reconnect monitor")
            nat.user32.AppendMenuW(menu, action_flags, _ID_RESTART_APP, "Restart WinUsbDisplay")
            nat.user32.AppendMenuW(menu, action_flags, _ID_HARD_RESET, "Hard reset adapter")
            nat.user32.AppendMenuW(menu, nat.MF_SEPARATOR, 0, None)
            auto_flags = nat.MF_STRING | (nat.MF_CHECKED if auto_checked else nat.MF_UNCHECKED)
            nat.user32.AppendMenuW(menu, auto_flags, _ID_AUTO, "Auto-reconnect")
            nat.user32.AppendMenuW(menu, nat.MF_SEPARATOR, 0, None)
            nat.user32.AppendMenuW(menu, nat.MF_STRING, _ID_EXIT, "Exit")

            pt = nat.POINT()
            nat.user32.GetCursorPos(ctypes.byref(pt))
            nat.user32.SetForegroundWindow(hwnd)
            cmd = nat.user32.TrackPopupMenu(
                menu, nat.TPM_RETURNCMD | nat.TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None
            )
            if cmd == _ID_OPEN:
                self._on_open()
            elif cmd == _ID_RECONNECT:
                self._on_reconnect()
            elif cmd == _ID_RESTART_APP:
                self._on_restart_app()
            elif cmd == _ID_HARD_RESET:
                self._on_hard_reset()
            elif cmd == _ID_AUTO:
                self._on_toggle_auto()
            elif cmd == _ID_EXIT:
                self._on_exit()
        finally:
            nat.user32.DestroyMenu(menu)

    def _proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg in (nat.WM_DEVICECHANGE, nat.WM_DISPLAYCHANGE):
            self._on_hw_change()
        elif msg == nat.WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev == nat.WM_LBUTTONUP:
                self._on_open()
            elif ev in (nat.WM_RBUTTONUP, nat.WM_CONTEXTMENU):
                self._show_menu(hwnd)
            return 0
        elif msg == nat.WM_DESTROY:
            if self._visible:
                nid = self._make_nid(hwnd, 0)
                nat.shell32.Shell_NotifyIconW(nat.NIM_DELETE, ctypes.byref(nid))
            if self._hicon:
                nat.user32.DestroyIcon(self._hicon)
                self._hicon = 0
            nat.user32.PostQuitMessage(0)
            return 0
        return nat.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
