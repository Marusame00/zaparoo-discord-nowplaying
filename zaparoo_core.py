#!/usr/bin/env python3
"""
Shared engine for zaparoo-discord-nowplaying.

Reads the active game from Zaparoo Core on the MiSTer and pushes it to the local
Discord desktop app as Rich Presence. Used by both the CLI script and the tray app.

Standard library only.
"""

import ctypes
import datetime
import json
import os
import queue
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

try:
    import msvcrt
    from ctypes import wintypes as _wt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.PeekNamedPipe.argtypes = [
        _wt.HANDLE, ctypes.c_void_p, _wt.DWORD,
        ctypes.POINTER(_wt.DWORD), ctypes.POINTER(_wt.DWORD), ctypes.POINTER(_wt.DWORD),
    ]
    _kernel32.PeekNamedPipe.restype = _wt.BOOL

    def _peek(handle, avail_ptr):
        return bool(_kernel32.PeekNamedPipe(handle, None, 0, None, avail_ptr, None))
except (ImportError, AttributeError):
    msvcrt = None

    def _peek(handle, avail_ptr):
        return True

if getattr(sys, "frozen", False):
    SCRIPT_DIR = os.path.dirname(sys.executable)
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")

DEFAULT_CLIENT_ID = "1562535128549429289"
DEFAULT_API_PORT = 7497
RECONNECT_DELAY_SECONDS = 5
HTTP_TIMEOUT_SECONDS = 10
IPC_TIMEOUT_SECONDS = 45
API_PATH = "/api/v0.1"

OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2

DISCORD_PIPES = [r"\\.\pipe\discord-ipc-%d" % i for i in range(10)]

LARGE_IMAGE_KEY = "mister"
LARGE_IMAGE_TEXT = "MiSTer FPGA"


# ---------------------------------------------------------------- config

def normalize_host(value):
    """Accept what people actually type: '192.168.0.14', 'mister', 'http://x:7497'.

    Adds a scheme when missing and the default Zaparoo port when no port is given,
    so a bare IP or hostname still works.
    """
    host = (value or "").strip().rstrip("/")
    if not host:
        return ""
    if "://" not in host:
        host = "http://" + host
    scheme, _, rest = host.partition("://")
    authority = rest.split("/", 1)[0]
    if ":" not in authority:
        host = "%s://%s:%d" % (scheme, authority, DEFAULT_API_PORT)
    return host


def load_config():
    config = {"zaparoo_host": "", "discord_client_id": DEFAULT_CLIENT_ID}
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                config.update(json.load(f))
        except (OSError, ValueError):
            pass

    host = normalize_host(os.environ.get("ZAPAROO_HOST", config.get("zaparoo_host", "")))
    client_id = os.environ.get("DISCORD_CLIENT_ID", config.get("discord_client_id", ""))
    config["zaparoo_host"] = host
    config["discord_client_id"] = str(client_id or DEFAULT_CLIENT_ID)
    return config


def save_config(config):
    data = {
        "zaparoo_host": config.get("zaparoo_host", ""),
        "discord_client_id": config.get("discord_client_id", DEFAULT_CLIENT_ID),
    }
    if "enabled" in config:
        data["enabled"] = bool(config["enabled"])
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# ---------------------------------------------------------------- Zaparoo

