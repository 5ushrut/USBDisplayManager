from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .device_probe import Tone


@dataclass(frozen=True)
class AdapterEvent:
    time: datetime.datetime
    text: str
    tone: Tone


class VendorLogWatcher:
    """Tails WinUsbDisplay's log files (%APPDATA%\\WinUsbDisplay\\*.log)."""

    _LINE_RE = re.compile(r"^\[\s*\d+/\s*\d+\]\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}):\d+\s+!\s?(.*)$")

    def __init__(self) -> None:
        from .device_probe import Tone

        self._rules: list[tuple[re.Pattern[str], str, Tone]] = [
            (re.compile("WinUsbDisplay Start"), "WinUsbDisplay started", Tone.NEUTRAL),
            (re.compile("usb plug-in"), "Adapter connected on USB", Tone.GOOD),
            (re.compile("usb plug-out"), "Adapter dropped off USB", Tone.BAD),
            (re.compile("hpd detect failed"), "HDMI hot-plug check failed", Tone.WARN),
            (re.compile(r"^Display \d+ added"), "Adapter output started", Tone.GOOD),
            (re.compile("display device terminated"), "Adapter output stopped", Tone.BAD),
            (re.compile("set_power_on failed"), "Adapter power-on failed", Tone.WARN),
            (re.compile("DuplicateOutput failed"), "Screen capture failed", Tone.WARN),
        ]
        self._file: str | None = None
        self._pos: int = 0
        self._initialized: bool = False
        self._last_by_text: dict[str, datetime.datetime] = {}
        self.last_event: AdapterEvent | None = None

    def poll(self, folder: str) -> list[AdapterEvent]:
        result: list[AdapterEvent] = []
        p = Path(folder)
        try:
            if not p.is_dir():
                return result
        except OSError:
            return result

        files = sorted((f for f in p.glob("*.log") if f.is_file()), key=lambda f: f.name.lower())
        if not files:
            return result
        newest = files[-1]

        if not self._initialized:
            self._initialized = True
            for f in files[max(0, len(files) - 2) :]:
                length = self._safe_len(f)
                evs, end = self._read(f, max(0, length - 256 * 1024))
                result.extend(evs)
                if f == newest:
                    self._pos = end
            self._file = str(newest)
            if len(result) > 15:
                result = result[-15:]
        else:
            if self._file is None or self._file.lower() != str(newest).lower():
                self._file = str(newest)
                self._pos = 0
            length = self._safe_len(newest)
            if length < self._pos:
                self._pos = 0
            if length > self._pos:
                evs, end = self._read(newest, self._pos)
                result.extend(evs)
                self._pos = end

        if result:
            self.last_event = result[-1]
        return result

    @staticmethod
    def _safe_len(f: Path) -> int:
        try:
            return f.stat().st_size
        except OSError:
            return 0

    def _read(self, path: Path, start: int) -> tuple[list[AdapterEvent], int]:
        events: list[AdapterEvent] = []
        end_pos = start
        try:
            with path.open("rb") as fs:
                fs.seek(0, 2)
                total = fs.tell()
                if start > total:
                    start = 0
                fs.seek(0)
                bom = fs.read(2)
                utf16 = len(bom) == 2 and bom[0] == 0xFF and bom[1] == 0xFE
                if utf16:
                    if start < 2:
                        start = 2
                    start &= ~1
                fs.seek(start)
                data = fs.read()
        except OSError:
            return events, end_pos

        if utf16:
            end = -1
            even_len = len(data) & ~1
            for i in range(even_len - 2, -1, -2):
                if data[i] == 0x0A and data[i + 1] == 0x00:
                    end = i + 2
                    break
        else:
            nl = data.rfind(b"\n")
            end = nl + 1 if nl >= 0 else -1

        if end < 0:
            return events, end_pos
        end_pos = start + end

        text = data[:end].decode("utf-16-le" if utf16 else "latin-1", errors="ignore")
        lines = text.split("\n")
        file_start = 2 if utf16 else 0
        first = 1 if start > file_start else 0

        for line in lines[first:]:
            m = self._LINE_RE.match(line.rstrip("\r"))
            if not m:
                continue
            msg = m.group(2)
            for rule_re, label, tone in self._rules:
                if not rule_re.search(msg):
                    continue
                try:
                    t = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    t = datetime.datetime.now()
                prev = self._last_by_text.get(label)
                if prev is not None and abs((t - prev).total_seconds()) < 10:
                    self._last_by_text[label] = t
                    break
                self._last_by_text[label] = t
                events.append(AdapterEvent(t, label, tone))
                break
        return events, end_pos
