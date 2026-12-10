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


HTML = r'''__HTML__'''

if __name__ == "__main__":
    main()