def zaparoo_rpc(host, method):
    """One JSON-RPC call to Zaparoo Core. Returns the `result` object or None."""
    body = json.dumps({"jsonrpc": "2.0", "method": method, "id": 1}).encode("utf-8")
    req = urllib.request.Request(
        host + API_PATH,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
        reply = json.loads(resp.read())
    return reply.get("result")


def parse_zaparoo_time(text):
    """Zaparoo sends RFC3339 with nanoseconds; trim to microseconds for Python."""
    if not text:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", text)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]
    try:
        dt = datetime.datetime.fromisoformat(m.group(1) + frac + m.group(3))
    except ValueError:
        return None
    return dt.timestamp()


def media_info(params):
    """Normalise a Zaparoo media object into what we show. Returns None if empty."""
    name = params.get("mediaName") or params.get("name")
    if not name:
        return None
    return {
        "game": name,
        "system": params.get("systemName") or params.get("systemId") or "",
        "started": parse_zaparoo_time(params.get("started")) or time.time(),
    }


def same_game(a, b):
    return a is not None and b is not None and a["game"] == b["game"] and a["system"] == b["system"]


def build_activity(info):
    return {
        "details": "%s \u00b7 %s" % (info["system"], info["game"]) if info["system"] else info["game"],
        "state": "on MiSTer",
        "timestamps": {"start": int(info["started"])},
        "assets": {"large_image": LARGE_IMAGE_KEY, "large_text": LARGE_IMAGE_TEXT},
    }


# ---------------------------------------------------------------- Discord IPC

class DiscordIPC:
    """Minimal client for Discord's local IPC pipe (Windows named pipe)."""

    def __init__(self, client_id):
        self.client_id = client_id
        self.pipe = None

    def connect(self):
        if self.pipe is not None:
            self.close()
        last_error = None
        for path in DISCORD_PIPES:
            try:
                self.pipe = open(path, "r+b", buffering=0)
                break
            except OSError as e:
                last_error = e
        if self.pipe is None:
            raise ConnectionError("Discord is not running or IPC unavailable (%s)" % last_error)

        self._send(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
        _, reply = self._recv()
        if reply.get("evt") == "ERROR":
            self.close()
            raise ConnectionError("Discord rejected handshake: %s" % reply.get("data", {}).get("message"))

    def set_activity(self, activity):
        self._command("SET_ACTIVITY", {"pid": os.getpid(), "activity": activity})

    def clear_activity(self):
        self._command("SET_ACTIVITY", {"pid": os.getpid(), "activity": None})

    def close(self):
        if self.pipe is not None:
            try:
                self._send(OP_CLOSE, {})
            except OSError:
                pass
            try:
                self.pipe.close()
            finally:
                self.pipe = None

    def _command(self, cmd, args):
        self._send(OP_FRAME, {"cmd": cmd, "args": args, "nonce": str(uuid.uuid4())})
        _, reply = self._recv()
        if reply.get("evt") == "ERROR":
            raise ConnectionError("Discord %s failed: %s" % (cmd, reply.get("data", {}).get("message")))

    def _send(self, opcode, payload):
        data = json.dumps(payload).encode("utf-8")
        self.pipe.write(struct.pack("<II", opcode, len(data)) + data)

    def _recv(self):
        header = self._read_exact(8)
        opcode, length = struct.unpack("<II", header)
        body = self._read_exact(length) if length else b""
        return opcode, json.loads(body) if body else {}

    def _read_exact(self, n, timeout=IPC_TIMEOUT_SECONDS):
        buf = b""
        deadline = time.time() + timeout
        handle = None
        if msvcrt is not None:
            try:
                handle = msvcrt.get_osfhandle(self.pipe.fileno())
            except (OSError, ValueError):
                handle = None
        while len(buf) < n:
            if handle is not None:
                avail = _wt.DWORD(0)
                if not _peek(handle, ctypes.byref(avail)):
                    raise ConnectionError("Discord closed the IPC pipe")
                if avail.value == 0:
                    if time.time() > deadline:
                        raise TimeoutError("Discord IPC read timed out")
                    time.sleep(0.02)
                    continue
                want = min(n - len(buf), avail.value)
            else:
                want = n - len(buf)
            chunk = self.pipe.read(want)
            if not chunk:
                raise ConnectionError("Discord closed the IPC pipe")
            buf += chunk
        return buf


# ---------------------------------------------------------------- engine

class Engine:
    """Runs the Zaparoo -> Discord loop on a background thread.

    on_event(kind, text) is called from that thread with kind in:
      "playing"  text = "Playstation . Final Fantasy Viii"
      "idle"     text = "" (nothing running)
      "offline"  text = reason (Zaparoo or Discord unreachable)
    """

    def __init__(self, config, on_event=None):
        self.host = config.get("zaparoo_host", "").rstrip("/")
        self.client_id = str(config.get("discord_client_id") or DEFAULT_CLIENT_ID)
        self.on_event = on_event or (lambda kind, text: None)
        self._stop = threading.Event()
        self._thread = None
        self._ipc = None
        self._resp = None
        self._sock = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="engine", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        # Shut the socket down rather than closing the response here: close()
        # blocks until the pending read finishes (measured 63s), which froze the
        # tray UI when Save called this on the Tk main thread. shutdown() returns
        # immediately and unblocks the reader, whose finally clause closes it.
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=6)

    def _emit(self, kind, text=""):
        try:
            self.on_event(kind, text)
        except Exception:
            pass

    def _run(self):
        if not self.host:
            self._emit("offline", "No MiSTer address configured")
            return

        ipc = DiscordIPC(self.client_id)
        self._ipc = ipc
        while not self._stop.is_set():
            try:
                ipc.connect()
                self._session(ipc)
            except (ConnectionError, urllib.error.URLError, OSError, ValueError) as e:
                if self._stop.is_set():
                    break
                self._emit("offline", str(e))
                ipc.close()
                self._stop.wait(RECONNECT_DELAY_SECONDS)
        try:
            ipc.clear_activity()
        except Exception:
            pass
        ipc.close()

    def _read_events(self, url, out, stop_reader):
        """Reader thread: pumps SSE lines into a queue. Never touches the pipe."""
        resp = None
        try:
            req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
            resp = urllib.request.urlopen(req)
            self._resp = resp
            try:
                self._sock = resp.fp.raw._sock
            except AttributeError:
                self._sock = None
            while not stop_reader.is_set():
                try:
                    line = resp.readline()
                except (TimeoutError, socket.timeout):
                    continue
                except OSError:
                    break
                if not line:
                    break
                out.put(line)
        except Exception:
            pass
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            self._resp = None
            self._sock = None
            out.put(None)

    def _session(self, ipc):
        url = self.host + API_PATH + "/events"
        current = media_info(zaparoo_rpc(self.host, "media.active") or {})
        if current:
            ipc.set_activity(build_activity(current))
            self._emit("playing", "%s \u00b7 %s" % (current["system"], current["game"]))
        else:
            ipc.clear_activity()
            self._emit("idle", "")

        out = queue.Queue()
        stop_reader = threading.Event()
        reader = threading.Thread(
            target=self._read_events, args=(url, out, stop_reader), daemon=True
        )
        reader.start()
        try:
            while not self._stop.is_set():
                try:
                    raw_line = out.get(timeout=0.5)
                except queue.Empty:
                    continue
                if raw_line is None:
                    break

                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[len("data:"):].strip()
                if not payload:
                    continue
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue

                method = event.get("method")
                params = event.get("params") or {}

                if method == "media.started":
                    info = media_info(params)
                    if info and not same_game(info, current):
                        current = info
                        ipc.set_activity(build_activity(info))
                        self._emit("playing", "%s \u00b7 %s" % (info["system"], info["game"]))
                elif method == "media.stopped":
                    if current is not None:
                        current = None
                        ipc.clear_activity()
                        self._emit("idle", "")
        finally:
            stop_reader.set()
