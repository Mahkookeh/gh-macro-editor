#!/usr/bin/env python3
"""
G Hub Macro Editor
==================
A local editor for Logitech G HUB macros (toggle macros and other sequence macros).

Run:   python gh_macro_editor.py
It opens the editor in your browser at http://127.0.0.1:<port>/

Options:
  --db PATH           settings.db to edit (default: %LOCALAPPDATA%\\LGHUB\\settings.db)
  --port N            port for the local page (default 8765, falls back to a free port)
  --no-browser        don't open the browser automatically
  --backup-dir PATH   where backups go (default: a "gh_macro_backups" folder next to this script)
  --no-process-check  skip the "is G HUB running?" check (only for testing on a COPY of settings.db)

Uses only the Python standard library. Saving always:
  1. refuses while G HUB is running (it would overwrite the file when it exits),
  2. backs up settings.db (+ -wal / -shm) to the backup folder,
  3. writes the change in one transaction and reads it back to verify.
"""
import argparse
import ctypes
import datetime
import hashlib
import http.server
import json
import os
import secrets
import shutil
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse, parse_qs

APP_VERSION = "1.0"
IS_WIN = os.name == "nt"
GHUB_PROCS = ["lghub.exe", "lghub_agent.exe", "lghub_system_tray.exe"]
MAX_BACKUPS = 50

ARGS = None
TOKEN = secrets.token_urlsafe(24)
DB_LOCK = threading.Lock()


# ----------------------------------------------------------------------------- settings.db

def default_db_path():
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return str(Path(base) / "LGHUB" / "settings.db")
    return str(Path.home() / "AppData" / "Local" / "LGHUB" / "settings.db")


def load_settings(db):
    con = sqlite3.connect(db, timeout=15)
    try:
        row = con.execute("SELECT _id, file FROM data ORDER BY _id DESC LIMIT 1").fetchone()
    finally:
        con.close()
    if row is None:
        raise RuntimeError("settings.db has no data row")
    raw = row[1]
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return row[0], raw, json.loads(raw)


def dump_settings(d):
    # Matches G HUB's own formatting byte-for-byte (2-space indent, key order kept).
    return json.dumps(d, indent=2, ensure_ascii=False).encode("utf-8")


def is_user_macro(card):
    return (
        isinstance(card, dict)
        and card.get("attribute") == "MACRO_PLAYBACK"
        and not card.get("readOnly")
        and isinstance(card.get("macro"), dict)
        and "sequence" in card["macro"]
    )


def card_hash(card):
    return hashlib.sha256(json.dumps(card, sort_keys=True).encode("utf-8")).hexdigest()


def pretty(name):
    if not isinstance(name, str):
        return str(name)
    for p in ("APPLICATION_NAME_", "PROFILE_NAME_"):
        if name.startswith(p):
            return name[len(p):].replace("_", " ").title()
    return name


def build_state(db):
    _id, raw, d = load_settings(db)
    cards = d.get("cards", {}).get("cards", [])
    macros = [c for c in cards if is_user_macro(c)]
    apps = {}
    for a in d.get("applications", {}).get("applications", []):
        apps[a.get("applicationId")] = pretty(a.get("name"))
    profiles = []
    assignments = {}
    for p in d.get("profiles", {}).get("profiles", []):
        pname = pretty(p.get("name"))
        aname = apps.get(p.get("applicationId"), "?")
        profiles.append({"id": p.get("id"), "name": pname,
                         "applicationId": p.get("applicationId"), "appName": aname})
        for a in p.get("assignments", []) or []:
            cid = a.get("cardId")
            if cid:
                assignments.setdefault(cid, []).append(
                    {"profile": f"{aname} / {pname}", "slot": a.get("slotId")})
    app_list = []
    seen = set()
    for p in profiles:
        if p["applicationId"] not in seen:
            seen.add(p["applicationId"])
            app_list.append({"id": p["applicationId"], "name": p["appName"]})
    return {
        "macros": macros,
        "hashes": {c["id"]: card_hash(c) for c in macros},
        "apps": app_list,
        "profiles": profiles,
        "assignments": assignments,
        "ghubVersion": d.get("last_run_version"),
        "db": db,
    }


def validate_card(c):
    if not isinstance(c, dict):
        raise ValueError("macro is not an object")
    if not isinstance(c.get("id"), str) or len(c["id"]) < 8:
        raise ValueError("macro has no id")
    if not isinstance(c.get("name"), str) or not c["name"].strip():
        raise ValueError(f"macro {c['id']} has no name")
    if c.get("attribute") != "MACRO_PLAYBACK" or c.get("readOnly"):
        raise ValueError(f"'{c['name']}' is not an editable macro")
    m = c.get("macro")
    if not isinstance(m, dict) or m.get("type") != "SEQUENCE" or not isinstance(m.get("sequence"), dict):
        raise ValueError(f"'{c['name']}' is not a sequence macro")
    for key, seq in m["sequence"].items():
        if not key.endswith("Sequence") or not isinstance(seq, dict):
            continue
        comps = seq.get("components")
        if comps is None:
            continue
        if not isinstance(comps, list):
            raise ValueError(f"'{c['name']}': {key}.components must be a list")
        for i, comp in enumerate(comps):
            if not isinstance(comp, dict):
                raise ValueError(f"'{c['name']}' step {i + 1} is invalid")
            if "delay" in comp:
                v = comp["delay"].get("durationMs")
                if not isinstance(v, int) or isinstance(v, bool) or v < 0 or v > 3_600_000:
                    raise ValueError(f"'{c['name']}' step {i + 1}: bad delay {v!r}")
            if "keyboard" in comp:
                k = comp["keyboard"]
                if not str(k.get("hidUsage", "")).isdigit():
                    raise ValueError(f"'{c['name']}' step {i + 1}: bad key code")


def make_backup(db):
    bdir = Path(ARGS.backup_dir)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target = bdir / stamp
    n = 1
    while target.exists():
        n += 1
        target = bdir / f"{stamp}_{n}"
    target.mkdir(parents=True)
    for suffix in ("", "-wal", "-shm"):
        src = Path(db + suffix)
        if src.exists():
            shutil.copy2(src, target / src.name)
    # Also a single self-contained copy (WAL merged in), easiest one to restore.
    src_con = sqlite3.connect(db, timeout=15)
    dst_con = sqlite3.connect(str(target / "settings.restore.db"))
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    # prune old backups
    olds = sorted([p for p in bdir.iterdir() if p.is_dir()], key=lambda p: p.name)
    for p in olds[:-MAX_BACKUPS]:
        shutil.rmtree(p, ignore_errors=True)
    return str(target)


class SaveError(Exception):
    def __init__(self, status, payload):
        super().__init__(payload.get("message", "save failed"))
        self.status = status
        self.payload = payload


def save_macros(db, payload):
    incoming = payload.get("macros", [])
    deleted = set(payload.get("deleted", []))
    base = payload.get("baseHashes", {}) or {}
    force = bool(payload.get("force"))
    for c in incoming:
        validate_card(c)

    if not ARGS.no_process_check:
        running = ghub_running()
        if running:
            raise SaveError(409, {"error": "ghub_running", "procs": running,
                                  "message": "G HUB is running. It has to be fully closed before saving."})

    with DB_LOCK:
        backup_dir = make_backup(db)
        con = sqlite3.connect(db, timeout=15, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT _id, file FROM data ORDER BY _id DESC LIMIT 1").fetchone()
            raw = row[1].encode("utf-8") if isinstance(row[1], str) else row[1]
            d = json.loads(raw)
            cards = d["cards"]["cards"]
            index = {c.get("id"): i for i, c in enumerate(cards) if isinstance(c, dict)}

            conflicts = []
            for cid in [c["id"] for c in incoming] + list(deleted):
                if cid in index:
                    cur = cards[index[cid]]
                    if not is_user_macro(cur):
                        raise SaveError(400, {"error": "readonly",
                                              "message": f"Card {cid} is not a user macro; refusing to change it."})
                    if cid in base and card_hash(cur) != base[cid] and not force:
                        conflicts.append(cur.get("name", cid))
            if conflicts:
                raise SaveError(409, {"error": "conflict", "names": conflicts,
                                      "message": "These macros were changed in G HUB after you loaded them."})

            for c in incoming:
                if c["id"] in index:
                    cards[index[c["id"]]] = c
                else:
                    cards.append(c)
            if deleted:
                d["cards"]["cards"] = [c for c in cards if not (isinstance(c, dict) and c.get("id") in deleted)]
                for p in d.get("profiles", {}).get("profiles", []):
                    if isinstance(p.get("assignments"), list):
                        p["assignments"] = [a for a in p["assignments"] if a.get("cardId") not in deleted]

            new_raw = dump_settings(d)
            con.execute("UPDATE data SET file=? WHERE _id=?", (new_raw, row[0]))
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            con.close()

        # verify
        _, raw2, d2 = load_settings(db)
        by_id = {c.get("id"): c for c in d2["cards"]["cards"] if isinstance(c, dict)}
        for c in incoming:
            if by_id.get(c["id"]) != c:
                raise SaveError(500, {"error": "verify", "backup": backup_dir,
                                      "message": f"Verification failed for '{c['name']}'. Restore from {backup_dir}."})
        for cid in deleted:
            if cid in by_id:
                raise SaveError(500, {"error": "verify", "backup": backup_dir,
                                      "message": "Verification failed (deleted macro still present)."})
    return backup_dir


# ----------------------------------------------------------------------------- G HUB process control

def _run(cmd, timeout=20):
    flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=flags)


def ghub_running():
    if not IS_WIN:
        return []
    try:
        out = _run(["tasklist", "/FO", "CSV", "/NH"]).stdout
    except Exception:
        return []
    names = set()
    for line in out.splitlines():
        parts = line.split('","')
        if parts:
            names.add(parts[0].strip('"').lower())
    return [p for p in GHUB_PROCS if p in names]


def close_ghub():
    if not IS_WIN:
        return {"ok": True, "running": []}
    args = ["taskkill"]
    for p in GHUB_PROCS:
        args += ["/IM", p]
    _run(args)
    for _ in range(20):
        time.sleep(0.5)
        if not ghub_running():
            return {"ok": True, "running": []}
    _run(args[:1] + ["/F"] + args[1:])
    for _ in range(10):
        time.sleep(0.5)
        if not ghub_running():
            return {"ok": True, "running": []}
    running = ghub_running()
    return {"ok": not running, "running": running,
            "message": "Could not close G HUB. If it runs as administrator, close it from the tray icon "
                       "(right-click > Quit) or run this editor as administrator."}


def launch_ghub():
    if not IS_WIN:
        return {"ok": False, "message": "Not on Windows."}
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LGHUB" / "lghub.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LGHUB" / "system_tray" / "lghub_system_tray.exe",
    ]
    for c in candidates:
        if c.exists():
            os.startfile(str(c))  # noqa
            return {"ok": True}
    return {"ok": False, "message": "Couldn't find lghub.exe. Start G HUB from the Start menu."}


# ----------------------------------------------------------------------------- global keyboard recorder (Windows)

# scan code (set 1) -> KeyboardEvent.code
SCAN_NORMAL = {
    0x01: "Escape", 0x02: "Digit1", 0x03: "Digit2", 0x04: "Digit3", 0x05: "Digit4", 0x06: "Digit5",
    0x07: "Digit6", 0x08: "Digit7", 0x09: "Digit8", 0x0A: "Digit9", 0x0B: "Digit0", 0x0C: "Minus",
    0x0D: "Equal", 0x0E: "Backspace", 0x0F: "Tab", 0x10: "KeyQ", 0x11: "KeyW", 0x12: "KeyE", 0x13: "KeyR",
    0x14: "KeyT", 0x15: "KeyY", 0x16: "KeyU", 0x17: "KeyI", 0x18: "KeyO", 0x19: "KeyP", 0x1A: "BracketLeft",
    0x1B: "BracketRight", 0x1C: "Enter", 0x1D: "ControlLeft", 0x1E: "KeyA", 0x1F: "KeyS", 0x20: "KeyD",
    0x21: "KeyF", 0x22: "KeyG", 0x23: "KeyH", 0x24: "KeyJ", 0x25: "KeyK", 0x26: "KeyL", 0x27: "Semicolon",
    0x28: "Quote", 0x29: "Backquote", 0x2A: "ShiftLeft", 0x2B: "Backslash", 0x2C: "KeyZ", 0x2D: "KeyX",
    0x2E: "KeyC", 0x2F: "KeyV", 0x30: "KeyB", 0x31: "KeyN", 0x32: "KeyM", 0x33: "Comma", 0x34: "Period",
    0x35: "Slash", 0x36: "ShiftRight", 0x37: "NumpadMultiply", 0x38: "AltLeft", 0x39: "Space",
    0x3A: "CapsLock", 0x3B: "F1", 0x3C: "F2", 0x3D: "F3", 0x3E: "F4", 0x3F: "F5", 0x40: "F6", 0x41: "F7",
    0x42: "F8", 0x43: "F9", 0x44: "F10", 0x46: "ScrollLock", 0x47: "Numpad7", 0x48: "Numpad8",
    0x49: "Numpad9", 0x4A: "NumpadSubtract", 0x4B: "Numpad4", 0x4C: "Numpad5", 0x4D: "Numpad6",
    0x4E: "NumpadAdd", 0x4F: "Numpad1", 0x50: "Numpad2", 0x51: "Numpad3", 0x52: "Numpad0",
    0x53: "NumpadDecimal", 0x56: "IntlBackslash", 0x57: "F11", 0x58: "F12",
    0x64: "F13", 0x65: "F14", 0x66: "F15", 0x67: "F16", 0x68: "F17", 0x69: "F18", 0x6A: "F19",
    0x6B: "F20", 0x6C: "F21", 0x6D: "F22", 0x6E: "F23", 0x76: "F24",
}
SCAN_EXTENDED = {
    0x1C: "NumpadEnter", 0x1D: "ControlRight", 0x35: "NumpadDivide", 0x37: "PrintScreen", 0x38: "AltRight",
    0x47: "Home", 0x48: "ArrowUp", 0x49: "PageUp", 0x4B: "ArrowLeft", 0x4D: "ArrowRight", 0x4F: "End",
    0x50: "ArrowDown", 0x51: "PageDown", 0x52: "Insert", 0x53: "Delete", 0x5B: "MetaLeft",
    0x5C: "MetaRight", 0x5D: "ContextMenu",
}
STOP_KEYS = {"Pause": 0x13, "ScrollLock": 0x91}


