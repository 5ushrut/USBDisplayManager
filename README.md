# USB Display Manager

A Windows system-tray utility and watchdog for **Win USB Display** adapters (MacroSilicon MS9132, USB ID `345F:9132`).
It runs alongside `WinUsbDisplay.exe` to monitor the USB adapter, virtual display outputs (`MS Idd Device`), and Windows display attachment, and automatically recovers the USB monitor when the signal drops.

## Features

* **Live health status**: Green when working, orange when plugged in without an active picture or unattached in Windows, red on driver/app issues, grey when unplugged.
* **Reconnect monitor**: Restarts `WinUsbDisplay.exe`, extends the desktop if needed, and falls back to a full USB + virtual display driver reset via `pnputil`.
* **Auto-reconnect watchdog**: Detects drops automatically (10 s grace period) with backoff retries (`30 s`, `1 min`, `2 min`, `5 min`).
* **Manual controls**: `Refresh`, `Restart WinUsbDisplay`, `Hard reset adapter`, and `Extend desktop` (`DisplaySwitch.exe /extend`).
* **System tray & startup**: Minimizes to the tray on close and can register a Task Scheduler logon task (`--tray` with highest available privileges).
* **Vendor log tailing**: Streams key events (USB connect/disconnect, HDMI hot-plug failures, output start/stop) from `%APPDATA%\WinUsbDisplay\*.log`.

## Running

Requires **Python 3.10+** on Windows (uses only the Python standard library — no `pip` dependencies):

```powershell
pythonw UsbDisplayManager.pyw
```

Or double-click `UsbDisplayManager.pyw` in Explorer. Windows prompts for administrator rights once so `pnputil` device resets and startup task registration work.

### Command line

* `--tray`: start minimized to the system tray
* `--no-elevate`: run without requesting administrator privileges (monitoring/app restart only)
* `--report <file>`: write a plain-text diagnostic snapshot and exit

## Settings

`%APPDATA%\UsbDisplayManager\settings.json` stores the USB hardware ID (`VID_345F&PID_9132`), virtual display prefix (`MS\IDDBUS`), `WinUsbDisplay.exe` path, refresh interval, and auto-reconnect grace period.
