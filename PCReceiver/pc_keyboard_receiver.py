#!/usr/bin/env python3
"""
Phone-to-PC USB Touch Keyboard - PC Receiver
--------------------------------------------
Listens on 127.0.0.1:5000. The Android phone reaches this port through
`adb reverse tcp:5000 tcp:5000` (over the USB cable).

Protocol (newline-delimited, UTF-8):
  phone -> PC : HELLO_KEYBOARD
  PC -> phone : PERMISSION_GRANTED | PERMISSION_DENIED
  phone -> PC : {"type":"char","value":"a"}
                {"type":"key","value":"BACKSPACE"}
  (either)    : PING / PONG keep-alive
"""

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from datetime import datetime

from pynput.keyboard import Controller, Key

HOST = "127.0.0.1"
PORT = 5000
IS_WINDOWS = sys.platform.startswith("win")


def find_adb():
    """Look for a bundled adb (platform-tools next to the app) before PATH."""
    exe = "adb.exe" if IS_WINDOWS else "adb"
    bases = []
    if getattr(sys, "frozen", False):                      # PyInstaller build
        bases.append(os.path.dirname(sys.executable))
        if hasattr(sys, "_MEIPASS"):
            bases.append(sys._MEIPASS)
    bases.append(os.path.dirname(os.path.abspath(__file__)))
    for base in bases:
        for sub in ("platform-tools", "."):
            cand = os.path.join(base, sub, exe)
            if os.path.isfile(cand):
                return cand
    return shutil.which("adb")
MAX_LINE = 4096

# ---------------------------------------------------------------- key mapping
SPECIAL_KEYS = {
    "BACKSPACE": Key.backspace, "ENTER": Key.enter, "SPACE": Key.space,
    "TAB": Key.tab, "ESC": Key.esc, "DELETE": Key.delete, "DEL": Key.delete,
    "INS": Key.insert, "HOME": Key.home, "END": Key.end,
    "PGUP": Key.page_up, "PGDN": Key.page_down,
    "UP": Key.up, "DOWN": Key.down, "LEFT": Key.left, "RIGHT": Key.right,
    "CAPS_LOCK": Key.caps_lock,
}
for _i in range(1, 13):
    SPECIAL_KEYS[f"F{_i}"] = getattr(Key, f"f{_i}")

# Modifier names -> pynput keys. WIN is the Windows / Super / Command key.
MODIFIERS = {
    "CTRL": Key.ctrl,
    "ALT": Key.alt,
    "WIN": Key.cmd,
    "SHIFT": Key.shift,
}


class KeyInjector:
    """Turns protocol messages into real keystrokes.

    Packet: {"type": "char"|"key", "value": "...", "mods": ["CTRL","ALT","WIN","SHIFT"]}
    Modifiers are pressed first, the key is tapped, then modifiers are released
    (always, even on error, so nothing can get stuck down).
    """

    def __init__(self):
        self.kb = Controller()
        self.lock = threading.Lock()

    def handle(self, msg: dict) -> str:
        mtype = msg.get("type")
        value = msg.get("value")
        if not isinstance(value, str) or not value:
            raise ValueError("missing value")
        mods = msg.get("mods") or []
        if not isinstance(mods, list):
            raise ValueError("mods must be a list")
        mod_keys = []
        for m in mods:
            key = MODIFIERS.get(str(m).upper())
            if key is None:
                raise ValueError(f"unknown modifier {m!r}")
            if key not in mod_keys:
                mod_keys.append(key)
        label = "+".join([str(m).upper() for m in mods] + [value.upper() if mtype == "key" else value])

        with self.lock:
            if mtype not in ("char", "key"):
                raise ValueError(f"unknown type {mtype!r}")
            pressed = []
            try:
                for k in mod_keys:
                    self.kb.press(k)
                    pressed.append(k)
                if mtype == "char":
                    for ch in value:
                        self._type_char(ch, bool(mod_keys))
                else:
                    self._press_key(value.upper())
            finally:
                for k in reversed(pressed):
                    try:
                        self.kb.release(k)
                    except Exception:
                        pass
        return f"{mtype} {label}"

    def _type_char(self, ch: str, with_mods: bool):
        if ch == "\n":
            self.kb.tap(Key.enter)
        elif ch == "\t":
            self.kb.tap(Key.tab)
        elif with_mods:
            self.kb.tap(ch)           # e.g. Ctrl+C: tap the plain key
        else:
            self.kb.type(ch)

    def _press_key(self, name: str):
        if name in SPECIAL_KEYS:
            self.kb.tap(SPECIAL_KEYS[name])
        elif name in MODIFIERS:
            # A bare modifier tap, e.g. WIN alone opens the Start menu.
            self.kb.tap(MODIFIERS[name])
        elif len(name) == 1:
            self.kb.tap(name.lower())
        else:
            raise ValueError(f"unknown key {name}")