def scan_to_code(vk, scan, extended):
    if vk == 0x13:
        return "Pause"
    if vk == 0x90:
        return "NumLock"
    if extended:
        if scan in (0x2A, 0x36):  # fake shifts generated around Num Lock navigation keys
            return None
        return SCAN_EXTENDED.get(scan)
    return SCAN_NORMAL.get(scan)


class GlobalRecorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"  # idle | countdown | recording | done | error
        self.events = []
        self.error = None
        self.thread = None
        self.thread_id = None
        self.stop_vk = 0x13
        self.start_at = 0.0
        self.down = set()
        self.ignored_injected = 0
        self._proc = None

    def status(self, since=0):
        with self.lock:
            left = max(0.0, self.start_at - time.monotonic()) if self.state == "countdown" else 0
            if self.state == "countdown" and left == 0:
                self.state = "recording"
            return {"state": self.state, "events": self.events[since:], "total": len(self.events),
                    "countdown": round(left, 1), "held": sorted(self.down), "error": self.error,
                    "ignoredInjected": self.ignored_injected}

    def start(self, stop_key="Pause", countdown_ms=3000):
        if not IS_WIN:
            raise RuntimeError("Recording anywhere on the PC only works on Windows.")
        self.stop()
        with self.lock:
            self.events = []
            self.down = set()
            self.error = None
            self.ignored_injected = 0
            self.stop_vk = STOP_KEYS.get(stop_key, 0x13)
            self.start_at = time.monotonic() + max(0, countdown_ms) / 1000.0
            self.state = "countdown" if countdown_ms > 0 else "recording"
        ready = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self.thread.start()
        ready.wait(3)
        return self.status()

    def stop(self):
        t = self.thread
        if t and t.is_alive() and self.thread_id:
            ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)  # WM_QUIT
            t.join(3)
        with self.lock:
            if self.state in ("countdown", "recording"):
                self.state = "done"
        return self.status()

    def _on_key(self, vk, scan, flags, t):
        if flags & 0x10:  # LLKHF_INJECTED: synthetic input (e.g. G HUB playing a macro) is not recorded
            with self.lock:
                self.ignored_injected += 1
            return
        up = bool(flags & 0x80)
        with self.lock:
            if self.state == "countdown":
                if time.monotonic() < self.start_at:
                    return
                self.state = "recording"
            if self.state != "recording":
                return
            if vk == self.stop_vk:
                if not up:
                    self.state = "done"
                    if self.thread_id:
                        ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)
                return
            code = scan_to_code(vk, scan, bool(flags & 0x01))
            if code is None:
                return
            if not up:
                if code in self.down:  # auto-repeat while held
                    return
                self.down.add(code)
            else:
                if code not in self.down:
                    # release of a key that was already down before recording started
                    return
                self.down.discard(code)
            self.events.append({"code": code, "down": not up, "t": t})
            if len(self.events) >= 5000:
                self.state = "done"
                ctypes.windll.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)

    def _run(self, ready):
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        LRESULT = ctypes.c_ssize_t

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        def proc(n_code, w_param, l_param):
            if n_code == 0:
                try:
                    kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    self._on_key(kb.vkCode, kb.scanCode, kb.flags, kb.time)
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._proc = HOOKPROC(proc)
        self.thread_id = kernel32.GetCurrentThreadId()
        hook = user32.SetWindowsHookExW(13, self._proc, kernel32.GetModuleHandleW(None), 0)  # WH_KEYBOARD_LL
        if not hook:
            with self.lock:
                self.state = "error"
                self.error = f"Couldn't install keyboard hook (error {ctypes.get_last_error()})."
            ready.set()
            return
        ready.set()
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass
        finally:
            user32.UnhookWindowsHookEx(hook)
            self.thread_id = None
            with self.lock:
                if self.state in ("countdown", "recording"):
                    self.state = "done"


RECORDER = GlobalRecorder()


