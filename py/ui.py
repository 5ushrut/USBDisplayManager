from __future__ import annotations

import datetime
import os
import subprocess
import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable

from . import device_probe as probe
from . import native_win as nat
from .device_probe import Health, Snapshot, Tone
from .fixer import Fixer, Startup
from .settings import AppSettings
from .tray import TrayHelper
from .vendor_log_watcher import AdapterEvent, VendorLogWatcher

TONE_COLORS = {
    Tone.GOOD: "#1E8E3E",
    Tone.WARN: "#C26A00",
    Tone.BAD: "#C5221F",
    Tone.NEUTRAL: "#5F6368",
    Tone.BUSY: "#1A63D8",
}

DOT_COLORS = {
    Tone.GOOD: "#1E8E3E",
    Tone.WARN: "#C26A00",
    Tone.BAD: "#C5221F",
    Tone.NEUTRAL: "#9AA0A6",
    Tone.BUSY: "#1A63D8",
}

AUTO_BACKOFF_SECONDS = [30, 60, 120, 300]


def _make_dot_image(color: str, size: int = 14) -> tk.PhotoImage:
    img = tk.PhotoImage(width=size, height=size)
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    r = size * 0.32
    for y in range(size):
        for x in range(size):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                img.put(color, (x, y))
    return img