# ------------------------------------------------------------------- the app
class ReceiverApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("USB Touch Keyboard - PC Receiver")
        self.root.geometry("640x520")
        self.root.minsize(560, 440)

        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.injector = KeyInjector()
        self.stop_event = threading.Event()
        self.server_sock = None

        # Per-connection state
        self.client_sock = None
        self.client_lock = threading.Lock()
        self.decision = None          # "grant" / "deny" / None
        self.decision_event = threading.Event()
        self.keyboard_active = False
        self.flush_pending = False

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        threading.Thread(target=self.server_loop, daemon=True).start()
        threading.Thread(target=self.adb_watch_loop, daemon=True).start()
        self.root.after(50, self.process_events)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        # Status block
        status = ttk.LabelFrame(self.root, text="Status")
        status.pack(fill="x", **pad)
        self.adb_var = tk.StringVar(value="ADB: checking...")
        self.conn_var = tk.StringVar(value="Phone: not connected")
        ttk.Label(status, textvariable=self.adb_var).pack(anchor="w", padx=10, pady=(6, 0))
        self.conn_label = tk.Label(status, textvariable=self.conn_var,
                                   font=("Segoe UI", 12, "bold"), fg="#b00020", anchor="w")
        self.conn_label.pack(fill="x", padx=10, pady=(2, 8))

        btns = ttk.Frame(status)
        btns.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Button(btns, text="Refresh ADB Connection",
                   command=lambda: threading.Thread(target=self.run_adb_reverse,
                                                    args=(True,), daemon=True).start()
                   ).pack(side="left")
        self.disconnect_btn = ttk.Button(btns, text="Disconnect Phone",
                                         command=self.disconnect_client, state="disabled")
        self.disconnect_btn.pack(side="left", padx=8)

        # Permission prompt (hidden until a phone asks)
        self.prompt = tk.Frame(self.root, bg="#fff4cc", bd=2, relief="groove")
        self.prompt_label = tk.Label(self.prompt, bg="#fff4cc", font=("Segoe UI", 12, "bold"),
                                     text="Allow Phone Keyboard Connection?")
        self.prompt_label.pack(pady=(10, 6))
        row = tk.Frame(self.prompt, bg="#fff4cc")
        row.pack(pady=(0, 10))
        tk.Button(row, text="Accept", width=14, bg="#2e7d32", fg="white",
                  font=("Segoe UI", 10, "bold"), command=lambda: self.decide("grant")
                  ).pack(side="left", padx=8)
        tk.Button(row, text="Reject", width=14, bg="#c62828", fg="white",
                  font=("Segoe UI", 10, "bold"), command=lambda: self.decide("deny")
                  ).pack(side="left", padx=8)

        # Log
        self.log_frame = ttk.LabelFrame(self.root, text="Live log")
        self.log_frame.pack(fill="both", expand=True, **pad)
        self.log_text = tk.Text(self.log_frame, height=12, state="disabled", wrap="word",
                                bg="#111", fg="#d6d6d6", font=("Consolas", 10))
        sb = ttk.Scrollbar(self.log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(fill="both", expand=True, padx=(6, 0), pady=6)

        ttk.Label(self.root,
                  text="Click the target window on the PC to focus it, then type on your phone."
                  ).pack(pady=(0, 8))

    def log(self, text: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{stamp}] {text}\n")
        # keep log bounded
        if int(self.log_text.index("end-1c").split(".")[0]) > 1000:
            self.log_text.delete("1.0", "200.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def set_conn_status(self, text: str, color: str):
        self.conn_var.set(text)
        self.conn_label.configure(fg=color)

    def show_prompt(self, peer: str):
        self.prompt_label.configure(text=f"Allow Phone Keyboard Connection?\n({peer})")
        self.prompt.pack(fill="x", padx=12, pady=6, before=self.log_frame)
        self.root.bell()
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(400, lambda: self.root.attributes("-topmost", False))

    def hide_prompt(self):
        self.prompt.pack_forget()

    # ------------------------------------------- thread -> UI event pump
    def post(self, kind: str, *args):
        self.events.put((kind, args))

    def process_events(self):
        try:
            while True:
                kind, args = self.events.get_nowait()
                if kind == "log":
                    self.log(*args)
                elif kind == "adb":
                    self.adb_var.set(args[0])
                elif kind == "status":
                    self.set_conn_status(*args[:2])
                    self.disconnect_btn.configure(
                        state="normal" if args[2] else "disabled")
                elif kind == "prompt":
                    self.show_prompt(*args)
                elif kind == "hide_prompt":
                    self.hide_prompt()
        except queue.Empty:
            pass
        if not self.stop_event.is_set():
            self.root.after(50, self.process_events)

    # ---------------------------------------------------------------- ADB
    def run_adb_reverse(self, manual=False) -> bool:
        adb = find_adb()
        if adb is None:
            self.post("adb", "ADB: NOT FOUND - put the platform-tools folder next to this app")
            if manual:
                self.post("log", "adb not found (looked for platform-tools next to the app, then PATH).")
            return False
        flags = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0   # no console flash
        try:
            res = subprocess.run([adb, "reverse", f"tcp:{PORT}", f"tcp:{PORT}"],
                                 capture_output=True, text=True, timeout=10,
                                 creationflags=flags)
        except subprocess.TimeoutExpired:
            self.post("adb", "ADB: timed out")
            self.post("log", "adb reverse timed out.")
            return False
        except OSError as exc:
            self.post("adb", f"ADB: error ({exc})")
            return False

        out = (res.stdout + res.stderr).strip()
        if res.returncode == 0:
            self.post("adb", f"ADB: reverse tcp:{PORT} active (device attached)")
            if manual or getattr(self, "_last_adb_ok", None) is not True:
                self.post("log", f"adb reverse OK {out}".strip())
            self._last_adb_ok = True
            return True
        self._last_adb_ok = False
        self.post("adb", "ADB: no device / not authorised (plug in phone, allow USB debugging)")
        if manual:
            self.post("log", f"adb reverse failed: {out}")
        return False

    def adb_watch_loop(self):
        """Run adb reverse at startup, then re-apply every few seconds so it
        survives unplug/replug and adb server restarts."""
        self._last_adb_ok = None
        self.run_adb_reverse(manual=True)
        while not self.stop_event.wait(4.0):
            if self.client_sock is None:      # don't poke adb mid-session
                self.run_adb_reverse()

    # ------------------------------------------------------------- server
    def server_loop(self):
        try:
            self.server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server_sock.bind((HOST, PORT))
            self.server_sock.listen(1)
            self.server_sock.settimeout(1.0)
        except OSError as exc:
            self.post("log", f"Cannot listen on {HOST}:{PORT}: {exc}")
            self.post("status", f"Server error: {exc}", "#b00020", False)
            return

        self.post("log", f"Listening on {HOST}:{PORT}")
        self.post("status", "Phone: waiting for connection", "#b26a00", False)

        while not self.stop_event.is_set():
            try:
                conn, addr = self.server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            if self.client_sock is not None:
                # One phone at a time.
                try:
                    conn.sendall(b"BUSY\n")
                except OSError:
                    pass
                conn.close()
                self.post("log", "Rejected extra connection (a phone is already connected).")
                continue

            threading.Thread(target=self.client_session, args=(conn, addr), daemon=True).start()

    def send_line(self, sock: socket.socket, line: str):
        sock.sendall((line + "\n").encode("utf-8"))

    def client_session(self, conn: socket.socket, addr):
        peer = f"{addr[0]}:{addr[1]}"
        with self.client_lock:
            self.client_sock = conn
        self.keyboard_active = False
        self.decision = None
        self.decision_event.clear()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.settimeout(15.0)   # phone pings every few seconds
        self.post("log", f"Connection opened from {peer}")
        self.post("status", "Phone: connected, awaiting handshake", "#b26a00", True)

        buf = b""
        try:
            while not self.stop_event.is_set():
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    self.post("log", "Phone timed out (no data/ping).")
                    break
                if not data:
                    break
                buf += data
                if len(buf) > MAX_LINE * 4 and b"\n" not in buf:
                    self.post("log", "Oversized message, dropping connection.")
                    break
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line and not self.handle_line(conn, line, peer):
                        raise _CloseSession()
                    if self.flush_pending:
                        # Anything typed while the permission prompt was open
                        # must never be replayed afterwards.
                        buf = b""
                        self.flush_pending = False
                        break
        except _CloseSession:
            pass
        except (ConnectionError, OSError) as exc:
            self.post("log", f"Connection error: {exc}")
        finally:
            with self.client_lock:
                self.client_sock = None
            self.keyboard_active = False
            self.decision_event.set()
            try:
                conn.close()
            except OSError:
                pass
            self.post("hide_prompt")
            self.post("log", "Phone disconnected.")
            self.post("status", "Phone: waiting for connection", "#b26a00", False)

    def handle_line(self, conn, line: str, peer: str) -> bool:
        """Return False to close the session."""
        if line == "PING":
            self.send_line(conn, "PONG")
            return True

        if line == "HELLO_KEYBOARD":
            if self.keyboard_active:
                self.send_line(conn, "PERMISSION_GRANTED")
                return True
            self.post("log", f"Handshake from {peer} - waiting for your permission...")
            self.post("status", "Phone: waiting for YOUR permission", "#b26a00", True)
            self.post("prompt", peer)
            self.send_line(conn, "PERMISSION_PENDING")
            self.decision_event.clear()
            # Keep the socket alive while the user decides (recv is not running
            # here, so lift the timeout for this wait).
            conn.settimeout(None)
            while not self.decision_event.wait(0.5):
                if self.stop_event.is_set() or self.client_sock is not conn:
                    return False
                if self.peer_closed(conn):
                    self.post("hide_prompt")
                    self.post("log", "Phone went away while waiting for permission.")
                    return False
            self.flush_pending = True
            self.drain_socket(conn)
            conn.settimeout(15.0)
            self.post("hide_prompt")
            if self.decision == "grant":
                self.keyboard_active = True
                self.send_line(conn, "PERMISSION_GRANTED")
                self.post("log", "Permission GRANTED. Keyboard unlocked.")
                self.post("status", "Phone: CONNECTED & ACTIVE", "#2e7d32", True)
                return True
            self.send_line(conn, "PERMISSION_DENIED")
            self.post("log", "Permission DENIED.")
            return False

        if not self.keyboard_active:
            self.post("log", "Ignored input before permission was granted.")
            return True

        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("not an object")
            desc = self.injector.handle(msg)
            self.post("log", f"typed: {desc}")
        except Exception as exc:  # malformed packet must never kill the session
            self.post("log", f"Bad packet {line[:80]!r}: {exc}")
        return True

    @staticmethod
    def peer_closed(conn: socket.socket) -> bool:
        try:
            conn.setblocking(False)
            return conn.recv(1, socket.MSG_PEEK) == b""
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True
        finally:
            try:
                conn.setblocking(True)
            except OSError:
                pass

    @staticmethod
    def drain_socket(conn: socket.socket):
        """Discard bytes that arrived while the permission prompt was open."""
        try:
            conn.setblocking(False)
            while conn.recv(4096):
                pass
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass
        finally:
            try:
                conn.setblocking(True)
            except OSError:
                pass

    # ----------------------------------------------------------- controls
    def decide(self, choice: str):
        self.decision = choice
        self.decision_event.set()
        self.hide_prompt()

    def disconnect_client(self):
        with self.client_lock:
            sock = self.client_sock
        if sock is not None:
            try:
                self.send_line(sock, "DISCONNECT")
            except OSError:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def on_close(self):
        self.stop_event.set()
        self.decision = "deny"
        self.decision_event.set()
        self.disconnect_client()
        try:
            if self.server_sock:
                self.server_sock.close()
        except OSError:
            pass
        self.root.destroy()


class _CloseSession(Exception):
    pass


def main():
    root = tk.Tk()
    ReceiverApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