# ----------------------------------------------------------------------------- HTTP

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "GHubMacroEditor/" + APP_VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _api_ok(self):
        return self._host_ok() and secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        u = urlparse(self.path)
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        if u.path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if u.path in ("/", "/index.html"):
            html = HTML.replace("__TOKEN__", TOKEN).replace("__IS_WIN__", "true" if IS_WIN else "false")
            return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if not self._api_ok():
            return self._send(403, {"error": "forbidden"})
        try:
            if u.path == "/api/state":
                return self._send(200, build_state(ARGS.db))
            if u.path == "/api/ghub":
                return self._send(200, {"running": ghub_running()})
            if u.path == "/api/record/status":
                since = int(parse_qs(u.query).get("since", ["0"])[0])
                return self._send(200, RECORDER.status(since))
        except Exception as e:
            return self._send(500, {"error": "server", "message": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._api_ok():
            return self._send(403, {"error": "forbidden"})
        try:
            body = self._body()
            if u.path == "/api/save":
                backup = save_macros(ARGS.db, body)
                return self._send(200, {"ok": True, "backup": backup, "state": build_state(ARGS.db)})
            if u.path == "/api/ghub/close":
                return self._send(200, close_ghub())
            if u.path == "/api/ghub/launch":
                return self._send(200, launch_ghub())
            if u.path == "/api/record/start":
                return self._send(200, RECORDER.start(body.get("stopKey", "Pause"),
                                                      int(body.get("countdownMs", 3000))))
            if u.path == "/api/record/stop":
                return self._send(200, RECORDER.stop())
        except SaveError as e:
            return self._send(e.status, e.payload)
        except Exception as e:
            return self._send(500, {"error": "server", "message": str(e)})
        return self._send(404, {"error": "not found"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = not IS_WIN  # on Windows SO_REUSEADDR would let two servers share a port


def main():
    global ARGS
    ap = argparse.ArgumentParser(description="Editor for Logitech G HUB macros")
    ap.add_argument("--db", default=default_db_path())
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--backup-dir", default=str(Path(__file__).resolve().parent / "gh_macro_backups"))
    ap.add_argument("--no-process-check", action="store_true")
    ARGS = ap.parse_args()

    if not Path(ARGS.db).exists():
        print(f"settings.db not found at {ARGS.db}\nUse --db to point at it.")
        sys.exit(1)
    build_state(ARGS.db)  # fail early if the format is unexpected

    try:
        srv = Server(("127.0.0.1", ARGS.port), Handler)
    except OSError:
        srv = Server(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"G Hub Macro Editor {APP_VERSION}")
    print(f"  settings.db : {ARGS.db}")
    print(f"  backups     : {ARGS.backup_dir}")
    print(f"  open        : {url}")
    print("Press Ctrl+C here to quit.")
    if not ARGS.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        RECORDER.stop() if IS_WIN else None
        srv.server_close()


HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>G Hub Macro Editor</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 16 16%22%3E%3Crect width=%2216%22 height=%2216%22 rx=%223%22 fill=%22%236a0018%22/%3E%3Ctext x=%228%22 y=%2212%22 font-size=%2210%22 text-anchor=%22middle%22 fill=%22white%22 font-family=%22sans-serif%22%3EM%3C/text%3E%3C/svg%3E">
<style>
  :root{
    --bg:#0b0b0d; --panel:#141418; --panel2:#1b1b21; --line:#2a2a33; --text:#e9e9ee; --muted:#9a9aa6;
    --chip:#6a0018; --chipHi:#8d0022; --accent:#00b4ff; --ok:#3ccf7a; --warn:#ffb020; --bad:#ff5a5a;
  }
  *{box-sizing:border-box}
  html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font:14px/1.4 "Segoe UI",system-ui,sans-serif}
  button,select,input{font:inherit;color:inherit}
  button{background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:6px 10px;cursor:pointer;white-space:nowrap}
  button:hover:not(:disabled){border-color:#4a4a58;background:#23232b}
  button:disabled{opacity:.4;cursor:default}
  button.primary{background:var(--accent);border-color:var(--accent);color:#001521;font-weight:600}
  button.primary:hover:not(:disabled){background:#33c4ff}
  button.danger:hover:not(:disabled){border-color:var(--bad);color:var(--bad)}
  input[type=number],input[type=text],select{background:#0f0f13;border:1px solid var(--line);border-radius:5px;padding:4px 6px}
  input.rng{width:68px}
  .app{display:grid;grid-template-columns:260px 1fr;grid-template-rows:auto 1fr;height:100%}
  header{grid-column:1/3;display:flex;align-items:center;gap:10px;padding:10px 14px;border-bottom:1px solid var(--line);background:var(--panel)}
  header h1{font-size:16px;margin:0 8px 0 0;font-weight:600}
  header .db{color:var(--muted);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
  .dirty{color:var(--warn);font-size:12px}
  aside{border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
  .side-actions{display:flex;flex-wrap:wrap;gap:6px;padding:10px;border-bottom:1px solid var(--line)}
  .side-actions button{padding:5px 8px;font-size:13px}
  #macroList{overflow:auto;flex:1;padding:6px}
  .mitem{padding:8px 10px;border-radius:6px;cursor:pointer;border:1px solid transparent;margin-bottom:4px}
  .mitem:hover{background:var(--panel2)}
  .mitem.active{background:#1f2630;border-color:#2f4a60}
  .mitem .n{font-weight:600}
  .mitem .s{color:var(--muted);font-size:12px}
  .mitem .new{color:var(--accent);font-size:11px;margin-left:6px}
  .mitem .mod{color:var(--warn);font-size:11px;margin-left:6px}
  main{display:flex;flex-direction:column;min-height:0;min-width:0}
  .mhead{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line)}
  .mhead input.name{font-size:17px;font-weight:600;width:280px;background:transparent;border:1px solid transparent}
  .mhead input.name:hover,.mhead input.name:focus{border-color:var(--line);background:#0f0f13}
  .tag{font-size:12px;padding:2px 8px;border-radius:10px;background:var(--panel2);border:1px solid var(--line);color:var(--muted)}
  .tag.assign{color:#9fd7ff;border-color:#24435a}
  .tabs{display:flex;gap:4px}
  .tabs button{padding:3px 10px;font-size:12px}
  .tabs button.on{border-color:var(--accent);color:var(--accent)}
  .toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:8px 16px;border-bottom:1px solid var(--line);background:#101014}
  .toolbar .grp{display:flex;align-items:center;gap:4px;padding-right:10px;margin-right:4px;border-right:1px solid var(--line)}
  .toolbar .grp:last-child{border-right:0}
  .toolbar .lbl{color:var(--muted);font-size:12px}
  .scope{color:var(--muted);font-size:12px;padding:4px 16px 0}
  #stepsWrap{flex:1;overflow:auto;padding:18px 16px 40px;position:relative}
  #band{position:absolute;border:1px solid var(--accent);background:rgba(0,180,255,.12);pointer-events:none;z-index:5;display:none}
  .step.dragging{opacity:.35}
  .dragghost{position:fixed;top:-100px;left:-100px;padding:6px 10px;background:#1c2b38;border:1px solid #2f6c94;border-radius:6px;color:#fff;font-size:13px;font-weight:600}
  #steps{display:flex;flex-wrap:wrap;align-items:center;row-gap:22px;column-gap:4px;min-height:80px}
  .step{display:flex;flex-direction:column;align-items:center;justify-content:center;padding:3px 4px;border-radius:6px;border:1px solid transparent;user-select:none}
  .step.sel{background:#1c2b38;border-color:#2f6c94}
  .step.dragover-l{box-shadow:inset 3px 0 0 var(--accent)}
  .step.dragover-r{box-shadow:inset -3px 0 0 var(--accent)}
  .kstep .chip{background:var(--chip);color:#fff;font-weight:600;font-size:13px;min-width:36px;height:34px;padding:0 10px;display:flex;align-items:center;justify-content:center;border-radius:4px;cursor:pointer}
  .kstep .chip:hover{background:var(--chipHi)}
  .kstep .arr{height:12px;font-size:11px;line-height:12px;color:#ddd;cursor:pointer;width:100%;text-align:center}
  .kstep .arr:hover{color:var(--accent)}
  .dstep{padding:3px 2px}
  .dstep input.dv{width:62px;text-align:center;font-weight:700;background:transparent;border:0;border-bottom:2px solid var(--muted);border-radius:0;padding:2px 0;-moz-appearance:textfield}
  .dstep input.dv::-webkit-outer-spin-button,.dstep input.dv::-webkit-inner-spin-button{-webkit-appearance:none;margin:0}
  .dstep input.dv:focus{outline:none;background:#0f0f13}
  .dstep .unit{font-size:11px;color:var(--muted)}
  .dstep.prime input.dv{border-bottom-color:var(--ok)}
  .dstep.prime .unit b{color:var(--ok)}
  .dstep.nonprime input.dv{border-bottom-color:var(--warn);color:#ffd27a}
  .dstep.nonprime .unit b{color:var(--warn)}
  .ostep .chip{background:#333;color:#ccc;padding:8px 10px;border-radius:4px;font-size:12px}
  .endcap{width:40px;height:60px;border-radius:6px}
  .endcap.dragover-l{box-shadow:inset 3px 0 0 var(--accent)}
  .empty{color:var(--muted);padding:30px 0}
  footer{border-top:1px solid var(--line);padding:8px 16px;background:var(--panel);font-size:13px;display:flex;flex-wrap:wrap;gap:16px;align-items:flex-start}
  footer .w{color:var(--warn)} footer .e{color:var(--bad)} footer .i{color:var(--muted)} footer .g{color:var(--ok)}
  #warnList{display:flex;flex-direction:column;gap:2px}
  .modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.6);display:flex;align-items:center;justify-content:center;z-index:50}
  .modal{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px 20px;width:min(720px,94vw);max-height:90vh;overflow:auto;box-shadow:0 10px 40px rgba(0,0,0,.6)}
  .modal h2{margin:0 0 12px;font-size:17px}
  .modal .row{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:10px 0}
  .modal .btns{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
  .modal label{display:inline-flex;align-items:center;gap:5px}
  .muted{color:var(--muted)}
  .small{font-size:12px}
  table.pat{border-collapse:collapse;width:100%;margin-top:8px}
  table.pat th,table.pat td{padding:5px 6px;border-bottom:1px solid var(--line);text-align:left;font-size:13px}
  .keybtn{min-width:70px;background:var(--chip);border-color:var(--chip);color:#fff;font-weight:600}
  .keybtn.unset{background:var(--panel2);border-color:var(--line);color:var(--muted);font-weight:400}
  #recLive{min-height:90px;max-height:220px;overflow:auto;background:#0e0e12;border:1px solid var(--line);border-radius:6px;padding:10px;display:flex;flex-wrap:wrap;gap:4px;align-items:center;font-size:12px}
  .rk{padding:3px 7px;border-radius:4px;background:var(--chip);color:#fff;font-weight:600}
  .rk.up{background:#3a0010;color:#ddd}
  .rd{color:var(--muted)}
  .recstate{font-size:20px;font-weight:700;margin:6px 0}
  .recstate.rec{color:var(--bad)}
  .toast{position:fixed;bottom:18px;right:18px;background:#1f2630;border:1px solid #2f4a60;color:var(--text);padding:10px 14px;border-radius:8px;z-index:60;max-width:520px;box-shadow:0 6px 20px rgba(0,0,0,.5)}
  .toast.err{background:#301818;border-color:#6a2a2a}
  .kbd{font-family:Consolas,monospace;font-size:12px;background:#222;border:1px solid #333;border-radius:3px;padding:0 4px}
  .help{color:var(--muted);font-size:12px;padding:0 16px 8px}
  .welcome ol{padding-left:20px;margin:8px 0} .welcome li{margin:6px 0}
  .welcome code{background:#0f0f13;border:1px solid var(--line);border-radius:4px;padding:1px 5px}
  .welcome .bigbtns{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0 6px}
  .welcome .bigbtns button{padding:9px 14px}
  .webonly{display:none} body.web .webonly{display:revert} body.web .serveronly{display:none}
</style>

</head>
<body class="server">
<div class="app">
  <header>
    <h1>G Hub Macro Editor</h1>
    <span class="db" id="dbPath"></span>
    <span class="dirty" id="dirtyFlag"></span>
    <button id="btnUndo" title="Undo (Ctrl+Z)">↶ Undo</button>
    <button id="btnRedo" title="Redo (Ctrl+Y)">↷ Redo</button>
    <button id="btnReload" title="Reload macros from settings.db">Reload</button>
    <button id="btnOpen" class="webonly" title="Open a different settings.db">Open…</button>
    <button id="btnLaunch" class="serveronly" title="Start G HUB">Launch G Hub</button>
    <button id="btnSave" class="primary">Save to G Hub</button>
  </header>

  <aside>
    <div class="side-actions">
      <button id="btnNew">+ New</button>
      <button id="btnDup">Duplicate</button>
      <button id="btnDel" class="danger">Delete</button>
      <button id="btnImport">Import</button>
      <button id="btnExport">Export</button>
      <button id="btnExportAll">Export all</button>
      <input type="file" id="fileImport" accept=".json,application/json" hidden multiple>
    </div>
    <div id="macroList"></div>
  </aside>

  <main id="main">
    <div class="mhead">
      <input class="name" id="mName" type="text" spellcheck="false">
      <span class="tag" id="mType"></span>
      <span class="tag" id="mApp"></span>
      <span id="mAssign"></span>
      <div class="tabs" id="seqTabs"></div>
    </div>
    <div class="toolbar">
      <div class="grp">
        <button id="addShort" title="Random prime in the short range (S)">+ Short</button>
        <input class="rng" type="number" id="shortMin"><span class="lbl">–</span><input class="rng" type="number" id="shortMax">
      </div>
      <div class="grp">
        <button id="addLong" title="Random prime in the long range (L)">+ Long</button>
        <input class="rng" type="number" id="longMin"><span class="lbl">–</span><input class="rng" type="number" id="longMax">
      </div>
      <div class="grp">
        <button id="addCustom" title="Random prime in the custom range (C)">+ Custom</button>
        <input class="rng" type="number" id="customMin"><span class="lbl">–</span><input class="rng" type="number" id="customMax">
      </div>
      <div class="grp">
        <button id="addPress" title="Key down + short delay + key up (K)">+ Key press</button>
        <button id="addDown">+ Key ▼</button>
        <button id="addUp">+ Key ▲</button>
      </div>
      <div class="grp">
        <button id="btnRecord" title="Record keystrokes (R)">● Record</button>
        <button id="btnPattern">Pattern…</button>
      </div>
    </div>
    <div class="toolbar">
      <div class="grp">
        <button id="btnFix" title="Snap delays to the nearest prime">Fix to nearest prime</button>
      </div>
      <div class="grp">
        <button id="btnRand" title="Nudge delays by a random amount, kept prime and without repeats">Randomize</button>
        <span class="lbl">±</span><input class="rng" type="number" id="randPct" min="1" max="50"><span class="lbl">%</span>
      </div>
      <div class="grp">
        <button id="btnSelAll" title="Ctrl+A">Select all</button>
        <button id="btnDupSel" title="Ctrl+D">Duplicate steps</button>
        <button id="btnDelSel" class="danger" title="Delete">Delete steps</button>
      </div>
      <div class="grp">
        <button id="btnCut" title="Ctrl+X">✂ Cut</button>
        <button id="btnCopy" title="Ctrl+C">Copy</button>
        <button id="btnPaste" title="Ctrl+V: pastes after the selection, or at the end">Paste</button>
        <span class="lbl" id="clipInfo"></span>
      </div>
    </div>
    <div class="scope" id="scope"></div>
    <div id="stepsWrap"><div id="steps"></div><div id="band"></div></div>
    <div class="help">Select: click a step, Shift+click to extend, or drag a box starting from empty space. Drag a selection to move it (the list scrolls when you hold it near the top or bottom edge). Ctrl+X / C / V to cut, copy and paste (paste goes after the selection). Double-click a key to change it; click its arrow to flip down/up.</div>
    <footer>
      <div id="stats"></div>
      <div id="warnList"></div>
    </footer>
  </main>
</div>

<script>
"use strict";
const TOKEN = "__TOKEN__";
const IS_WIN = __IS_WIN__;
const WEB = "server" === "web";
const CAN_REC_PC = !WEB && IS_WIN;

// ---------------------------------------------------------------- keys (KeyboardEvent.code -> [HID usage, G Hub display name])
const CODES = {};
(function(){
  const add=(code,hid,name)=>{CODES[code]=[hid,name]};
  "ABCDEFGHIJKLMNOPQRSTUVWXYZ".split("").forEach((c,i)=>add("Key"+c,4+i,c));
  "1234567890".split("").forEach((c,i)=>add("Digit"+c,30+i,c));
  [["Enter",40,"Enter"],["Escape",41,"Esc"],["Backspace",42,"Backspace"],["Tab",43,"Tab"],["Space",44,"Space"],
   ["Minus",45,"-"],["Equal",46,"="],["BracketLeft",47,"["],["BracketRight",48,"]"],["Backslash",49,"\\"],
   ["Semicolon",51,";"],["Quote",52,"'"],["Backquote",53,"`"],["Comma",54,","],["Period",55,"."],["Slash",56,"/"],
   ["CapsLock",57,"Caps Lock"],["PrintScreen",70,"Print Screen"],["ScrollLock",71,"Scroll Lock"],["Pause",72,"Pause"],
   ["Insert",73,"Insert"],["Home",74,"Home"],["PageUp",75,"Page Up"],["Delete",76,"Delete"],["End",77,"End"],
   ["PageDown",78,"Page Down"],["ArrowRight",79,"Right"],["ArrowLeft",80,"Left"],["ArrowDown",81,"Down"],["ArrowUp",82,"Up"],
   ["NumLock",83,"Num Lock"],["NumpadDivide",84,"Num /"],["NumpadMultiply",85,"Num *"],["NumpadSubtract",86,"Num -"],
   ["NumpadAdd",87,"Num +"],["NumpadEnter",88,"Num Enter"],["NumpadDecimal",99,"Num ."],["IntlBackslash",100,"\\ (ISO)"],
   ["ContextMenu",101,"Menu"],
   ["ControlLeft",224,"Ctrl"],["ShiftLeft",225,"Shift"],["AltLeft",226,"Alt"],["MetaLeft",227,"Win"],
   ["ControlRight",228,"Right Ctrl"],["ShiftRight",229,"Right Shift"],["AltRight",230,"Right Alt"],["MetaRight",231,"Right Win"]
  ].forEach(a=>add(...a));
  for(let i=1;i<=9;i++) add("Numpad"+i,88+i,"Num "+i);
  add("Numpad0",98,"Num 0");
  for(let i=1;i<=12;i++) add("F"+i,57+i,"F"+i);
  for(let i=13;i<=24;i++) add("F"+i,91+i,"F"+i);
})();
const HID_NAME = {}; for(const [c,[h,n]] of Object.entries(CODES)) if(!(h in HID_NAME)) HID_NAME[h]=n;
const keyName = k => (k && (k.displayName || HID_NAME[+k.hidUsage])) || ("HID " + (k && k.hidUsage));
const keyComp = (code, down) => {
  const [hid,name] = CODES[code];
  const kb = {displayName:name, hidUsage:String(hid)};
  if(down) kb.isDown = true;
  return {keyboard:kb};
};

// ---------------------------------------------------------------- primes
const isPrime = n => { if(!Number.isInteger(n) || n<2) return false; if(n%2===0) return n===2; for(let i=3;i*i<=n;i+=2) if(n%i===0) return false; return true; };
const primesIn = (lo,hi) => { const a=[]; for(let n=Math.max(2,Math.ceil(lo)); n<=Math.floor(hi); n++) if(isPrime(n)) a.push(n); return a; };
const nearestPrime = v => { v=Math.max(2,Math.round(v)); for(let d=0;;d++){ if(isPrime(v-d)) return v-d; if(isPrime(v+d)) return v+d; } };
const pick = a => a[Math.floor(Math.random()*a.length)];
function randomPrime(lo, hi, avoid=[]){
  let c = primesIn(lo,hi);
  const f = c.filter(x=>!avoid.includes(x)); if(f.length) c=f;
  return c.length ? pick(c) : nearestPrime((lo+hi)/2);
}

// ---------------------------------------------------------------- settings (ranges)
const DEFAULT_RANGES = {short:[50,130], long:[600,900], custom:[1000,1500], randPct:10};
let RANGES = JSON.parse(JSON.stringify(DEFAULT_RANGES));
try { const s = JSON.parse(localStorage.getItem("ghme.ranges")||"null"); if(s) Object.assign(RANGES,s); } catch(e){}
const saveRanges = () => { try { localStorage.setItem("ghme.ranges", JSON.stringify(RANGES)); } catch(e){} };
const range = kind => { const [a,b]=RANGES[kind]; return [Math.min(a,b), Math.max(a,b)]; };

// ---------------------------------------------------------------- state
const M = {macros:[], hashes:{}, loaded:{}, apps:[], profiles:[], assignments:{}, deleted:[], cur:null, seqKey:null, selA:null, selB:null, ghubVersion:"", db:""};
let undoStack=[], redoStack=[];
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const clone = o => JSON.parse(JSON.stringify(o));
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() :
  "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g,c=>{const r=Math.random()*16|0;return (c==="x"?r:(r&3|8)).toString(16)}));

async function api(path, body){
  if(WEB) return WEBAPI.call(path, body);
  const opt = {method: body===undefined ? "GET" : "POST", headers:{"X-Token":TOKEN}};
  if(body!==undefined){ opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(body); }
  const r = await fetch(path, opt);
  let data = {}; try { data = await r.json(); } catch(e){}
  return {status:r.status, ok:r.ok, data};
}

function snapshot(){ return JSON.stringify({macros:M.macros, deleted:M.deleted, cur:M.cur, seqKey:M.seqKey}); }
function pushUndo(){ undoStack.push(snapshot()); if(undoStack.length>300) undoStack.shift(); redoStack=[]; }
function restore(s){ const o=JSON.parse(s); M.macros=o.macros; M.deleted=o.deleted; M.cur=o.cur; M.seqKey=o.seqKey; M.selA=M.selB=null; renderAll(); }
function undo(){ if(!undoStack.length) return; redoStack.push(snapshot()); restore(undoStack.pop()); }
function redo(){ if(!redoStack.length) return; undoStack.push(snapshot()); restore(redoStack.pop()); }

const curCard = () => M.macros.find(c=>c.id===M.cur) || null;
const SEQ_LABEL = {toggleSequence:"Toggle", simpleSequence:"No repeat", pressSequence:"On press", heldSequence:"While holding", releaseSequence:"On release"};
function activeSeq(card){
  const s = card.macro.sequence;
  if(s.useToggleActions) return "toggleSequence";
  for(const k of ["simpleSequence","pressSequence","heldSequence","releaseSequence","toggleSequence"])
    if(s[k] && (s[k].components||[]).length) return k;
  return "simpleSequence";
}
function seqKeys(card){
  const s = card.macro.sequence, act = activeSeq(card);
  const ks = Object.keys(s).filter(k=>k.endsWith("Sequence") && s[k] && (s[k].components||[]).length);
  if(!ks.includes(act)) ks.unshift(act);
  return ks;
}
function macroType(card){
  const s = card.macro.sequence;
  if(s.useToggleActions) return "Toggle";
  const ks = seqKeys(card);
  if(ks.some(k=>["pressSequence","heldSequence","releaseSequence"].includes(k))) return "Sequence (press / hold / release)";
  return "No repeat";
}
function comps(){
  const c = curCard(); if(!c) return [];
  const s = c.macro.sequence;
  if(!s[M.seqKey] || typeof s[M.seqKey]!=="object") s[M.seqKey] = {};
  if(!Array.isArray(s[M.seqKey].components)) s[M.seqKey].components = [];
  return s[M.seqKey].components;
}
function selRange(){
  if(M.selA===null) return null;
  const n = comps().length; if(!n) return null;
  const lo=Math.max(0,Math.min(M.selA,M.selB)), hi=Math.min(n-1,Math.max(M.selA,M.selB));
  return lo<=hi ? [lo,hi] : null;
}
const insertPos = () => { const r=selRange(); return r ? r[1]+1 : comps().length; };
function setSel(a,b){ M.selA=a; M.selB=(b===undefined?a:b); }

function insertComps(list){
  if(!curCard()){ toast("Create or select a macro first.", true); return; }
  pushUndo();
  const p = insertPos();
  comps().splice(p, 0, ...list);
  setSel(p, p+list.length-1);
  renderAll(); scrollToSel();
}

// ---------------------------------------------------------------- dirty tracking
function changedMacros(){ return M.macros.filter(c => M.loaded[c.id] !== JSON.stringify(c)); }
function deletedLoaded(){ return M.deleted.filter(id => id in M.loaded); }
function isDirty(){ return changedMacros().length>0 || deletedLoaded().length>0; }

// ---------------------------------------------------------------- analysis
function roleOf(cs, i){
  for(let j=i-1;j>=0;j--) if(cs[j].keyboard) return cs[j].keyboard.hidUsage + (cs[j].keyboard.isDown ? ":hold" : ":gap");
  return "start";
}
function analyze(cs){
  let total=0, nonPrime=0, delays=0, keys=0; const warns=[]; const down=new Map();
  cs.forEach((c,i)=>{
    if(c.delay){ delays++; total+=c.delay.durationMs; if(!isPrime(c.delay.durationMs)) nonPrime++;
      if(i>0 && cs[i-1].delay) warns.push(["i",`Steps ${i} and ${i+1} are two delays in a row.`]); }
    else if(c.keyboard){ keys++; const h=c.keyboard.hidUsage, n=keyName(c.keyboard);
      if(c.keyboard.isDown){ if(down.has(h)) warns.push(["w",`${n} is pressed again at step ${i+1} without being released.`]); down.set(h,n); }
      else { if(!down.has(h)) warns.push(["w",`${n} is released at step ${i+1} but was never pressed.`]); down.delete(h); } }
  });
  for(const n of down.values()) warns.push(["e",`${n} is still held down at the end of the macro.`]);
  return {total, nonPrime, delays, keys, warns};
}
const fmtMs = ms => ms>=1000 ? (ms/1000).toFixed(ms>=10000?1:2)+" s" : ms+" ms";

// ---------------------------------------------------------------- rendering
function renderAll(){ renderList(); renderHead(); renderSteps(); renderFooter(); renderTop(); renderClipInfo(); }

function renderTop(){
  $("#dbPath").textContent = M.db + (M.ghubVersion ? `  ·  G HUB ${M.ghubVersion}` : "");
  const n = changedMacros().length + deletedLoaded().length;
  $("#dirtyFlag").textContent = n ? `● ${n} unsaved change${n>1?"s":""}` : "";
  $("#btnUndo").disabled = !undoStack.length; $("#btnRedo").disabled = !redoStack.length;
}

function assignText(id){
  return (M.assignments[id]||[]).map(a=>a.slot.replace(/_/g," ").replace(/\bg(\d+)\b/i,"G$1")).join(", ");
}

function renderList(){
  const el = $("#macroList");
  if(!M.macros.length){ el.innerHTML = `<div class="empty" style="padding:12px">No macros yet. Click <b>+ New</b> or <b>● Record</b>.</div>`; return; }
  el.innerHTML = M.macros.map(c=>{
    const s=c.macro.sequence, k=activeSeq(c), cs=(s[k]&&s[k].components)||[];
    const a=analyze(cs);
    const isNew = !(c.id in M.loaded), mod = !isNew && M.loaded[c.id]!==JSON.stringify(c);
    const as = assignText(c.id);
    return `<div class="mitem ${c.id===M.cur?"active":""}" data-id="${c.id}">
      <div class="n">${esc(c.name)}${isNew?'<span class="new">new</span>':""}${mod?'<span class="mod">edited</span>':""}</div>
      <div class="s">${macroType(c)} · ${cs.length} steps · ${fmtMs(a.total)}${as?" · "+esc(as):""}</div></div>`;
  }).join("");
}

function renderHead(){
  const c = curCard();
  $("#main").style.opacity = c ? 1 : .5;
  $("#mName").value = c ? c.name : "";
  $("#mName").disabled = !c;
  $("#mType").textContent = c ? macroType(c) : "No macro selected";
  const app = c && M.apps.find(a=>a.id===c.applicationId);
  $("#mApp").textContent = c ? "Profile app: " + (app ? app.name : (c.applicationId||"?")) : "";
  $("#mApp").style.display = c ? "" : "none";
  $("#mAssign").innerHTML = c && (M.assignments[c.id]||[]).length
    ? (M.assignments[c.id]).map(a=>`<span class="tag assign" title="${esc(a.profile)}">On ${esc(a.slot)}</span>`).join(" ")
    : (c ? `<span class="tag">Not assigned to a key (assign it in G HUB)</span>` : "");
  const tabs = $("#seqTabs");
  if(c){ const ks=seqKeys(c); tabs.innerHTML = ks.length>1 ? ks.map(k=>`<button data-k="${k}" class="${k===M.seqKey?"on":""}">${SEQ_LABEL[k]||k}</button>`).join("") : ""; }
  else tabs.innerHTML="";
  for(const k of ["short","long","custom"]){ $("#"+k+"Min").value=RANGES[k][0]; $("#"+k+"Max").value=RANGES[k][1]; }
  $("#randPct").value = RANGES.randPct;
  const r = selRange();
  $("#scope").textContent = !c ? "" : r
    ? `Selected steps ${r[0]+1}–${r[1]+1} (${r[1]-r[0]+1}). New steps are inserted after step ${r[1]+1}. Fix / Randomize apply to the selection.`
    : `Nothing selected: new steps go at the end; Fix / Randomize apply to the whole macro.`;
  for(const id of ["addShort","addLong","addCustom","addPress","addDown","addUp","btnPattern","btnFix","btnRand","btnSelAll","btnDupSel","btnDelSel","btnDup","btnDel","btnExport"])
    $("#"+id).disabled = !c;
  $("#btnDupSel").disabled = $("#btnDelSel").disabled = $("#btnCut").disabled = $("#btnCopy").disabled = !c || !r;
}

function renderSteps(){
  const el = $("#steps"); const c = curCard();
  if(!c){ el.innerHTML = `<div class="empty">Select a macro on the left, or create one.</div>`; return; }
  const cs = comps(); const r = selRange() || [-1,-2];
  if(!cs.length){ el.innerHTML = `<div class="empty">Empty macro. Add keys and delays with the buttons above, use <b>Pattern…</b>, or <b>● Record</b>.</div>`; return; }
  const parts = cs.map((s,i)=>{
    const sel = (i>=r[0] && i<=r[1]) ? " sel" : "";
    if(s.keyboard){
      const d = !!s.keyboard.isDown;
      return `<div class="step kstep${sel}" data-i="${i}" draggable="true" title="Step ${i+1}: ${esc(keyName(s.keyboard))} ${d?"down":"up"}">
        <div class="arr" data-flip="1">${d?"":"▲"}</div><div class="chip">${esc(keyName(s.keyboard))}</div><div class="arr" data-flip="1">${d?"▼":""}</div></div>`;
    }
    if(s.delay){
      const v = s.delay.durationMs, p = isPrime(v);
      return `<div class="step dstep${sel} ${p?"prime":"nonprime"}" data-i="${i}" draggable="true" title="Step ${i+1}: ${v} ms ${p?"(prime)":"(not prime)"}">
        <input class="dv" type="number" min="0" step="1" value="${v}"><div class="unit">ms <b>${p?"✓":"✗"}</b></div></div>`;
    }
    const k = Object.keys(s)[0] || "?";
    return `<div class="step ostep${sel}" data-i="${i}" draggable="true" title="${esc(JSON.stringify(s))}"><div class="chip">${esc(k)}</div></div>`;
  });
  parts.push(`<div class="endcap" data-end="1"></div>`);
  el.innerHTML = parts.join("");
}

function renderFooter(){
  const c = curCard();
  if(!c){ $("#stats").innerHTML=""; $("#warnList").innerHTML=""; return; }
  const a = analyze(comps());
  $("#stats").innerHTML = `${comps().length} steps · ${a.keys} key events · ${a.delays} delays · total ${fmtMs(a.total)}<br>` +
    (a.nonPrime ? `<span class="w">${a.nonPrime} delay${a.nonPrime>1?"s are":" is"} not prime</span>` : (a.delays ? `<span class="g">All delays are prime ✓</span>` : ""));
  const w = a.warns.slice(0,8).map(([t,m])=>`<div class="${t}">${t==="e"?"⚠ ":t==="w"?"⚠ ":"• "}${esc(m)}</div>`);
  if(a.warns.length>8) w.push(`<div class="i">…and ${a.warns.length-8} more</div>`);
  $("#warnList").innerHTML = w.join("");
}

function updateSelClasses(){
  const r = selRange() || [-1,-2];
  document.querySelectorAll("#steps .step").forEach(el=>{ const i=+el.dataset.i; el.classList.toggle("sel", i>=r[0] && i<=r[1]); });
  renderHead();
}
function scrollToSel(){ const r=selRange(); if(!r) return; const el=document.querySelector(`#steps .step[data-i="${r[1]}"]`); if(el) el.scrollIntoView({block:"nearest"}); }

// ---------------------------------------------------------------- step interactions
$("#steps").addEventListener("click", e=>{
  const st = e.target.closest(".step"); if(!st) return;
  const i = +st.dataset.i;
  if(e.target.dataset.flip && comps()[i].keyboard){
    pushUndo(); const kb=comps()[i].keyboard; if(kb.isDown) delete kb.isDown; else kb.isDown=true;
    setSel(i); renderAll(); return;
  }
  if(e.shiftKey && M.selA!==null) M.selB=i; else setSel(i);
  updateSelClasses();
});
$("#steps").addEventListener("dblclick", e=>{
  const st = e.target.closest(".kstep"); if(!st) return;
  const i = +st.dataset.i;
  pickKey("Change key", code=>{ pushUndo(); const old=comps()[i].keyboard; comps()[i]=keyComp(code, !!old.isDown); setSel(i); renderAll(); });
});
$("#steps").addEventListener("change", e=>{
  if(!e.target.classList.contains("dv")) return;
  const i = +e.target.closest(".step").dataset.i;
  let v = Math.round(Number(e.target.value));
  if(!Number.isFinite(v) || v<0) v=0; if(v>3600000) v=3600000;
  pushUndo(); comps()[i].delay.durationMs = v; setSel(i); renderAll();
});
$("#steps").addEventListener("keydown", e=>{
  if(e.target.classList.contains("dv") && e.key==="Enter") e.target.blur();
});
$("#steps").addEventListener("focusin", e=>{
  if(!e.target.classList.contains("dv")) return;
  const i = +e.target.closest(".step").dataset.i; const r=selRange();
  if(!(r && i>=r[0] && i<=r[1])){ setSel(i); updateSelClasses(); }
});

// drag & drop
let dragRange = null;
$("#steps").addEventListener("dragstart", e=>{
  const st = e.target.closest(".step"); if(!st) return;
  const i = +st.dataset.i; const r = selRange();
  dragRange = (r && i>=r[0] && i<=r[1]) ? r : [i,i];
  if(!(r && i>=r[0] && i<=r[1])){ setSel(i); updateSelClasses(); }
  e.dataTransfer.effectAllowed="move"; e.dataTransfer.setData("text/x-ghme-steps", String(i));
  const n = dragRange[1]-dragRange[0]+1;
  if(n>1){
    const g=document.createElement("div"); g.className="dragghost"; g.textContent=`Moving ${n} steps`; document.body.appendChild(g);
    e.dataTransfer.setDragImage(g, 10, 10); setTimeout(()=>g.remove(), 0);
  }
  requestAnimationFrame(()=>document.querySelectorAll("#steps .step").forEach(el=>{ const j=+el.dataset.i; if(j>=dragRange[0] && j<=dragRange[1]) el.classList.add("dragging"); }));
});
function clearDragMarks(){ document.querySelectorAll(".dragover-l,.dragover-r").forEach(x=>x.classList.remove("dragover-l","dragover-r")); }
function dropTarget(e){
  let st = e.target.closest(".step,.endcap");
  if(!st){ // over empty space: snap to the nearest step on the closest row
    let best=null, bd=Infinity;
    document.querySelectorAll("#steps .step, #steps .endcap").forEach(el=>{
      const b=el.getBoundingClientRect();
      const dy = e.clientY<b.top ? b.top-e.clientY : e.clientY>b.bottom ? e.clientY-b.bottom : 0;
      const dx = e.clientX<b.left ? b.left-e.clientX : e.clientX>b.right ? e.clientX-b.right : 0;
      const d = dy*10 + dx; if(d<bd){ bd=d; best=el; }
    });
    st = best;
  }
  if(!st) return null;
  if(st.dataset.end) return {el:st, idx:comps().length, side:"l"};
  const rect = st.getBoundingClientRect(); const right = e.clientX > rect.left + rect.width/2;
  return {el:st, idx:+st.dataset.i + (right?1:0), side: right?"r":"l"};
}
$("#stepsWrap").addEventListener("dragover", e=>{ if(!dragRange) return; const t=dropTarget(e); if(!t) return; e.preventDefault(); clearDragMarks(); t.el.classList.add("dragover-"+t.side); });
$("#stepsWrap").addEventListener("dragleave", e=>{ if(!$("#stepsWrap").contains(e.relatedTarget)) clearDragMarks(); });
$("#stepsWrap").addEventListener("drop", e=>{
  if(!dragRange) return; e.preventDefault(); clearDragMarks(); stopAutoScroll();
  const t = dropTarget(e); const [lo,hi] = dragRange; dragRange=null; if(!t) return;
  if(t.idx>=lo && t.idx<=hi+1) return;
  pushUndo(); const cs=comps(); const block=cs.splice(lo, hi-lo+1);
  const at = t.idx>hi ? t.idx-block.length : t.idx;
  cs.splice(at, 0, ...block); setSel(at, at+block.length-1); renderAll();
});
document.addEventListener("dragend", ()=>{ dragRange=null; clearDragMarks(); stopAutoScroll(); document.querySelectorAll(".step.dragging").forEach(x=>x.classList.remove("dragging")); });

// ---------------------------------------------------------------- toolbar actions
function recentDelays(n=3){ const cs=comps(), out=[]; for(let i=insertPos()-1;i>=0 && out.length<n;i--) if(cs[i].delay) out.push(cs[i].delay.durationMs); return out; }
function addDelay(kind){ const [lo,hi]=range(kind); insertComps([{delay:{durationMs:randomPrime(lo,hi,recentDelays())}}]); }
$("#addShort").onclick = ()=>addDelay("short");
$("#addLong").onclick = ()=>addDelay("long");
$("#addCustom").onclick = ()=>addDelay("custom");
for(const k of ["short","long","custom"]){
  for(const [j,s] of [[0,"Min"],[1,"Max"]]){
    $("#"+k+s).addEventListener("change", e=>{ const v=Math.max(0,Math.round(+e.target.value||0)); RANGES[k][j]=v; saveRanges(); renderHead(); });
  }
}
$("#randPct").addEventListener("change", e=>{ RANGES.randPct=Math.min(50,Math.max(1,Math.round(+e.target.value||10))); saveRanges(); renderHead(); });

$("#addPress").onclick = ()=>pickKey("Add key press", code=>{ const [lo,hi]=range("short"); insertComps([keyComp(code,true),{delay:{durationMs:randomPrime(lo,hi,recentDelays())}},keyComp(code,false)]); });
$("#addDown").onclick = ()=>pickKey("Add key down", code=>insertComps([keyComp(code,true)]));
$("#addUp").onclick = ()=>pickKey("Add key up", code=>insertComps([keyComp(code,false)]));

function scopeIdx(){ const cs=comps(), r=selRange(); const lo=r?r[0]:0, hi=r?r[1]:cs.length-1; const a=[]; for(let i=lo;i<=hi;i++) a.push(i); return a; }

$("#btnFix").onclick = ()=>{
  const cs=comps(); const idx=scopeIdx().filter(i=>cs[i].delay && !isPrime(cs[i].delay.durationMs));
  if(!idx.length){ toast("All delays in scope are already prime."); return; }
  pushUndo(); idx.forEach(i=>cs[i].delay.durationMs=nearestPrime(cs[i].delay.durationMs));
  renderAll(); toast(`Snapped ${idx.length} delay${idx.length>1?"s":""} to the nearest prime.`);
};

function classOf(v){
  for(const k of ["short","long","custom"]){ const [lo,hi]=range(k); if(v>=lo && v<=hi) return [lo,hi]; }
  return null;
}
function randomizeIdx(cs, idx, pct){
  const recent = {}; let n=0;
  for(const i of idx){
    if(!cs[i].delay) continue;
    const v = cs[i].delay.durationMs; const role = roleOf(cs,i);
    let lo = Math.max(2, Math.floor(v*(1-pct/100))), hi = Math.max(lo, Math.ceil(v*(1+pct/100)));
    if(hi-lo < 6){ lo=Math.max(2,v-3); hi=v+3; }
    const cls = classOf(v);
    if(cls){ lo=Math.max(lo,cls[0]); hi=Math.min(hi,cls[1]); if(lo>hi){ [lo,hi]=cls; } }
    const avoid = recent[role] || [];
    const nv = randomPrime(lo, hi, avoid.concat([v]));
    cs[i].delay.durationMs = nv;
    recent[role] = [nv].concat(avoid).slice(0,3);
    n++;
  }
  return n;
}
$("#btnRand").onclick = ()=>{
  const cs=comps(); const idx=scopeIdx();
  if(!idx.some(i=>cs[i].delay)){ toast("No delays in scope."); return; }
  pushUndo(); const n=randomizeIdx(cs, idx, RANGES.randPct); renderAll();
  toast(`Randomized ${n} delay${n>1?"s":""} by up to ±${RANGES.randPct}% (all prime, no repeats in a row).`);
};
$("#btnSelAll").onclick = ()=>{ const n=comps().length; if(n){ setSel(0,n-1); updateSelClasses(); } };
function deleteSel(){
  const r=selRange(); if(!r) return; pushUndo(); comps().splice(r[0], r[1]-r[0]+1);
  if(r[0]>0) setSel(r[0]-1); else M.selA=M.selB=null;
  renderAll();
}
function dupSel(){ const r=selRange(); if(!r) return; const block=clone(comps().slice(r[0],r[1]+1)); insertComps(block); }
$("#btnDelSel").onclick = deleteSel;
$("#btnDupSel").onclick = dupSel;

// ---------------------------------------------------------------- clipboard (cut / copy / paste steps)
// Kept in the editor (works across macros) and also put on the system clipboard as JSON,
// so steps can be pasted into another editor window too.
let CLIP = null;
const CLIP_FORMAT = "gh-macro-editor/steps";
function clipText(steps){ return JSON.stringify({format:CLIP_FORMAT, steps}); }
function parseClip(text){
  try { const o=JSON.parse(text);
    if(o && o.format===CLIP_FORMAT && Array.isArray(o.steps)) return o.steps;
    if(Array.isArray(o) && o.length && o.every(x=>x && (x.keyboard || x.delay))) return o;
  } catch(e){}
  return null;
}
function setClip(steps){
  CLIP = clone(steps);
  try { navigator.clipboard && navigator.clipboard.writeText(clipText(CLIP)).catch(()=>{}); } catch(e){}
  renderClipInfo();
}
function renderClipInfo(){ $("#clipInfo").textContent = CLIP ? `Clipboard: ${CLIP.length} step${CLIP.length>1?"s":""}` : ""; $("#btnPaste").disabled = !CLIP || !curCard(); }
function copySel(){ const r=selRange(); if(!r){ toast("Select some steps first."); return false; } setClip(comps().slice(r[0],r[1]+1)); toast(`Copied ${r[1]-r[0]+1} step${r[1]>r[0]?"s":""}.`); return true; }
function cutSel(){ const r=selRange(); if(!r){ toast("Select some steps first."); return false; } setClip(comps().slice(r[0],r[1]+1)); deleteSel(); toast(`Cut ${r[1]-r[0]+1} step${r[1]>r[0]?"s":""}. Select where they should go and paste.`); return true; }
function pasteSteps(steps){
  if(!steps || !steps.length){ toast("Nothing to paste.", true); return; }
  insertComps(clone(steps)); toast(`Pasted ${steps.length} step${steps.length>1?"s":""}.`);
}
$("#btnCopy").onclick = copySel;
$("#btnCut").onclick = cutSel;
$("#btnPaste").onclick = ()=>pasteSteps(CLIP);
const typingTarget = el => { const t=(el && el.tagName||"").toLowerCase(); return t==="input"||t==="textarea"||t==="select"; };
document.addEventListener("copy", e=>{
  if(typingTarget(e.target) || $("#modalBg") || !curCard()) return;
  const r=selRange(); if(!r) return;
  e.preventDefault(); const steps=comps().slice(r[0],r[1]+1);
  e.clipboardData.setData("text/plain", clipText(steps)); CLIP=clone(steps); renderClipInfo();
  toast(`Copied ${steps.length} step${steps.length>1?"s":""}.`);
});
document.addEventListener("cut", e=>{
  if(typingTarget(e.target) || $("#modalBg") || !curCard()) return;
  const r=selRange(); if(!r) return;
  e.preventDefault(); const steps=comps().slice(r[0],r[1]+1);
  e.clipboardData.setData("text/plain", clipText(steps)); CLIP=clone(steps); renderClipInfo();
  deleteSel(); toast(`Cut ${steps.length} step${steps.length>1?"s":""}. Select where they should go and paste.`);
});
document.addEventListener("paste", e=>{
  if(typingTarget(e.target) || $("#modalBg") || !curCard()) return;
  e.preventDefault();
  const fromSys = parseClip(e.clipboardData.getData("text/plain"));
  pasteSteps(fromSys || CLIP);
});

// ---------------------------------------------------------------- auto-scroll (used while dragging steps or a selection box)
const AS = {speed:0, raf:null, onScroll:null};
function autoScrollAt(clientY){
  const r = $("#stepsWrap").getBoundingClientRect(), edge = 70; let s = 0;
  if(clientY < r.top + edge) s = -((r.top + edge) - clientY) / edge * 22;
  else if(clientY > r.bottom - edge) s = (clientY - (r.bottom - edge)) / edge * 22;
  AS.speed = Math.max(-45, Math.min(45, Math.round(s)));
  if(AS.speed && !AS.raf) AS.raf = requestAnimationFrame(asTick);
}
function asTick(){
  if(!AS.speed){ AS.raf=null; return; }
  const w=$("#stepsWrap"), before=w.scrollTop; w.scrollTop += AS.speed;
  if(w.scrollTop!==before && AS.onScroll) AS.onScroll();
  AS.raf = requestAnimationFrame(asTick);
}
function stopAutoScroll(){ AS.speed=0; AS.onScroll=null; }
document.addEventListener("dragover", e=>{ if(dragRange) autoScrollAt(e.clientY); });

// ---------------------------------------------------------------- drag a box to select
const BAND = {on:false, moved:false, x0:0, y0:0, lastX:0, lastY:0, base:null};
$("#stepsWrap").addEventListener("mousedown", e=>{
  if(e.button!==0 || e.target.closest(".step") || !curCard()) return;
  const w=$("#stepsWrap"), r=w.getBoundingClientRect();
  if(e.clientX > r.left + w.clientWidth || e.clientY > r.top + w.clientHeight) return; // on the scrollbar
  e.preventDefault();
  Object.assign(BAND, {on:true, moved:false, x0:e.clientX - r.left + w.scrollLeft, y0:e.clientY - r.top + w.scrollTop,
    lastX:e.clientX, lastY:e.clientY, base: e.shiftKey ? selRange() : null});
});
function updateBand(){
  const w=$("#stepsWrap"), r=w.getBoundingClientRect(), band=$("#band");
  const x1=BAND.lastX - r.left + w.scrollLeft, y1=BAND.lastY - r.top + w.scrollTop;
  const L=Math.min(BAND.x0,x1), T=Math.min(BAND.y0,y1), W=Math.abs(x1-BAND.x0), H=Math.abs(y1-BAND.y0);
  Object.assign(band.style, {display:"block", left:L+"px", top:T+"px", width:W+"px", height:H+"px"});
  // steps touched by the box (in the same coordinate space)
  let lo=Infinity, hi=-Infinity;
  document.querySelectorAll("#steps .step").forEach(el=>{
    const b=el.getBoundingClientRect();
    const bl=b.left - r.left + w.scrollLeft, bt=b.top - r.top + w.scrollTop;
    if(bl < L+W && bl+b.width > L && bt < T+H && bt+b.height > T){ const i=+el.dataset.i; lo=Math.min(lo,i); hi=Math.max(hi,i); }
  });
  if(BAND.base && lo!==Infinity){ lo=Math.min(lo,BAND.base[0]); hi=Math.max(hi,BAND.base[1]); }
  if(lo===Infinity){ if(BAND.base) setSel(BAND.base[0],BAND.base[1]); else M.selA=M.selB=null; }
  else setSel(lo,hi);
  updateSelClasses();
}
window.addEventListener("mousemove", e=>{
  if(!BAND.on) return;
  BAND.lastX=e.clientX; BAND.lastY=e.clientY;
  if(!BAND.moved){ const w=$("#stepsWrap"), r=w.getBoundingClientRect();
    if(Math.hypot(e.clientX-r.left+w.scrollLeft-BAND.x0, e.clientY-r.top+w.scrollTop-BAND.y0) < 4) return; BAND.moved=true; }
  AS.onScroll = updateBand; autoScrollAt(e.clientY); updateBand();
});
window.addEventListener("mouseup", ()=>{
  if(!BAND.on) return;
  BAND.on=false; stopAutoScroll(); $("#band").style.display="none";
  if(!BAND.moved){ M.selA=M.selB=null; updateSelClasses(); }
  BAND.justBanded = BAND.moved;
});

$("#seqTabs").addEventListener("click", e=>{ const b=e.target.closest("button"); if(!b) return; M.seqKey=b.dataset.k; M.selA=M.selB=null; renderAll(); });
$("#mName").addEventListener("change", e=>{ const c=curCard(); if(!c) return; const v=e.target.value.trim(); if(!v){ e.target.value=c.name; return; } pushUndo(); c.name=v; renderAll(); });

// ---------------------------------------------------------------- macro list actions
$("#macroList").addEventListener("click", e=>{ const it=e.target.closest(".mitem"); if(!it) return; selectMacro(it.dataset.id); });
function selectMacro(id){ M.cur=id; const c=curCard(); M.seqKey = c ? activeSeq(c) : null; M.selA=M.selB=null; renderAll(); }
function defaultAppId(){ const d=M.apps.find(a=>/desktop/i.test(a.name)); return d ? d.id : (M.apps[0] && M.apps[0].id); }
function uniqueName(n){ const names=new Set(M.macros.map(c=>c.name)); if(!names.has(n)) return n; for(let i=2;;i++){ const t=`${n} (${i})`; if(!names.has(t)) return t; } }
function newCard(name, appId, cs=[]){
  return {applicationId:appId, attribute:"MACRO_PLAYBACK", id:uuid(),
    macro:{sequence:{defaultDelay:50, heldSequence:{}, pressSequence:{}, releaseSequence:{}, showUpDown:true,
      simpleSequence:{}, toggleSequence:{components:cs}, useToggleActions:true}, type:"SEQUENCE"}, name};
}
function addMacro(card){ pushUndo(); M.macros.push(card); selectMacro(card.id); }

$("#btnNew").onclick = ()=>{
  const opts = M.apps.map(a=>`<option value="${a.id}" ${a.id===defaultAppId()?"selected":""}>${esc(a.name)}</option>`).join("");
  const m = modal(`<h2>New toggle macro</h2>
    <div class="row"><label>Name <input type="text" id="nmName" value="${esc(uniqueName("New macro"))}" style="width:260px"></label></div>
    <div class="row"><label>Profile app <select id="nmApp">${opts}</select></label></div>
    <div class="muted small">The macro is created as a Toggle macro (press once to start looping, press again to stop). Assign it to a key in G HUB after saving.</div>
    <div class="btns"><button data-x>Cancel</button><button class="primary" id="nmOk">Create</button></div>`);
  const ok = ()=>{ const n=m.querySelector("#nmName").value.trim()||"New macro"; addMacro(newCard(uniqueName(n), m.querySelector("#nmApp").value)); closeModal(); };
  m.querySelector("#nmOk").onclick = ok;
  m.querySelector("#nmName").addEventListener("keydown", e=>{ if(e.key==="Enter") ok(); });
  m.querySelector("#nmName").select();
};
$("#btnDup").onclick = ()=>{ const c=curCard(); if(!c) return; const d=clone(c); d.id=uuid(); d.name=uniqueName(c.name+" (copy)"); addMacro(d); };
$("#btnDel").onclick = async ()=>{
  const c=curCard(); if(!c) return;
  const as = assignText(c.id);
  if(!await confirmBox("Delete macro", `Delete <b>${esc(c.name)}</b>?${as?`<br><br>It's assigned to <b>${esc(as)}</b>; that assignment will be removed too.`:""}<br><br>Nothing changes in G HUB until you click Save.`, "Delete")) return;
  pushUndo(); M.macros=M.macros.filter(x=>x.id!==c.id); if(c.id in M.loaded) M.deleted.push(c.id);
  M.cur = M.macros[0] ? M.macros[0].id : null; selectMacro(M.cur);
};

// import / export
const safeFile = s => (s||"macro").replace(/[^\p{L}\p{N} ._-]+/gu,"").trim() || "macro";
function download(name, obj){
  const blob = new Blob([JSON.stringify(obj,null,2)], {type:"application/json"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name; document.body.appendChild(a); a.click();
  setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 500);
}
const exportWrap = cards => ({format:"gh-macro-editor", version:1, exported:new Date().toISOString(), macros:cards.map(clone)});
$("#btnExport").onclick = ()=>{ const c=curCard(); if(c) download(safeFile(c.name)+".ghmacro.json", exportWrap([c])); };
$("#btnExportAll").onclick = ()=>{ if(!M.macros.length){ toast("No macros to export."); return; } download("all-macros.ghmacro.json", exportWrap(M.macros)); };
$("#btnImport").onclick = ()=>$("#fileImport").click();
$("#fileImport").addEventListener("change", async e=>{
  const files=[...e.target.files]; e.target.value=""; const added=[];
  for(const f of files){
    try{
      const o = JSON.parse(await f.text());
      let cards = [];
      if(o && o.format==="gh-macro-editor" && Array.isArray(o.macros)) cards=o.macros;
      else if(o && o.attribute==="MACRO_PLAYBACK") cards=[o];
      else if(Array.isArray(o) && o.every(x=>x && (x.keyboard||x.delay))) cards=[newCard(f.name.replace(/\.json$/i,"").replace(/\.ghmacro$/i,""), defaultAppId(), o)];
      else throw new Error("not a macro file");
      for(const c0 of cards){
        const c = clone(c0);
        if(!c.macro || !c.macro.sequence) throw new Error("macro has no sequence");
        c.id = uuid(); delete c.readOnly; delete c.category; c.attribute="MACRO_PLAYBACK"; c.macro.type="SEQUENCE";
        if(!M.apps.some(a=>a.id===c.applicationId)) c.applicationId = defaultAppId();
        c.name = uniqueName(c.name || "Imported macro");
        added.push(c);
      }
    } catch(err){ toast(`Couldn't import ${f.name}: ${err.message}`, true); }
  }
  if(added.length){ pushUndo(); M.macros.push(...added); selectMacro(added[0].id); toast(`Imported ${added.length} macro${added.length>1?"s":""}.`); }
});

// ---------------------------------------------------------------- modal helpers
function modal(html){
  closeModal();
  const bg = document.createElement("div"); bg.className="modal-bg"; bg.id="modalBg";
  bg.innerHTML = `<div class="modal">${html}</div>`;
  document.body.appendChild(bg);
  bg.querySelectorAll("[data-x]").forEach(b=>b.onclick=closeModal);
  return bg.querySelector(".modal");
}
function closeModal(){ const m=$("#modalBg"); if(m){ if(m._onclose) m._onclose(); m.remove(); } }
function confirmBox(title, html, okLabel="OK"){
  return new Promise(res=>{
    const m = modal(`<h2>${esc(title)}</h2><div>${html}</div><div class="btns"><button id="cbNo">Cancel</button><button class="primary" id="cbOk">${esc(okLabel)}</button></div>`);
    const bg = $("#modalBg");
    m.querySelector("#cbOk").onclick=()=>{ bg._onclose=null; closeModal(); res(true); };
    m.querySelector("#cbNo").onclick=()=>{ bg._onclose=null; closeModal(); res(false); };
    bg._onclose = ()=>res(false);
  });
}
let toastTimer=null;
function toast(msg, err=false){
  let t=$("#toast"); if(!t){ t=document.createElement("div"); t.id="toast"; document.body.appendChild(t); }
  t.className = "toast"+(err?" err":""); t.innerHTML = esc(msg); t.style.display="";
  clearTimeout(toastTimer); toastTimer=setTimeout(()=>t.style.display="none", err?8000:4000);
}

const KEY_OPTIONS = Object.entries(CODES).sort((a,b)=>a[1][0]-b[1][0]).map(([c,[h,n]])=>`<option value="${c}">${esc(n)}</option>`).join("");
function pickKey(title, cb){
  const m = modal(`<h2>${esc(title)}</h2>
    <div class="recstate" style="font-size:16px">Press a key…</div>
    <div class="row muted small">Or pick it from the list (for keys the browser can't capture, like Win or Print Screen):</div>
    <div class="row"><select id="pkSel">${KEY_OPTIONS}</select><button id="pkOk">Use this key</button></div>
    <div class="btns"><button data-x>Cancel</button></div>`);
  const h = e=>{ if(!CODES[e.code]) return; e.preventDefault(); e.stopPropagation(); window.removeEventListener("keydown",h,true); closeModal(); cb(e.code); };
  window.addEventListener("keydown", h, true);
  $("#modalBg")._onclose = ()=>window.removeEventListener("keydown",h,true);
  m.querySelector("#pkSel").addEventListener("keydown", e=>e.stopPropagation(), true);
  m.querySelector("#pkOk").onclick = ()=>{ const c=m.querySelector("#pkSel").value; window.removeEventListener("keydown",h,true); closeModal(); cb(c); };
}

// ---------------------------------------------------------------- pattern builder
let patRows = [{code:null, hold:"long", gap:"short"}];
$("#btnPattern").onclick = ()=>{
  const kindOpts = v => ["short","long","custom"].map(k=>`<option value="${k}" ${k===v?"selected":""}>${k[0].toUpperCase()+k.slice(1)} (${range(k).join("–")})</option>`).join("");
  const m = modal(`<h2>Pattern builder</h2>
    <div class="muted small">Each row is: key down → hold delay → key up → gap delay. The rows repeat in order. Every delay is a random prime from its range, and the same slot never gets the same value twice in a row.</div>
    <table class="pat"><thead><tr><th>#</th><th>Key</th><th>Hold</th><th>Gap after</th><th></th></tr></thead><tbody id="patBody"></tbody></table>
    <div class="row"><button id="patAdd">+ Add row</button></div>
    <div class="row"><label>Repeat <input type="number" id="patRep" min="1" max="500" value="${patRows._rep||10}" style="width:70px"> times</label>
      <label><input type="radio" name="patMode" value="insert" checked> Insert at cursor</label>
      <label><input type="radio" name="patMode" value="replace"> Replace whole macro</label></div>
    <div class="muted small" id="patInfo"></div>
    <div class="btns"><button data-x>Cancel</button><button class="primary" id="patGo">Generate</button></div>`);
  const body = m.querySelector("#patBody");
  const draw = ()=>{
    body.innerHTML = patRows.map((r,i)=>`<tr data-i="${i}"><td>${i+1}</td>
      <td><button class="keybtn ${r.code?"":"unset"}" data-k>${r.code?esc(CODES[r.code][1]):"Set key"}</button></td>
      <td><select data-f="hold">${kindOpts(r.hold)}</select></td>
      <td><select data-f="gap">${kindOpts(r.gap)}</select></td>
      <td><button class="danger" data-rm ${patRows.length<2?"disabled":""}>✕</button></td></tr>`).join("");
    const rep = Math.max(1, +m.querySelector("#patRep").value||1);
    m.querySelector("#patInfo").textContent = `${patRows.length*4*rep} steps will be generated.`;
  };
  body.addEventListener("change", e=>{ const tr=e.target.closest("tr"); if(e.target.dataset.f) patRows[+tr.dataset.i][e.target.dataset.f]=e.target.value; });
  body.addEventListener("click", e=>{
    const tr=e.target.closest("tr"); if(!tr) return; const i=+tr.dataset.i;
    if(e.target.dataset.rm!==undefined){ patRows.splice(i,1); draw(); }
    if(e.target.dataset.k!==undefined){
      // inline key capture without closing this modal
      e.target.textContent="Press a key…";
      const h = ev=>{ if(!CODES[ev.code]) return; ev.preventDefault(); ev.stopPropagation(); window.removeEventListener("keydown",h,true); patRows[i].code=ev.code; draw(); };
      window.addEventListener("keydown", h, true);
    }
  });
  m.querySelector("#patAdd").onclick = ()=>{ patRows.push({code:null, hold:"long", gap:"short"}); draw(); };
  m.querySelector("#patRep").addEventListener("input", draw);
  m.querySelector("#patGo").onclick = ()=>{
    if(patRows.some(r=>!r.code)){ toast("Set a key on every row first.", true); return; }
    const rep = Math.min(500, Math.max(1, Math.round(+m.querySelector("#patRep").value||1)));
    patRows._rep = rep;
    const out=[], last={};
    for(let n=0;n<rep;n++) patRows.forEach((r,i)=>{
      const hr=range(r.hold), gr=range(r.gap);
      const hv=randomPrime(hr[0],hr[1],last["h"+i]||[]), gv=randomPrime(gr[0],gr[1],last["g"+i]||[]);
      last["h"+i]=[hv].concat(last["h"+i]||[]).slice(0,2); last["g"+i]=[gv].concat(last["g"+i]||[]).slice(0,2);
      out.push(keyComp(r.code,true),{delay:{durationMs:hv}},keyComp(r.code,false),{delay:{durationMs:gv}});
    });
    const mode = m.querySelector('input[name=patMode]:checked').value;
    closeModal();
    if(mode==="replace"){ pushUndo(); comps().splice(0, comps().length, ...out); M.selA=M.selB=null; renderAll(); }
    else insertComps(out);
    toast(`Generated ${out.length} steps.`);
  };
  draw();
};

// ---------------------------------------------------------------- recorder
const REC = {state:"idle", source:"tab", events:[], down:new Set(), stopKey:"Pause", timer:null, poll:null, since:0, countdownEnd:0};
function recSettings(){ try { return JSON.parse(localStorage.getItem("ghme.rec")||"{}"); } catch(e){ return {}; } }
function saveRecSettings(o){ try { localStorage.setItem("ghme.rec", JSON.stringify(o)); } catch(e){} }

$("#btnRecord").onclick = openRecorder;
function openRecorder(){
  const s = Object.assign({source:"tab", countdown:3000, stopKey:"Pause", snap:true, release:true, target: curCard()?"insert":"new"}, recSettings());
  if(!CAN_REC_PC && s.source==="pc") s.source="tab";
  if(!curCard() && s.target!=="new") s.target="new";
  const m = modal(`<h2>Record keystrokes</h2>
    <div class="row"><b>Record from:</b>
      <label><input type="radio" name="rsrc" value="tab" ${s.source==="tab"?"checked":""}> This editor window</label>
      <label title="${CAN_REC_PC?"":(WEB?"Only in the desktop version (gh_macro_editor.py)":"Only available on Windows")}"><input type="radio" name="rsrc" value="pc" ${s.source==="pc"?"checked":""} ${CAN_REC_PC?"":"disabled"}> Anywhere on my PC (e.g. in game)${WEB?' <span class="muted small">(desktop version only)</span>':""}</label></div>
    <div class="row"><label>Countdown <select id="rCount">${[0,3000,5000,10000].map(v=>`<option value="${v}" ${v===s.countdown?"selected":""}>${v/1000} s</option>`).join("")}</select></label>
      <label>Stop key <select id="rStop"><option value="Pause" ${s.stopKey==="Pause"?"selected":""}>Pause/Break</option><option value="ScrollLock" ${s.stopKey==="ScrollLock"?"selected":""}>Scroll Lock</option></select></label></div>
    <div class="row"><label><input type="checkbox" id="rSnap" ${s.snap?"checked":""}> Snap recorded delays to the nearest prime</label>
      <label><input type="checkbox" id="rRel" ${s.release?"checked":""}> Release keys still held at the end</label></div>
    <div class="row"><b>Put it:</b>
      <label><input type="radio" name="rtgt" value="new" ${s.target==="new"?"checked":""}> In a new macro</label>
      <label><input type="radio" name="rtgt" value="insert" ${s.target==="insert"?"checked":""} ${curCard()?"":"disabled"}> Insert into this macro at the cursor</label>
      <label><input type="radio" name="rtgt" value="replace" ${s.target==="replace"?"checked":""} ${curCard()?"":"disabled"}> Replace this macro's steps</label></div>
    <div class="recstate" id="recState">Ready</div>
    <div class="muted small" id="recHint"></div>
    <div id="recLive"></div>
    <div class="btns"><button id="rClose">Close</button><button id="rStart" class="primary">● Start recording</button><button id="rStopBtn" disabled>■ Stop</button><button id="rUse" class="primary" disabled>Use recording</button></div>`);
  const hint = ()=>{
    const src = m.querySelector('input[name=rsrc]:checked').value;
    m.querySelector("#recHint").innerHTML = src==="pc"
      ? `Records keys pressed in any window, so you can switch to your game. Press <span class="kbd">${m.querySelector("#rStop").selectedOptions[0].text}</span> to stop. Keys typed by G HUB's own macro playback are ignored.`
      : `Keep this window focused while you type. Click Stop or press <span class="kbd">${m.querySelector("#rStop").selectedOptions[0].text}</span> to finish. Browser shortcuts like Ctrl+W / Ctrl+T can't be blocked here; use "Anywhere on my PC" for those.`;
  };
  m.addEventListener("change", hint); hint();
  m.querySelector("#rStart").onclick = ()=>startRec(m);
  m.querySelector("#rStopBtn").onclick = ()=>stopRec();
  m.querySelector("#rClose").onclick = ()=>{ stopRec(true); closeModal(); };
  m.querySelector("#rUse").onclick = ()=>useRecording(m);
  $("#modalBg")._onclose = ()=>stopRec(true);
  REC.events=[]; REC.state="idle"; renderRecLive();
}
function readRecForm(m){
  const o = {source:m.querySelector('input[name=rsrc]:checked').value, countdown:+m.querySelector("#rCount").value,
    stopKey:m.querySelector("#rStop").value, snap:m.querySelector("#rSnap").checked, release:m.querySelector("#rRel").checked,
    target:m.querySelector('input[name=rtgt]:checked').value};
  saveRecSettings(o); return o;
}
function setRecUI(){
  const m=$("#modalBg"); if(!m) return;
  const st=m.querySelector("#recState"); if(!st) return;
  const live = REC.state==="countdown"||REC.state==="recording";
  m.querySelector("#rStart").disabled = live;
  m.querySelector("#rStopBtn").disabled = !live;
  m.querySelector("#rUse").disabled = live || !REC.events.length;
  m.querySelectorAll("input,select").forEach(x=>{ if(x.id!=="rSnap" && x.id!=="rRel" && x.name!=="rtgt") x.disabled = live || (x.value==="pc" && !CAN_REC_PC); });
  st.className = "recstate" + (REC.state==="recording"?" rec":"");
  if(REC.state==="countdown") st.textContent = `Starting in ${Math.max(0,Math.ceil((REC.countdownEnd-performance.now())/1000))}…`;
  else if(REC.state==="recording") st.textContent = `● Recording… ${REC.events.length} key events`;
  else if(REC.state==="done") st.textContent = REC.events.length ? `Done: ${REC.events.length} key events recorded` : "Done: nothing was recorded";
  else if(REC.state==="error") st.textContent = "Error";
  else st.textContent = "Ready";
}
function renderRecLive(){
  const el=$("#recLive"); if(!el) return;
  const ev=REC.events; const from=Math.max(0, ev.length-80); const parts=[];
  if(from>0) parts.push(`<span class="rd">… ${from} earlier events</span>`);
  for(let i=from;i<ev.length;i++){
    if(i>0) parts.push(`<span class="rd">${Math.round(ev[i].t-ev[i-1].t)}ms</span>`);
    parts.push(`<span class="rk ${ev[i].down?"":"up"}">${esc(CODES[ev[i].code][1])} ${ev[i].down?"▼":"▲"}</span>`);
  }
  el.innerHTML = parts.join(" ") || `<span class="muted">Recorded keys appear here.</span>`;
  el.scrollTop = el.scrollHeight;
  setRecUI();
}
function tabKey(e){
  if(REC.source!=="tab") return;
  if(REC.state==="countdown"){ e.preventDefault(); e.stopPropagation(); return; }
  if(REC.state!=="recording") return;
  e.preventDefault(); e.stopPropagation();
  if(!CODES[e.code]) return;
  if(e.code===REC.stopKey){ if(e.type==="keydown") stopRec(); return; }
  const down = e.type==="keydown";
  if(down){ if(e.repeat || REC.down.has(e.code)) return; REC.down.add(e.code); }
  else { if(!REC.down.has(e.code)) return; REC.down.delete(e.code); }
  REC.events.push({code:e.code, down, t:e.timeStamp});
  renderRecLive();
}
window.addEventListener("keydown", tabKey, true);
window.addEventListener("keyup", tabKey, true);
window.addEventListener("blur", ()=>{ if(REC.source==="tab" && REC.state==="recording") toast("The editor lost focus; key presses outside it aren't recorded in this mode.", true); });

async function startRec(m){
  const o = readRecForm(m);
  REC.source=o.source; REC.stopKey=o.stopKey; REC.events=[]; REC.down=new Set(); REC.since=0;
  if(o.source==="pc"){
    const r = await api("/api/record/start", {stopKey:o.stopKey, countdownMs:o.countdown});
    if(!r.ok){ REC.state="error"; setRecUI(); toast(r.data.message||"Couldn't start recording.", true); return; }
    REC.state = r.data.state; REC.countdownEnd = performance.now() + (r.data.countdown||0)*1000;
    clearInterval(REC.poll);
    REC.poll = setInterval(async ()=>{
      const s = await api("/api/record/status?since="+REC.since);
      if(!s.ok) return;
      if(s.data.events.length){ REC.events.push(...s.data.events); REC.since=s.data.total; }
      REC.state = s.data.state; REC.countdownEnd = performance.now() + (s.data.countdown||0)*1000;
      if(s.data.error){ toast(s.data.error, true); }
      renderRecLive();
      if(REC.state==="done"||REC.state==="error"){ clearInterval(REC.poll); REC.poll=null; try{ window.focus(); }catch(e){} }
    }, 150);
  } else {
    if(o.countdown>0){
      REC.state="countdown"; REC.countdownEnd=performance.now()+o.countdown;
      clearInterval(REC.timer);
      REC.timer=setInterval(()=>{ if(performance.now()>=REC.countdownEnd){ clearInterval(REC.timer); REC.state="recording"; } setRecUI(); }, 100);
    } else REC.state="recording";
  }
  renderRecLive();
}
async function stopRec(silent){
  clearInterval(REC.timer);
  if(REC.source==="pc" && (REC.state==="countdown"||REC.state==="recording"||REC.poll)){
    clearInterval(REC.poll); REC.poll=null;
    const s = await api("/api/record/stop", {});
    const t = await api("/api/record/status?since="+REC.since);
    if(t.ok && t.data.events.length){ REC.events.push(...t.data.events); REC.since=t.data.total; }
  }
  if(REC.state==="countdown"||REC.state==="recording") REC.state="done";
  if(!silent) renderRecLive();
}
function eventsToComps(events, snap, release){
  const out=[]; const held=new Set(); let prev=null;
  for(const ev of events){
    if(prev!==null){ let d=Math.max(1, Math.round(ev.t-prev)); if(snap) d=nearestPrime(d); out.push({delay:{durationMs:d}}); }
    prev=ev.t; out.push(keyComp(ev.code, ev.down));
    if(ev.down) held.add(ev.code); else held.delete(ev.code);
  }
  if(release) for(const c of held){ const [lo,hi]=range("short"); out.push({delay:{durationMs:randomPrime(lo,hi)}}); out.push(keyComp(c,false)); }
  return out;
}
function useRecording(m){
  const o = readRecForm(m);
  const cs = eventsToComps(REC.events, o.snap, o.release);
  if(!cs.length){ toast("Nothing was recorded.", true); return; }
  closeModal();
  if(o.target==="new"){
    const t=new Date(); const name=uniqueName(`Recording ${t.getHours()}:${String(t.getMinutes()).padStart(2,"0")}`);
    addMacro(newCard(name, (curCard()&&curCard().applicationId)||defaultAppId(), cs));
  } else if(o.target==="replace"){ pushUndo(); comps().splice(0, comps().length, ...cs); M.selA=M.selB=null; renderAll(); }
  else insertComps(cs);
  toast(`Added ${cs.length} recorded steps.`);
}

// ---------------------------------------------------------------- load / save
async function loadState(keepSel){
  if(WEB && !WEBAPI.isOpen()){ openScreen(); return false; }
  const r = await api("/api/state");
  if(!r.ok){ toast("Couldn't read settings.db: "+(r.data.message||r.status), true); return false; }
  applyState(r.data, keepSel);
  if(WEB && r.data.walBytes>0) toast("G HUB looks like it's running (settings.db-wal is in use), so what you see may be out of date. Quit G HUB from its tray icon, then click Reload.", true);
  return true;
}
function applyState(d, keepSel){
  const prevCur=M.cur, prevSeq=M.seqKey;
  M.macros=d.macros; M.hashes=d.hashes; M.apps=d.apps; M.profiles=d.profiles; M.assignments=d.assignments;
  M.ghubVersion=d.ghubVersion||""; M.db=d.db||""; M.deleted=[];
  M.loaded={}; for(const c of M.macros) M.loaded[c.id]=JSON.stringify(c);
  undoStack=[]; redoStack=[];
  if(keepSel && M.macros.some(c=>c.id===prevCur)){ M.cur=prevCur; M.seqKey=prevSeq; }
  else { M.cur = M.macros[0] ? M.macros[0].id : null; M.seqKey = curCard() ? activeSeq(curCard()) : null; }
  M.selA=M.selB=null; renderAll();
}
$("#btnReload").onclick = async ()=>{
  if(isDirty() && !await confirmBox("Reload", "Discard your unsaved changes and reload from settings.db?", "Discard & reload")) return;
  if(await loadState(true)) toast("Reloaded from settings.db.");
};
async function save(force=false){
  const changed = changedMacros(), del = deletedLoaded();
  if(!changed.length && !del.length){ toast("Nothing to save."); return; }
  const bad = [];
  for(const c of changed){
    const s=c.macro.sequence;
    for(const k of Object.keys(s)) if(k.endsWith("Sequence") && s[k] && s[k].components){
      const a=analyze(s[k].components); if(a.warns.some(w=>w[0]==="e")) bad.push(c.name);
    }
  }
  if(bad.length && !force && !await confirmBox("Keys left held down", `These macros leave a key held down at the end, which can get stuck in a toggle loop:<br><b>${[...new Set(bad)].map(esc).join(", ")}</b><br><br>Save anyway?`, "Save anyway")) return;
  $("#btnSave").disabled = true;
  try {
    const r = await api("/api/save", {macros:changed, deleted:del, baseHashes:M.hashes, force});
    if(r.ok){
      applyState(r.data.state, true);
      if(WEB){
        if(r.data.download){ copyBackModal(r.data.where, r.data.stamp); return; }
        modal(`<h2>Saved ✓</h2><div>Your changes are in settings.db.</div>
          <div class="row muted small">Backup of the previous file: ${esc(r.data.backup)}</div>
          <div class="muted small">Start G HUB to use the macros. New macros still need to be assigned to a key in G HUB.</div>
          <div class="btns"><button class="primary" data-x>Close</button></div>`);
        return;
      }
      const m = modal(`<h2>Saved ✓</h2><div>Your changes are in settings.db.</div>
        <div class="row muted small">Backup of the previous file: ${esc(r.data.backup)}</div>
        <div class="muted small">Start G HUB to use the macros. New macros still need to be assigned to a key in G HUB.</div>
        <div class="btns"><button data-x>Close</button><button class="primary" id="svLaunch">Launch G Hub</button></div>`);
      m.querySelector("#svLaunch").onclick = async ()=>{ closeModal(); await launch(); };
      return;
    }
    if(r.status===409 && r.data.error==="ghub_running" && r.data.web){
      modal(`<h2>G HUB is still running</h2>
        <div>settings.db-wal next to settings.db is in use, which means G HUB is open (or didn't shut down cleanly). If you save now, G HUB will overwrite your changes.</div>
        <ol><li>Right-click the G HUB icon in the system tray and choose <b>Quit</b>.</li>
        <li>Wait a few seconds for it to finish closing.</li><li>Click <b>Save to G Hub</b> again.</li></ol>
        <div class="muted small">Your edits are still here; nothing was written. If G HUB crashed earlier, start it once and quit it from the tray to clean up.</div>
        <div class="btns"><button class="primary" data-x>OK</button></div>`);
      return;
    }
    if(r.status===409 && r.data.error==="ghub_running"){
      const ok = await confirmBox("G HUB is running", `G HUB (${esc(r.data.procs.join(", "))}) is running. It has to be fully closed, or it will overwrite your changes when it exits.<br><br>Close G HUB now and save?`, "Close G HUB & save");
      if(!ok) return;
      toast("Closing G HUB…");
      const c = await api("/api/ghub/close", {});
      if(!c.ok || !c.data.ok){ toast(c.data.message || "Couldn't close G HUB.", true); return; }
      await new Promise(res=>setTimeout(res, 800));
      return save(force);
    }
    if(r.status===409 && r.data.error==="conflict"){
      const ok = await confirmBox("Changed in G HUB", `These macros were changed in G HUB after you loaded them:<br><b>${r.data.names.map(esc).join(", ")}</b><br><br>Overwrite them with your version?`, "Overwrite");
      if(ok) return save(true);
      return;
    }
    toast("Save failed: " + (r.data.message || r.status), true);
  } finally { $("#btnSave").disabled = false; }
}
async function launch(){ const r=await api("/api/ghub/launch", {}); toast(r.data.ok ? "Starting G HUB…" : (r.data.message||"Couldn't start G HUB."), !r.data.ok); }
let webFileWarned = false;
$("#btnSave").onclick = async ()=>{
  if(WEB && WEBAPI.kind()==="file" && !webFileWarned){
    const ok = await confirmBox("Is G HUB fully closed?", `Opened as a single file, this page can't check whether G HUB is running. If it is, it will overwrite your changes.<br><br>Quit G HUB from its tray icon first (right-click → Quit).<br><br><span class="muted small">Tip: open the whole LGHUB folder instead and the editor checks this for you.</span>`, "It's closed, save");
    if(!ok) return; webFileWarned = true;
  }
  save(false);
};
$("#btnLaunch").onclick = launch;
$("#btnUndo").onclick = undo;
$("#btnRedo").onclick = redo;
window.addEventListener("beforeunload", e=>{ if(isDirty()){ e.preventDefault(); e.returnValue=""; } });

// ---------------------------------------------------------------- keyboard shortcuts
window.addEventListener("keydown", e=>{
  if($("#modalBg")) { if(e.key==="Escape") closeModal(); return; }
  const tag = (e.target.tagName||"").toLowerCase();
  if(tag==="input" || tag==="select" || tag==="textarea") return;
  const ctrl = e.ctrlKey || e.metaKey;
  if(ctrl && e.key.toLowerCase()==="z"){ e.preventDefault(); e.shiftKey?redo():undo(); }
  else if(ctrl && e.key.toLowerCase()==="y"){ e.preventDefault(); redo(); }
  else if(ctrl && e.key.toLowerCase()==="s"){ e.preventDefault(); save(false); }
  else if(!curCard()) return;
  else if(ctrl && e.key.toLowerCase()==="a"){ e.preventDefault(); $("#btnSelAll").click(); }
  else if(ctrl && e.key.toLowerCase()==="d"){ e.preventDefault(); dupSel(); }
  else if(e.key==="Delete" || e.key==="Backspace"){ e.preventDefault(); deleteSel(); }
  else if(e.key==="Escape"){ M.selA=M.selB=null; updateSelClasses(); }
  else if(!ctrl && !e.altKey){
    const k=e.key.toLowerCase();
    if(k==="s") addDelay("short"); else if(k==="l") addDelay("long"); else if(k==="c") addDelay("custom");
    else if(k==="k") $("#addPress").click(); else if(k==="r") openRecorder();
    else if(e.key==="ArrowLeft" || e.key==="ArrowRight"){
      const n=comps().length; if(!n) return; const r=selRange();
      let i = r ? (e.key==="ArrowLeft" ? r[0]-1 : r[1]+1) : (e.key==="ArrowLeft" ? n-1 : 0);
      i=Math.max(0,Math.min(n-1,i));
      if(e.shiftKey && M.selA!==null) M.selB=i; else setSel(i);
      updateSelClasses(); scrollToSel(); e.preventDefault();
    }
  }
});

// ---------------------------------------------------------------- web: open settings.db
function copyBackCommand(file, st){
  return `$n="$env:USERPROFILE\\Downloads\\${file}"; $d="$env:LOCALAPPDATA\\LGHUB"; ` +
    `if (Get-Process lghub,lghub_agent,lghub_system_tray -EA SilentlyContinue) { Write-Host 'G HUB is still running. Quit it from the tray icon, then run this again.' -F Red } ` +
    `elseif ((Test-Path "$d\\settings.db-wal") -and (Get-Item "$d\\settings.db-wal").Length -gt 0) { Write-Host 'settings.db-wal still has data. Start G HUB once, quit it from the tray icon, then run this again.' -F Red } ` +
    `elseif (!(Test-Path $n)) { Write-Host "Can't find $n. If your downloads go elsewhere, change the path at the start of this command." -F Red } ` +
    `else { New-Item -ItemType Directory -Force "$d\\gh_macro_backups" | Out-Null; Copy-Item "$d\\settings.db" "$d\\gh_macro_backups\\settings_${st}.db"; Copy-Item $n "$d\\settings.db" -Force; Write-Host 'Done. Your macros are in G HUB; start it to use them.' -F Green }`;
}
function copyBackModal(file, st){
  const cmd = copyBackCommand(file, st);
  const m = modal(`<div class="welcome"><h2>Downloaded ✓ — one more step</h2>
    <div>Your browser saved the updated file as <b>${esc(file)}</b>. Chrome doesn't let web pages write into AppData, so copy it into G HUB's folder:</div>
    <ol>
      <li>Make sure G HUB is fully closed (tray icon → right-click → <b>Quit</b>).</li>
      <li>Press <b>Win+X</b> and open <b>Terminal</b> (or PowerShell).</li>
      <li>Paste this command and press Enter: <button id="cpCmd" class="primary" style="padding:3px 10px;font-size:12px">Copy command</button></li>
    </ol>
    <textarea id="cmdBox" readonly spellcheck="false" style="width:100%;height:92px;background:#0f0f13;color:var(--text);border:1px solid var(--line);border-radius:6px;font:12px Consolas,monospace;padding:6px">${esc(cmd)}</textarea>
    <div class="muted small">It checks that G HUB is closed, backs up the current file to <code>LGHUB\\gh_macro_backups\\settings_${esc(st)}.db</code>, then copies the new one in. Then start G HUB. New macros still need to be assigned to a key in G HUB.</div>
    <div class="btns"><button data-x>Close</button></div></div>`);
  m.querySelector("#cpCmd").onclick = ()=>{ navigator.clipboard.writeText(cmd).then(()=>toast("Command copied. Paste it into PowerShell."), ()=>{ m.querySelector("#cmdBox").select(); toast("Press Ctrl+C to copy the selected command.", true); }); };
}
function openScreen(){
  const fs = WEBAPI.hasFS, fp = WEBAPI.hasFilePicker;
  const m = modal(`<div class="welcome"><h2>Open your G HUB settings</h2>
    <div class="muted small">Everything runs in this browser tab. Your settings file is never uploaded anywhere.</div>
    <ol>
      <li>Fully close G HUB: right-click its icon in the system tray and choose <b>Quit</b>.</li>
      <li>Click <b>Open settings.db</b>. In the file dialog, paste
        <code id="lgPath">%LOCALAPPDATA%\\LGHUB\\settings.db</code> <button id="cpPath" style="padding:2px 8px;font-size:12px">Copy</button>
        into the <b>File name</b> box and press Enter.</li>
    </ol>
    <div class="bigbtns">
      <button class="primary" id="opCopy">Open settings.db</button>
      <input type="file" id="opCopyInput" accept=".db" hidden>
    </div>
    <div class="muted small">When you save, the updated file is downloaded and the editor gives you a one-line command that checks G HUB is closed, makes a backup, and copies it into place. (Chrome blocks web pages from writing to the AppData folder, so the page can't do that step itself.)
      To save in place with no extra step, use the <a href="https://github.com/Mahkookeh/gh-macro-editor#desktop" target="_blank" rel="noopener" style="color:var(--accent)">desktop version</a>.</div>
    ${fs ? `<details style="margin-top:12px"><summary class="muted small" style="cursor:pointer">Advanced: edit a settings.db outside AppData in place</summary>
      <div class="muted small" style="margin:6px 0">For a copy you keep in another folder. Chrome refuses these for the real LGHUB folder.</div>
      <div class="bigbtns" style="margin-top:6px"><button id="opDir">Open a folder</button>${fp ? '<button id="opFile">Open a .db file</button>' : ""}</div></details>` : ""}
  </div>`);
  const go = async fn=>{
    try { await fn(); } catch(e){ if(e && e.name==="AbortError") return; toast(e.message || String(e), true); return; }
    closeModal(); await loadState(false);
  };
  m.querySelector("#cpPath").onclick = ()=>{ navigator.clipboard.writeText("%LOCALAPPDATA%\\LGHUB\\settings.db").then(()=>toast("Copied."), ()=>toast("Couldn't copy; select the text instead.", true)); };
  if(fs) m.querySelector("#opDir").onclick = ()=>go(WEBAPI.pickDir);
  if(fs && fp) m.querySelector("#opFile").onclick = ()=>go(WEBAPI.pickFile);
  const inp = m.querySelector("#opCopyInput");
  m.querySelector("#opCopy").onclick = ()=>inp.click();
  inp.onchange = ()=>{ const f=inp.files[0]; inp.value=""; if(f) go(()=>WEBAPI.useCopy(f)); };
  WEBAPI.sql().catch(e=>toast("Couldn't load SQLite (sql.js): "+e.message, true));
}
if(WEB) $("#btnOpen").onclick = async ()=>{
  if(isDirty() && !await confirmBox("Open another file", "Discard your unsaved changes?", "Discard")) return;
  openScreen();
};

loadState(false);
</script>
</body>
</html>
'''

if __name__ == "__main__":
    main()