class MainApp:
    def __init__(self, settings: AppSettings, script_path: str, start_hidden: bool, icon_path: str) -> None:
        self._s = settings
        self._script_path = script_path
        self._icon_path = icon_path
        self._is_admin = nat.is_admin()

        self._vendor_log = VendorLogWatcher()
        self._fixer = Fixer(settings, lambda msg, tone: self._on_ui(lambda: self._on_fix_log(msg, tone)))

        self._exiting = False
        self._busy = False
        self._refreshing = False
        self._refresh_queued = False
        self._tray_hint_shown = False
        self._startup_loading = False
        self._busy_title = ""
        self._busy_step = ""

        self._snap: Snapshot | None = None
        self._last_health = Health.UNKNOWN
        self._problem_since: datetime.datetime | None = None
        self._auto_attempts = 0
        self._next_auto_at = datetime.datetime.min
        self._auto_gave_up = False
        self._debounce_id: str | None = None

        self.root = tk.Tk()
        self.root.title("USB Display Manager")
        self.root.geometry("940x800")
        self.root.minsize(780, 620)
        if os.path.isfile(icon_path):
            try:
                self.root.iconbitmap(icon_path)
            except Exception:
                pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_button)

        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure("Treeview", rowheight=24, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI Semibold", 9))
        style.configure("TButton", padding=(10, 5), font=("Segoe UI", 9))
        style.configure("TCheckbutton", font=("Segoe UI", 9))
        style.configure("TLabelframe.Label", font=("Segoe UI Semibold", 9))

        self._dots = {tone: _make_dot_image(col) for tone, col in DOT_COLORS.items()}

        self._build_layout()

        self._tray = TrayHelper(
            icon_path=icon_path,
            on_open=lambda: self._on_ui(self.show_from_tray),
            on_reconnect=lambda: self._on_ui(lambda: self._manual("Reconnecting the USB monitor", self._fixer.smart_reconnect)),
            on_restart_app=lambda: self._on_ui(lambda: self._manual("Restarting WinUsbDisplay", self._fixer.restart_app)),
            on_hard_reset=lambda: self._on_ui(lambda: self._manual("Resetting the USB adapter", self._fixer.hard_reset)),
            on_toggle_auto=lambda: self._on_ui(self._toggle_auto_from_tray),
            on_exit=lambda: self._on_ui(self.exit_app),
            on_hw_change=lambda: self._on_ui(self._schedule_debounce),
        )
        self._tray.start(visible=True)

        if start_hidden:
            self.root.withdraw()

        if not self._is_admin:
            self._add_activity("App", "Running without administrator rights. Status works; the USB reset doesn't.", Tone.WARN)

        self._refresh_now()
        self._schedule_timer()

        if self._is_admin:
            threading.Thread(target=self._load_startup_state, daemon=True).start()

    def _build_layout(self) -> None:
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # Banner
        self._banner = tk.Frame(container, bg=TONE_COLORS[Tone.NEUTRAL], padx=18, pady=14)
        self._banner.pack(fill=tk.X, pady=(0, 10))

        self._title_lbl = tk.Label(
            self._banner,
            text="Checking\u2026",
            font=("Segoe UI Semibold", 16),
            fg="white",
            bg=TONE_COLORS[Tone.NEUTRAL],
            anchor="w",
            justify=tk.LEFT,
        )
        self._title_lbl.pack(fill=tk.X)

        self._sub_lbl = tk.Label(
            self._banner,
            text="Looking for the USB display adapter.",
            font=("Segoe UI", 9),
            fg="white",
            bg=TONE_COLORS[Tone.NEUTRAL],
            anchor="w",
            justify=tk.LEFT,
            wraplength=880,
        )
        self._sub_lbl.pack(fill=tk.X, pady=(4, 0))

        # Action buttons
        btn_row = ttk.Frame(container)
        btn_row.pack(fill=tk.X, pady=(0, 6))

        self._btn_reconnect = tk.Button(
            btn_row,
            text="Reconnect monitor",
            font=("Segoe UI Semibold", 9),
            bg="#1A63D8",
            fg="white",
            activebackground="#1553B8",
            activeforeground="white",
            relief=tk.FLAT,
            padx=12,
            pady=5,
            cursor="hand2",
            command=lambda: self._manual("Reconnecting the USB monitor", self._fixer.smart_reconnect),
        )
        self._btn_reconnect.pack(side=tk.LEFT, padx=(0, 8), pady=2)

        self._btn_refresh = ttk.Button(btn_row, text="Refresh", command=self._on_refresh_click)
        self._btn_refresh.pack(side=tk.LEFT, padx=(0, 8), pady=2)

        self._btn_restart = ttk.Button(
            btn_row,
            text="Restart WinUsbDisplay",
            command=lambda: self._manual("Restarting WinUsbDisplay", self._fixer.restart_app),
        )
        self._btn_restart.pack(side=tk.LEFT, padx=(0, 8), pady=2)

        self._btn_reset = ttk.Button(
            btn_row,
            text="Hard reset adapter",
            command=lambda: self._manual("Resetting the USB adapter", self._fixer.hard_reset),
        )
        self._btn_reset.pack(side=tk.LEFT, padx=(0, 8), pady=2)

        self._btn_extend = ttk.Button(
            btn_row,
            text="Extend desktop",
            command=lambda: self._manual("Extending the desktop", self._fixer.extend_desktop),
        )
        self._btn_extend.pack(side=tk.LEFT, padx=(0, 8), pady=2)

        ttk.Button(btn_row, text="Display settings", command=lambda: self._shell("ms-settings:display")).pack(
            side=tk.LEFT, padx=(0, 8), pady=2
        )
        ttk.Button(btn_row, text="Adapter logs", command=lambda: self._shell(self._s.VendorLogFolder)).pack(
            side=tk.LEFT, padx=(0, 8), pady=2
        )

        if not self._is_admin:
            ttk.Button(btn_row, text="Run as administrator", command=self._elevate_now).pack(
                side=tk.LEFT, padx=(0, 8), pady=2
            )

        # Options
        opt_row = ttk.Frame(container)
        opt_row.pack(fill=tk.X, pady=(0, 8))

        self._var_auto = tk.BooleanVar(value=self._s.AutoReconnect)
        self._var_tray = tk.BooleanVar(value=self._s.KeepInTray)
        self._var_startup = tk.BooleanVar(value=False)

        ttk.Checkbutton(
            opt_row,
            text="Auto-reconnect when the picture drops",
            variable=self._var_auto,
            command=self._on_auto_changed,
        ).pack(side=tk.LEFT, padx=(0, 20))

        ttk.Checkbutton(
            opt_row,
            text="Keep running in the tray when closed",
            variable=self._var_tray,
            command=self._on_tray_changed,
        ).pack(side=tk.LEFT, padx=(0, 20))

        self._chk_startup = ttk.Checkbutton(
            opt_row,
            text="Start with Windows",
            variable=self._var_startup,
            command=self._on_startup_changed,
            state=tk.DISABLED,
        )
        self._chk_startup.pack(side=tk.LEFT)

        # Lists
        self._lv_parts = self._make_tree(
            container,
            "Status",
            [("Part", 210, False), ("State", 180, False), ("Details", 480, True)],
            height=6,
            expand=False,
        )
        self._lv_displays = self._make_tree(
            container,
            "Displays Windows is using",
            [
                ("Display", 95, False),
                ("Monitor", 160, False),
                ("Adapter", 190, False),
                ("Mode", 160, False),
                ("Position", 95, False),
                ("Role", 170, True),
            ],
            height=4,
            expand=True,
        )
        self._lv_activity = self._make_tree(
            container,
            "Activity",
            [("Time", 95, False), ("From", 80, False), ("What happened", 690, True)],
            height=7,
            expand=True,
        )

    @staticmethod
    def _make_tree(
        parent: ttk.Frame,
        title: str,
        cols: list[tuple[str, int, bool]],
        height: int,
        expand: bool,
    ) -> ttk.Treeview:
        grp = ttk.LabelFrame(parent, text=title, padding=6)
        grp.pack(fill=tk.BOTH, expand=expand, pady=(0, 8))

        tv = ttk.Treeview(grp, columns=[c[0] for c in cols], show="tree headings", height=height, selectmode="browse")
        tv.column("#0", width=26, minwidth=26, stretch=False, anchor=tk.CENTER)
        tv.heading("#0", text="")
        for name, width, stretch in cols:
            tv.heading(name, text=name, anchor=tk.W)
            tv.column(name, width=width, minwidth=60, stretch=stretch, anchor=tk.W)

        sb = ttk.Scrollbar(grp, orient=tk.VERTICAL, command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        return tv

    # ---- Lifecycle & Events ----

    def run(self) -> None:
        self.root.mainloop()

    def _on_ui(self, fn: Callable[[], None]) -> None:
        if self._exiting:
            return
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def _schedule_timer(self) -> None:
        if self._exiting:
            return
        interval_ms = max(2, int(self._s.RefreshSeconds)) * 1000
        self.root.after(interval_ms, self._on_timer)

    def _on_timer(self) -> None:
        if self._exiting:
            return
        self._refresh_now()
        self._schedule_timer()

    def _schedule_debounce(self) -> None:
        if self._debounce_id is not None:
            try:
                self.root.after_cancel(self._debounce_id)
            except Exception:
                pass
        self._debounce_id = self.root.after(900, self._on_debounced)

    def _on_debounced(self) -> None:
        self._debounce_id = None
        self._refresh_now()

    def show_from_tray(self) -> None:
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()
        self._refresh_now()

    def _on_close_button(self) -> None:
        if not self._exiting and self._s.KeepInTray:
            self.root.withdraw()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray.show_balloon(
                    "Still running",
                    "USB Display Manager keeps watching your USB monitor from the tray. Right-click the tray icon to exit.",
                    nat.NIIF_INFO,
                )
            return
        self.exit_app()

    def exit_app(self) -> None:
        self._exiting = True
        self._tray.stop()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def _elevate_now(self) -> None:
        if nat.relaunch_elevated(self._script_path, ["--after-elevate"]):
            self.exit_app()

    def _load_startup_state(self) -> None:
        enabled = Startup.is_enabled()

        def _apply() -> None:
            self._startup_loading = True
            self._var_startup.set(enabled)
            self._startup_loading = False
            self._chk_startup.configure(state=tk.NORMAL)

        self._on_ui(_apply)

    def _on_refresh_click(self) -> None:
        self._add_activity("You", "Refresh", Tone.NEUTRAL)
        self._refresh_now()

    def _on_auto_changed(self) -> None:
        checked = self._var_auto.get()
        self._s.AutoReconnect = checked
        self._s.save()
        self._auto_gave_up = False
        self._auto_attempts = 0
        self._next_auto_at = datetime.datetime.min
        self._add_activity("You", "Auto-reconnect on" if checked else "Auto-reconnect off", Tone.NEUTRAL)
        self._update_banner()
        self._sync_tray()

    def _toggle_auto_from_tray(self) -> None:
        self._var_auto.set(not self._var_auto.get())
        self._on_auto_changed()

    def _on_tray_changed(self) -> None:
        self._s.KeepInTray = self._var_tray.get()
        self._s.save()

    def _on_startup_changed(self) -> None:
        if self._startup_loading:
            return
        want = self._var_startup.get()
        self._chk_startup.configure(state=tk.DISABLED)

        def _worker() -> None:
            ok, msg = Startup.set_enabled(want, self._script_path)

            def _done() -> None:
                if not ok:
                    self._add_activity("App", f"Couldn't change \u201cStart with Windows\u201d: {msg}", Tone.BAD)
                    self._startup_loading = True
                    self._var_startup.set(not want)
                    self._startup_loading = False
                else:
                    self._add_activity(
                        "You",
                        "Will start with Windows (in the tray)" if want else "Won't start with Windows",
                        Tone.NEUTRAL,
                    )
                if self._is_admin:
                    self._chk_startup.configure(state=tk.NORMAL)

            self._on_ui(_done)

        threading.Thread(target=_worker, daemon=True).start()

    # ---- Refresh & Watchdog ----

    def _refresh_now(self) -> None:
        if self._refreshing:
            self._refresh_queued = True
            return
        self._refreshing = True

        def _worker() -> None:
            try:
                snap = probe.take_snapshot(self._s)
                try:
                    events = self._vendor_log.poll(self._s.VendorLogFolder)
                except Exception:
                    events = []
                self._on_ui(lambda: self._finish_refresh(snap, events, None))
            except Exception as ex:
                self._on_ui(lambda: self._finish_refresh(None, [], str(ex)))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_refresh(self, snap: Snapshot | None, events: list[AdapterEvent], err: str | None) -> None:
        self._refreshing = False
        if self._exiting:
            return
        if err is not None:
            self._add_activity("App", f"Status check failed: {err}", Tone.BAD)
        elif snap is not None:
            self._apply(snap, events)

        if self._refresh_queued:
            self._refresh_queued = False
            self._refresh_now()
            return
        self._check_watchdog()

    def _apply(self, s: Snapshot, events: list[AdapterEvent]) -> None:
        prev = self._last_health
        h = s.health
        self._snap = s

        for ev in events:
            self._add_activity("Adapter", ev.text, ev.tone, ev.time)

        if h != prev:
            title, detail, tone = Snapshot.describe(h)
            if prev == Health.UNKNOWN:
                self._add_activity("Status", title, tone)
            else:
                prev_title, _, _ = Snapshot.describe(prev)
                self._add_activity("Status", f"{prev_title} \u2192 {title}", tone)
                if prev == Health.WORKING:
                    tail = " Trying to reconnect automatically." if (self._s.AutoReconnect and Snapshot.is_auto_fixable(h)) else ""
                    self._notify("USB monitor lost", detail + tail, nat.NIIF_WARNING)
                elif h == Health.WORKING:
                    msg = f"{s.usb_display.monitor} \u00b7 {s.usb_display.mode}" if s.usb_display else ""
                    self._notify("USB monitor is back", msg, nat.NIIF_INFO)
            self._last_health = h
            if h in (Health.WORKING, Health.UNPLUGGED):
                self._auto_gave_up = False
                self._auto_attempts = 0
                self._next_auto_at = datetime.datetime.min

        if not Snapshot.is_auto_fixable(h):
            self._problem_since = None
        elif self._problem_since is None:
            self._problem_since = datetime.datetime.now()

        self._update_banner()
        self._update_parts(s)
        self._update_displays(s)
        self._sync_tray()

    def _check_watchdog(self) -> None:
        s = self._snap
        if s is None or self._busy or not self._s.AutoReconnect or self._auto_gave_up:
            return
        h = s.health
        if not Snapshot.is_auto_fixable(h) or self._problem_since is None:
            return
        now = datetime.datetime.now()
        if (now - self._problem_since).total_seconds() < self._s.GraceSeconds:
            return
        if now < self._next_auto_at:
            return

        self._auto_attempts += 1
        self._add_activity("Auto", f"Auto-reconnect, attempt {self._auto_attempts} of {len(AUTO_BACKOFF_SECONDS)}", Tone.BUSY)
        action = self._fixer.start_app if (h == Health.APP_STOPPED and self._auto_attempts == 1) else self._fixer.smart_reconnect
        self._run_repair("Auto-reconnecting", action, on_done=self._after_auto_repair)

    def _after_auto_repair(self, ok: bool) -> None:
        def _check() -> None:
            h = probe.take_snapshot(self._s).health

            def _apply() -> None:
                if ok and h in (Health.WORKING, Health.UNPLUGGED):
                    self._auto_attempts = 0
                elif self._auto_attempts >= len(AUTO_BACKOFF_SECONDS):
                    self._auto_gave_up = True
                    self._add_activity("Auto", "Auto-reconnect paused after several tries. Click \u201cReconnect monitor\u201d to try again.", Tone.BAD)
                    self._notify(
                        "Couldn't bring the USB monitor back",
                        "Check the HDMI cable and that the monitor is on, then click Reconnect monitor.",
                        nat.NIIF_ERROR,
                    )
                else:
                    self._next_auto_at = datetime.datetime.now() + datetime.timedelta(
                        seconds=AUTO_BACKOFF_SECONDS[self._auto_attempts - 1]
                    )
                self._update_banner()

            self._on_ui(_apply)

        threading.Thread(target=_check, daemon=True).start()

    def _manual(self, title: str, action: Callable[[], bool]) -> None:
        self._add_activity("You", title, Tone.NEUTRAL)
        self._auto_gave_up = False
        self._auto_attempts = 0
        self._next_auto_at = datetime.datetime.min
        self._run_repair(title, action)

    def _run_repair(self, title: str, action: Callable[[], bool], on_done: Callable[[bool], None] | None = None) -> None:
        if self._busy:
            return
        self._busy = True
        self._busy_title = title
        self._busy_step = ""
        self._set_buttons_enabled(False)
        self._update_banner()
        self._sync_tray()

        def _worker() -> None:
            ok = False
            try:
                ok = action()
            except Exception as ex:
                self._on_ui(lambda: self._add_activity("Fix", f"{title} failed: {ex}", Tone.BAD))

            def _finish() -> None:
                self._busy = False
                self._set_buttons_enabled(True)
                self._sync_tray()
                self._refresh_now()
                if on_done is not None:
                    on_done(ok)

            self._on_ui(_finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_fix_log(self, msg: str, tone: Tone) -> None:
        self._busy_step = msg
        self._add_activity("Fix", msg, tone)
        self._update_banner()

    def _set_buttons_enabled(self, enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED
        self._btn_reconnect.configure(state=state, bg="#1A63D8" if enabled else "#8FB3EC")
        for b in (self._btn_restart, self._btn_reset, self._btn_extend):
            b.configure(state=state)

    # ---- Rendering ----

    def _update_banner(self) -> None:
        if self._busy:
            title = f"{self._busy_title}\u2026"
            sub = self._busy_step or "Working on it."
            tone = Tone.BUSY
        elif self._snap is None:
            title = "Checking\u2026"
            sub = "Looking for the USB display adapter."
            tone = Tone.NEUTRAL
        else:
            h = self._snap.health
            title, detail, tone = Snapshot.describe(h)
            if h == Health.WORKING and self._snap.usb_display is not None:
                u = self._snap.usb_display
                sub = f"{u.monitor}  \u00b7  {u.mode}  \u00b7  {u.short_name}"
            else:
                sub = detail
            if Snapshot.is_auto_fixable(h):
                sub += "\n" + self._auto_status_text()
            sub += f"   (checked {self._snap.taken:%H:%M:%S})"

        if not self._is_admin:
            sub += "\nNo admin rights: click \u201cRun as administrator\u201d so the USB reset can work."

        col = TONE_COLORS[tone]
        self._banner.configure(bg=col)
        self._title_lbl.configure(text=title, bg=col)
        self._sub_lbl.configure(text=sub, bg=col)

    def _auto_status_text(self) -> str:
        if not self._s.AutoReconnect:
            return "Auto-reconnect is off. Click \u201cReconnect monitor\u201d to fix it."
        if self._auto_gave_up:
            return "Auto-reconnect paused after several tries. Click \u201cReconnect monitor\u201d to try again."
        if self._problem_since is None:
            return "Auto-reconnect is on."
        due = (
            self._problem_since + datetime.timedelta(seconds=self._s.GraceSeconds)
            if self._auto_attempts == 0
            else self._next_auto_at
        )
        secs = int(-(-(due - datetime.datetime.now()).total_seconds() // 1))
        return f"Auto-reconnect in about {secs}s, or click \u201cReconnect monitor\u201d now." if secs > 0 else "Auto-reconnect starting\u2026"

    def _update_parts(self, s: Snapshot) -> None:
        rows: list[tuple[Tone, tuple[str, ...]]] = []
        if s.usb_root is not None:
            u = s.usb_root
            rows.append((Tone.GOOD if u.ok else Tone.BAD, ("USB adapter", "Connected" if u.ok else u.state_text, f"{u.name}  \u00b7  {u.instance_id}")))
        else:
            rows.append((Tone.BAD, ("USB adapter", "Not detected", f"Nothing on USB matching {self._s.UsbHardwareId}")))

        if s.display_interface is not None:
            di = s.display_interface
            rows.append((Tone.GOOD if di.ok else Tone.BAD, ("USB display driver", "Running" if di.ok else di.state_text, f"{di.name}  \u00b7  {di.instance_id}")))
        else:
            rows.append((
                Tone.BAD if s.usb_present else Tone.NEUTRAL,
                ("USB display driver", "Missing" if s.usb_present else "\u2014", "The adapter's display interface didn't load" if s.usb_present else "Waiting for the adapter"),
            ))

        if s.virtual_outputs:
            ok = sum(1 for v in s.virtual_outputs if v.ok)
            all_ok = ok == len(s.virtual_outputs)
            rows.append((
                Tone.GOOD if all_ok else Tone.BAD,
                (
                    "Virtual display driver",
                    "Ready" if all_ok else f"{len(s.virtual_outputs) - ok} output(s) have a problem",
                    f"{ok} of {len(s.virtual_outputs)} outputs OK  \u00b7  {s.virtual_bus.name if s.virtual_bus else 'bus not found'}",
                ),
            ))
        else:
            rows.append((Tone.BAD, ("Virtual display driver", "Not installed", "Reinstall Win USB Display to get the virtual display driver back")))

        if len(s.app_processes) == 1:
            pid, started = s.app_processes[0]
            tail = f"  \u00b7  since {started:%d %b %H:%M:%S}" if started else ""
            rows.append((Tone.GOOD, ("WinUsbDisplay app", "Running", f"PID {pid}{tail}")))
        elif len(s.app_processes) > 1:
            rows.append((Tone.WARN, ("WinUsbDisplay app", f"Running {len(s.app_processes)} times", "More than one copy is open. Restart WinUsbDisplay to fix it.")))
        else:
            rows.append((Tone.BAD, ("WinUsbDisplay app", "Not running", self._s.VendorAppPath)))

        if s.usb_display is not None:
            ud = s.usb_display
            rows.append((Tone.GOOD, ("Picture on the USB monitor", "Showing", f"{ud.monitor}  \u00b7  {ud.mode}  \u00b7  at {ud.position}  \u00b7  {ud.short_name}")))
        elif s.usb_display_detached is not None:
            dd = s.usb_display_detached
            rows.append((Tone.WARN, ("Picture on the USB monitor", "Not in desktop", f"{dd.monitor} is detected but turned off in Display settings")))
        else:
            rows.append((Tone.WARN if s.usb_present else Tone.NEUTRAL, ("Picture on the USB monitor", "No monitor", "Windows has no monitor on the adapter's virtual display")))

        if self._vendor_log.last_event is not None:
            ev = self._vendor_log.last_event
            rows.append((ev.tone, ("Last adapter event", ev.text, f"{ev.time:%d %b %H:%M:%S}  (from WinUsbDisplay's log)")))

        self._set_rows(self._lv_parts, rows)

    def _update_displays(self, s: Snapshot) -> None:
        rows: list[tuple[Tone, tuple[str, ...]]] = []
        ordered = sorted(s.displays, key=lambda d: (0 if d.is_usb else 1, d.x))
        for d in ordered:
            role: list[str] = []
            if d.is_usb:
                role.append("USB monitor" if d.attached else "USB monitor (not in desktop)")
            if d.primary:
                role.append("Main display")
            tone = (Tone.GOOD if d.attached else Tone.WARN) if d.is_usb else Tone.NEUTRAL
            rows.append((tone, (d.short_name, d.monitor, d.adapter, d.mode, d.position, ", ".join(role))))
        if s.usb_display is None and s.usb_display_detached is None:
            rows.insert(0, (Tone.WARN if s.usb_present else Tone.NEUTRAL, ("\u2014", "USB monitor", "MS Idd Device", "\u2014", "\u2014", "Not showing")))
        self._set_rows(self._lv_displays, rows)

    def _set_rows(self, tv: ttk.Treeview, rows: list[tuple[Tone, tuple[str, ...]]]) -> None:
        children = list(tv.get_children())
        for item in children[len(rows) :]:
            tv.delete(item)
        children = list(tv.get_children())
        for idx, (tone, vals) in enumerate(rows):
            img = self._dots[tone]
            if idx < len(children):
                tv.item(children[idx], image=img, values=vals)
            else:
                tv.insert("", tk.END, image=img, values=vals)

    def _add_activity(self, source: str, text: str, tone: Tone, when: datetime.datetime | None = None) -> None:
        t = when or datetime.datetime.now()
        stamp = f"{t:%H:%M:%S}" if t.date() == datetime.date.today() else f"{t:%d %b %H:%M}"
        self._lv_activity.insert("", 0, image=self._dots[tone], values=(stamp, source, text))
        children = self._lv_activity.get_children()
        if len(children) > 400:
            for item in children[400:]:
                self._lv_activity.delete(item)

    def _sync_tray(self) -> None:
        title = Snapshot.describe(self._snap.health)[0] if self._snap else "Checking\u2026"
        self._tray.set_state(f"USB Display: {title}", self._s.AutoReconnect, self._busy)

    def _notify(self, title: str, text: str, icon_type: int) -> None:
        if not self._s.Notifications:
            return
        try:
            if self.root.state() != "withdrawn" and self.root.focus_displayof() is not None:
                return
        except Exception:
            pass
        self._tray.show_balloon(title, text, icon_type)

    def _shell(self, target: str) -> None:
        try:
            os.startfile(target)
        except Exception as ex:
            self._add_activity("App", f"Couldn't open {target}: {ex}", Tone.BAD)
