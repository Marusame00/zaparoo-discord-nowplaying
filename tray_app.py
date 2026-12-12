#!/usr/bin/env python3
"""
Tray app for zaparoo-discord-nowplaying.

Sits in the Windows notification area with an on/off icon, a right-click menu to
toggle it, a settings dialog, and a live status line. Standard library only:
the tray icon is driven through Win32 via ctypes, the settings dialog is tkinter.
"""

import ctypes
import os
import queue
import subprocess
import sys
import threading
import traceback
from ctypes import wintypes

import icon_gen
import zaparoo_core

APP_NAME = "MiSTer Now Playing"
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_REFRESH = WM_APP + 2
WM_QUIT_TRAY = WM_APP + 3

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x10
MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_GRAYED = 0, 0x800, 8, 1
TPM_RETURNCMD, TPM_RIGHTBUTTON, TPM_LEFTALIGN = 0x100, 0x2, 0x0
ID_TRAY = 1

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


user32.CreatePopupMenu.restype = wintypes.HMENU
user32.TrackPopupMenu.restype = ctypes.c_int
user32.LoadImageW.restype = wintypes.HANDLE
user32.LoadImageW.argtypes = [
    wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
]
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]


class Tray:
    """Owns the notification-area icon and its menu, on its own thread."""

    def __init__(self, state, on_action):
        self.state = state
        self.on_action = on_action
        self.hwnd = None
        self._icons = {}
        self._last = None
        self._thread = None
        self._ready = threading.Event()
        self._wndproc = WNDPROC(self._handle_message)

    def start(self):
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)

    def refresh(self):
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_REFRESH, 0, 0)

    def stop(self):
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_QUIT_TRAY, 0, 0)
        if self._thread:
            self._thread.join(timeout=3)

    def _run(self):
        try:
            self._create_window()
            self._add_icon()
            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            log("tray thread failed:\n" + traceback.format_exc())
        finally:
            self._ready.set()

    def _create_window(self):
        hinst = kernel32.GetModuleHandleW(None)
        cls = WNDCLASSW()
        cls.lpfnWndProc = self._wndproc
        cls.hInstance = hinst
        cls.lpszClassName = "ZaparooNowPlayingTray"
        user32.RegisterClassW(ctypes.byref(cls))
        self.hwnd = user32.CreateWindowExW(
            0, cls.lpszClassName, APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not self.hwnd:
            raise OSError("CreateWindowExW failed: %s" % ctypes.get_last_error())

    def _load_icons(self):
        for name in ("on", "off"):
            path = os.path.join(zaparoo_core.SCRIPT_DIR, "%s.ico" % name)
            if not os.path.isfile(path):
                icon_gen.write_icons(zaparoo_core.SCRIPT_DIR)
            self._icons[name] = user32.LoadImageW(
                None, path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE
            )

    def _add_icon(self):
        self._load_icons()
        nid = self._nid()
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._icons["on"]
        nid.szTip = APP_NAME
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def _nid(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = ID_TRAY
        return nid

    def _update_icon(self):
        with self.state["lock"]:
            enabled = self.state["enabled"]
            status = self.state["status"]
        tip = "%s - %s" % (APP_NAME, "On" if enabled else "Off")
        if enabled and status:
            tip += " | " + status
        tip = tip[:127]

        # Explorer caches tray icons by (hWnd, uID), so a delete+add is needed to
        # force a repaint. Doing that on every event made the icon flicker and
        # sometimes stay stale, so only touch it when something actually changed.
        icon_name = "on" if enabled else "off"
        if self._last == (icon_name, tip):
            return
        self._last = (icon_name, tip)

        nid = self._nid()
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._icons[icon_name]
        nid.szTip = tip
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def _show_menu(self):
        with self.state["lock"]:
            enabled = self.state["enabled"]
            status = self.state["status"] or "No game running"

        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if enabled else 0), 1, "Enabled")
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if startup_enabled() else 0), 5, "Start with Windows")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 0, ("Status: " + status)[:60])
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 2, "Settings...")
        user32.AppendMenuW(menu, MF_STRING, 3, "Open log")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, 4, "Exit")

        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)
        cmd = user32.TrackPopupMenu(
            menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_LEFTALIGN,
            pt.x, pt.y, 0, self.hwnd, None,
        )
        user32.PostMessageW(self.hwnd, 0, 0, 0)
        user32.DestroyMenu(menu)

        if cmd == 1:
            self.on_action("toggle")
        elif cmd == 5:
            self.on_action("startup")
        elif cmd == 2:
            self.on_action("settings")
        elif cmd == 3:
            self.on_action("open_log")
        elif cmd == 4:
            self.on_action("exit")

    def _handle_message(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam in (0x0205, 0x0204):  # WM_RBUTTONUP, WM_RBUTTONDOWN
                self._show_menu()
            elif lparam == 0x0202:  # WM_LBUTTONUP
                self.on_action("toggle")
            return 0
        if msg == WM_REFRESH:
            self._update_icon()
            return 0
        if msg == WM_QUIT_TRAY:
            nid = self._nid()
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            user32.DestroyWindow(hwnd)
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


LOG_PATH = os.path.join(zaparoo_core.SCRIPT_DIR, "nowplaying.log")

CREATE_NO_WINDOW = 0x08000000


def startup_lnk_path():
    return os.path.join(
        os.environ["APPDATA"],
        "Microsoft", "Windows", "Start Menu", "Programs", "Startup",
        "MiSTerNowPlaying.lnk",
    )


def startup_enabled():
    return os.path.isfile(startup_lnk_path())


def set_startup(enabled):
    """Create or remove the per-user Run-at-login shortcut for this install.

    From the frozen exe the shortcut points at the exe itself; from source it
    points at pythonw (no console window) running tray_app.py.
    """
    lnk = startup_lnk_path()
    if not enabled:
        if os.path.isfile(lnk):
            os.remove(lnk)
        return
    if getattr(sys, "frozen", False):
        target, args, workdir = sys.executable, "", os.path.dirname(sys.executable)
    else:
        pydir = os.path.dirname(sys.executable)
        pythonw = os.path.join(pydir, "pythonw.exe")
        target = pythonw if os.path.isfile(pythonw) else os.path.join(pydir, "python.exe")
        args = '"%s"' % os.path.join(zaparoo_core.SCRIPT_DIR, "tray_app.py")
        workdir = zaparoo_core.SCRIPT_DIR
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$lnk = $ws.CreateShortcut('%s'); "
        "$lnk.TargetPath = '%s'; "
        "$lnk.Arguments = '%s'; "
        "$lnk.WorkingDirectory = '%s'; "
        "$lnk.WindowStyle = 7; "
        "$lnk.Save()" % (lnk, target, args, workdir)
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        check=True,
        creationflags=CREATE_NO_WINDOW,
    )


