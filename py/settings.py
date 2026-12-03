from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))


@dataclass
class AppSettings:
    """Persistent settings compatible with the original C# settings.json."""

    UsbHardwareId: str = "VID_345F&PID_9132"
    VirtualDisplayPrefix: str = r"MS\IDDBUS"
    VendorAppPath: str = r"C:\Program Files\Win USB Display\WinUsbDisplay.exe"
    VendorLogFolder: str = ""
    AutoReconnect: bool = True
    KeepInTray: bool = True
    Notifications: bool = True
    RefreshSeconds: int = 4
    GraceSeconds: int = 10

    def __post_init__(self) -> None:
        if not self.VendorLogFolder:
            self.VendorLogFolder = str(_appdata() / "WinUsbDisplay")

    @classmethod
    def file_path(cls) -> Path:
        return _appdata() / "UsbDisplayManager" / "settings.json"

    @classmethod
    def load(cls) -> AppSettings:
        path = cls.file_path()
        try:
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    valid = {f for f in cls.__dataclass_fields__}
                    filtered = {k: v for k, v in raw.items() if k in valid}
                    return cls(**filtered)
        except Exception:
            pass
        return cls()

    def save(self) -> None:
        path = self.file_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        except Exception:
            pass
