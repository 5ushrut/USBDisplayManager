from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from py import device_probe as probe  # noqa: E402
from py import native_win as nat  # noqa: E402
from py.settings import AppSettings  # noqa: E402

MUTEX_NAME = r"Local\UsbDisplayManager.SingleInstance"
SHOW_EVENT_NAME = r"Local\UsbDisplayManager.Show"


def _arg_value(args: list[str], name: str) -> str | None:
    try:
        idx = args.index(name)
        return args[idx + 1] if idx + 1 < len(args) else None
    except ValueError:
        return None


def main(argv: list[str]) -> int:
    report_path = _arg_value(argv, "--report")
    if report_path is not None:
        Path(report_path).write_text(probe.build_report(AppSettings.load()), encoding="utf-8")
        return 0

    start_hidden = "--tray" in argv
    after_elevate = "--after-elevate" in argv
    no_elevate = "--no-elevate" in argv

    script_path = str(Path(__file__).resolve())
    if not nat.is_admin() and not no_elevate and not after_elevate:
        if nat.relaunch_elevated(script_path, argv):
            return 0

    mutex = nat.kernel32.CreateMutexW(None, True, MUTEX_NAME)
    last_err = ctypes.get_last_error()
    if not mutex:
        return 0  # An elevated instance may already own the mutex.

    owned = last_err != nat.ERROR_ALREADY_EXISTS
    if not owned and after_elevate:
        wait_rc = nat.kernel32.WaitForSingleObject(mutex, 10000)
        owned = wait_rc in (0, 0x80)  # WAIT_OBJECT_0 or WAIT_ABANDONED

    show_event = nat.kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    if not owned:
        if show_event:
            nat.kernel32.SetEvent(show_event)
        return 0

    nat.enable_dpi_awareness()

    from py.ui import MainApp

    icon_path = str(ROOT_DIR / "py" / "app.ico")
    if not os.path.isfile(icon_path):
        icon_path = str(ROOT_DIR / "src" / "app.ico")
    app = MainApp(AppSettings.load(), script_path=script_path, start_hidden=start_hidden, icon_path=icon_path)

    if show_event:
        def _listen() -> None:
            while True:
                nat.kernel32.WaitForSingleObject(show_event, 0xFFFFFFFF)
                try:
                    app.root.after(0, app.show_from_tray)
                except Exception:
                    return

        threading.Thread(target=_listen, daemon=True, name="show-listener").start()

    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