def log(message):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(message.rstrip() + "\n")
    except OSError:
        pass


def main():
    import tkinter as tk
    from tkinter import messagebox, ttk

    config = zaparoo_core.load_config()
    state = {
        "lock": threading.Lock(),
        "enabled": bool(config.get("enabled", True)),
        "status": "",
    }
    events = queue.Queue()
    actions = queue.Queue()

    def on_engine_event(kind, text):
        events.put((kind, text))

    engine = zaparoo_core.Engine(config, on_engine_event)

    root = tk.Tk()
    root.withdraw()
    root.title(APP_NAME)

    tray = Tray(state, actions.put)
    tray.start()

    def apply_enabled(enabled):
        with state["lock"]:
            state["enabled"] = enabled
        if enabled:
            engine.start()
        else:
            engine.stop()
            with state["lock"]:
                state["status"] = ""
        # Persist the toggle so it survives a restart instead of defaulting to on.
        try:
            zaparoo_core.save_config({
                "zaparoo_host": engine.host,
                "discord_client_id": engine.client_id,
                "enabled": enabled,
            })
        except OSError as e:
            log("could not save enabled state: %s" % e)
        tray.refresh()

    def restart_engine():
        engine.stop()
        engine.start()

    def drain_events():
        try:
            while True:
                kind, text = events.get_nowait()
                with state["lock"]:
                    if kind == "playing":
                        state["status"] = text
                    elif kind == "idle":
                        state["status"] = ""
                    else:
                        state["status"] = "Offline: " + text[:60]
                tray.refresh()
        except queue.Empty:
            pass
        root.after(300, drain_events)

    def drain_actions():
        try:
            while True:
                action = actions.get_nowait()
                if action == "toggle":
                    with state["lock"]:
                        new_value = not state["enabled"]
                    apply_enabled(new_value)
                elif action == "startup":
                    try:
                        set_startup(not startup_enabled())
                    except (OSError, subprocess.SubprocessError) as e:
                        log("startup toggle failed: %s" % e)
                        messagebox.showerror(APP_NAME, "Could not update startup: %s" % e)
                elif action == "settings":
                    open_settings()
                elif action == "open_log":
                    if os.path.isfile(LOG_PATH):
                        os.startfile(LOG_PATH)
                elif action == "exit":
                    shutdown()
                    return
        except queue.Empty:
            pass
        root.after(150, drain_actions)

    def open_settings():
        win = tk.Toplevel(root)
        win.title(APP_NAME + " - Settings")
        win.resizable(False, False)
        win.attributes("-topmost", True)

        frame = ttk.Frame(win, padding=14)
        frame.grid(row=0, column=0, sticky="nsew")

        cfg = zaparoo_core.load_config()
        host_var = tk.StringVar(value=cfg.get("zaparoo_host", ""))
        id_var = tk.StringVar(value=cfg.get("discord_client_id", ""))

        ttk.Label(frame, text="MiSTer address (Zaparoo API)").grid(row=0, column=0, sticky="w")
        ttk.Entry(frame, textvariable=host_var, width=42).grid(row=1, column=0, columnspan=2, sticky="we", pady=(2, 10))

        ttk.Label(frame, text="Discord Application ID").grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=id_var, width=42).grid(row=3, column=0, columnspan=2, sticky="we", pady=(2, 10))

        result = ttk.Label(frame, text="", foreground="#555555")
        result.grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 10))

        def test():
            host = zaparoo_core.normalize_host(host_var.get())
            result.configure(text="Testing...", foreground="#555555")

            def work():
                try:
                    active = zaparoo_core.zaparoo_rpc(host, "media.active")
                    info = zaparoo_core.media_info(active or {})
                    text = "Connected. Running: %s" % (info["game"] if info else "nothing")
                    colour = "#1a7f37"
                except Exception as e:
                    text = "Failed: %s" % str(e)[:70]
                    colour = "#b42318"
                win.after(0, lambda: result.configure(text=text, foreground=colour))

            threading.Thread(target=work, daemon=True).start()

        def save():
            new_cfg = {
                "zaparoo_host": zaparoo_core.normalize_host(host_var.get()),
                "discord_client_id": id_var.get().strip() or zaparoo_core.DEFAULT_CLIENT_ID,
                "enabled": state["enabled"],
            }
            try:
                zaparoo_core.save_config(new_cfg)
            except OSError as e:
                messagebox.showerror(APP_NAME, "Could not save config: %s" % e)
                return
            engine.host = new_cfg["zaparoo_host"]
            engine.client_id = new_cfg["discord_client_id"]
            # Close the dialog first, then restart the engine off the UI thread so
            # the window never waits on the worker.
            win.destroy()
            if state["enabled"]:
                threading.Thread(target=restart_engine, daemon=True).start()

        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, columnspan=2, sticky="we")
        ttk.Button(buttons, text="Test", command=test).pack(side="left")
        ttk.Button(buttons, text="Save", command=save).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 6))

        win.update_idletasks()
        x = (win.winfo_screenwidth() - win.winfo_width()) // 2
        y = (win.winfo_screenheight() - win.winfo_height()) // 3
        win.geometry("+%d+%d" % (x, y))

    def shutdown():
        engine.stop()
        tray.stop()
        root.quit()

    root.after(300, drain_events)
    root.after(150, drain_actions)

    if state["enabled"]:
        engine.start()

    if "--settings" in sys.argv:
        root.after(400, open_settings)

    log("--- started ---")
    try:
        root.mainloop()
    finally:
        engine.stop()
        tray.stop()


if __name__ == "__main__":
    main()
