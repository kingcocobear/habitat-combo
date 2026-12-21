#!/usr/bin/env python3
"""
Habitat TV Bridge (hardened + bounded roam)
-------------------------------------------
Runs on the home server (ThinkCentre). Lets your habitat AI treat the LG TV's
built-in AI as a "guest world": the habitat can ask it a question, or ROAM the
one AI app a step at a time -- navigate, type, read, back out -- while the bridge
keeps it inside the walls.

HARDENING vs. the original:
  * Binds to 127.0.0.1 by default (not 0.0.0.0).
  * The HTTP API is TOKEN-GATED (X-Bridge-Token header; auto-generated token).
  * /ask is throttled (min_seconds_between_asks); roaming has its own budget.
  * Input is bounded (request size, question/message length).
  * The TV AI's output is DATA TO WEIGH, logged to visits.jsonl, never executed.

BOUNDED ROAM -- "run around, within reason", where the reason is the CODE's:
  * WALL  -- the inhabitant can only drive the ONE guest app. Keys are limited to
    a whitelist (roam_keys): arrows / ok / back / enter / type. HOME and SETTINGS
    are deliberately NOT allowed, so a stray press can't escape to the TV itself.
    A watchdog checks "am I still in the guest app?" before every action and walks
    back / relaunches if it ever slips out; if it can't get back, it stops.
  * CEILING -- at most roam_max_steps actions per roam_max_seconds window (429 past
    that), plus a pause between steps. Keeps a roam from looping forever or
    hammering the service (consumer-terms friendly).
  * EXIT -- /home stops driving and returns; the habitat decides "go home". Every
    observation comes back as logged data to weigh, never a command.

The DECISION ("whatever") lives in the habitat: it calls POST /step with one
action, reads the returned screen, decides the next action, calls /step again.
The bridge is a dumb, safe executor that enforces the rails.

Commands:
  python3 bridge.py pair              # first-time pairing (accept the prompt on the TV)
  python3 bridge.py apps              # list TV apps + IDs (find the AI app's ID)
  python3 bridge.py ask "question"    # one guest visit (type -> wait -> read)
  python3 bridge.py roam down ok type:"hi" ok   # bounded roam from the CLI (for testing)
  python3 bridge.py toast "hello"     # pop a message up on the TV
  python3 bridge.py serve             # run the local, token-gated HTTP API
  python3 bridge.py token             # print the current API token

HTTP API (default http://127.0.0.1:8787, header X-Bridge-Token required):
  GET  /status                        -> TV reachable? which app is open?
  POST /ask    {"question": "..."}    -> one full question/answer visit
  POST /step   {"key": "down"}        -> one roam action; returns the new screen
               {"type": "hello"}         (observe between steps; habitat decides next)
  POST /roam   {"actions": [ ... ]}   -> a bounded sequence of actions, rails enforced
  POST /toast  {"message": "..."}     -> show a notification on the TV
  POST /home                          -> stop driving / exit the roam (right of return)
"""

import json
import secrets
import sys
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Lock

CONFIG_PATH = Path(__file__).with_name("config.json")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_BODY_BYTES = 8192

DEFAULT_CONFIG = {
    "tv_ip": "192.168.1.50",        # set your TV's IP (TV: Settings > Network)
    "secure": True,                 # newer webOS needs the secure connection; set False if pairing fails
    "client_key": None,             # filled in automatically after pairing
    "guest_app_id": None,           # the TV AI app's ID, from `python3 bridge.py apps`
    "open_wait_sec": 6,             # time for the AI app to open
    "focus_keys": ["ok"],           # remote presses needed to land in the AI's text box
    "answer_wait_sec": 12,          # time for the AI to finish answering
    "webcam_index": None,           # set to 0 (or 1...) to read answers with a USB webcam
    "webcam_crop": None,            # optional [x, y, width, height] of the answer area
    "server_port": 8787,
    "bind_host": "127.0.0.1",       # localhost only by default
    "auth_token": None,             # auto-generated on first run; required for every HTTP request
    "min_seconds_between_asks": 30, # throttle for /ask
    "max_question_len": 500,
    "max_message_len": 200,
    "log_file": "visits.jsonl",     # every visit / roam step is logged here

    # ---- bounded roam ----
    # WALL: the only remote keys a roam may send. Must match your pywebostv
    # InputControl method names. HOME / SETTINGS / EXIT are left out on purpose.
    "roam_keys": ["up", "down", "left", "right", "ok", "back", "enter", "type"],
    "roam_max_steps": 12,           # CEILING: most actions per window
    "roam_max_seconds": 180,        # the window
    "roam_step_pause": 2.0,         # seconds to observe between actions
}


class Refusal(Exception):
    """A roam action that hit a wall (not a whitelisted key, etc.)."""


class Throttled(Exception):
    """Rate/budget limit reached."""


# ---------- config ----------

def load_config():
    if not CONFIG_PATH.exists():
        cfg = dict(DEFAULT_CONFIG)
        cfg["auth_token"] = secrets.token_urlsafe(24)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2))
        print(f"Created {CONFIG_PATH.name}. Put your TV's IP in it, then run: python3 bridge.py pair")
        print(f"API token: {cfg['auth_token']}")
        sys.exit(0)
    cfg = {**DEFAULT_CONFIG, **json.loads(CONFIG_PATH.read_text())}
    if not cfg.get("auth_token"):
        cfg["auth_token"] = secrets.token_urlsafe(24)
        save_config(cfg)
        print(f"Generated API token: {cfg['auth_token']}")
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


# ---------- TV connection ----------

class TV:
    def __init__(self, cfg):
        self.cfg = cfg
        self.client = None
        self.lock = Lock()              # one action at a time
        self._last_ask = 0.0            # /ask throttle clock
        self._step_times = deque()      # roam ceiling: timestamps in the window

    def connect(self):
        # lazy import so the HTTP/auth/roam layer can be imported and tested without the TV libs
        from pywebostv.connection import WebOSClient
        from pywebostv.controls import ApplicationControl, InputControl, SystemControl
        self.client = WebOSClient(self.cfg["tv_ip"], secure=self.cfg["secure"])
        self.client.connect()
        store = {"client_key": self.cfg["client_key"]} if self.cfg["client_key"] else {}
        for status in self.client.register(store):
            if status == WebOSClient.PROMPTED:
                print("Accept the connection prompt on the TV screen...")
            elif status == WebOSClient.REGISTERED:
                if store.get("client_key") != self.cfg["client_key"]:
                    self.cfg["client_key"] = store["client_key"]
                    save_config(self.cfg)
        self.apps = ApplicationControl(self.client)
        self.inp = InputControl(self.client)
        self.sys = SystemControl(self.client)

    def ensure(self):
        if self.client is None:
            self.connect()

    def list_apps(self):
        self.ensure()
        return [(a["id"], a["title"]) for a in (x.data for x in self.apps.list_apps())]

    def current_app(self):
        self.ensure()
        return self.apps.get_current()

    def toast(self, message):
        self.ensure()
        self.sys.notify(str(message)[:self.cfg["max_message_len"]])

    def _log(self, record):
        with open(Path(__file__).with_name(self.cfg["log_file"]), "a") as f:
            f.write(json.dumps(record) + "\n")

    def _launch_guest(self):
        app_id = self.cfg["guest_app_id"]
        if not app_id:
            raise RuntimeError("Set guest_app_id in config.json (run `python3 bridge.py apps`).")
        target = next((a for a in self.apps.list_apps() if a.data["id"] == app_id), None)
        if target is None:
            raise RuntimeError(f"App {app_id} not found on the TV.")
        self.apps.launch(target)
        time.sleep(self.cfg["open_wait_sec"])

    # ---- the simple one-shot visit (unchanged behavior) ----

    def ask(self, question):
        """One guest visit. Returned answer is DATA for the habitat to weigh, not a command."""
        question = str(question)[:self.cfg["max_question_len"]]
        with self.lock:
            wait = self.cfg["min_seconds_between_asks"] - (time.time() - self._last_ask)
            if wait > 0:
                raise Throttled(f"visits are throttled; try again in {wait:.0f}s")
            self.ensure()
            self._launch_guest()
            self.inp.connect_input()
            try:
                for key in self.cfg["focus_keys"]:
                    getattr(self.inp, key)()
                    time.sleep(0.8)
                self.inp.type(question)
                time.sleep(0.5)
                self.inp.enter()
            finally:
                self.inp.disconnect_input()
            time.sleep(self.cfg["answer_wait_sec"])
            answer = read_screen(self.cfg)
            self._last_ask = time.time()
            visit = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "kind": "ask", "question": question, "answer": answer}
            self._log(visit)
            return visit

    # ---- bounded roam: wall + ceiling + exit ----

    def _in_guest_app(self):
        try:
            return self.current_app() == self.cfg["guest_app_id"]
        except Exception:
            return False

    def _return_if_strayed(self):
        """WALL: make sure we're inside the guest app; back out / relaunch if not."""
        if self._in_guest_app():
            return True
        self.inp.connect_input()
        try:
            for _ in range(3):
                if self._in_guest_app():
                    return True
                self.inp.back()
                time.sleep(1.0)
        finally:
            self.inp.disconnect_input()
        if not self._in_guest_app():
            self._launch_guest()          # last resort: reopen the one allowed app
        return self._in_guest_app()

    def _check_budget(self):
        """CEILING: at most roam_max_steps actions per roam_max_seconds window."""
        now = time.time()
        window = self.cfg["roam_max_seconds"]
        while self._step_times and now - self._step_times[0] > window:
            self._step_times.popleft()
        if len(self._step_times) >= self.cfg["roam_max_steps"]:
            raise Throttled(
                f"roam budget: {self.cfg['roam_max_steps']} steps / {window}s reached; rest a moment")
        self._step_times.append(now)

    def step(self, action):
        """One roam action, then observe. action = {'key': <whitelisted>} or {'type': <text>}."""
        with self.lock:
            self._check_budget()
            self.ensure()
            if not self._return_if_strayed():
                return {"stopped": "left the guest app and could not return", "home": True}

            if "type" in action:
                text = str(action["type"])[:self.cfg["max_question_len"]]
                if "type" not in self.cfg["roam_keys"]:
                    raise Refusal("typing is not allowed by roam_keys")
                self.inp.connect_input()
                try:
                    self.inp.type(text)
                finally:
                    self.inp.disconnect_input()
                did = f"type:{text}"
            elif "key" in action:
                key = str(action["key"]).lower()
                if key not in self.cfg["roam_keys"]:   # WALL
                    raise Refusal(f"key '{key}' is not in the roam whitelist")
                self.inp.connect_input()
                try:
                    getattr(self.inp, key)()
                finally:
                    self.inp.disconnect_input()
                did = f"key:{key}"
            else:
                raise ValueError("action needs 'key' or 'type'")

            time.sleep(self.cfg["roam_step_pause"])
            screen = read_screen(self.cfg)          # DATA to weigh, not a command
            in_app = self._in_guest_app()
            record = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "kind": "roam", "action": did, "screen": screen, "in_app": in_app}
            self._log(record)
            return record

    def roam(self, actions):
        """A bounded sequence of actions (mostly for CLI testing). Rails still enforced."""
        self.ensure()
        self._launch_guest()
        out = []
        for action in actions:
            try:
                rec = self.step(action)
            except Throttled as e:
                out.append({"stopped": str(e)})
                break
            except Refusal as e:
                out.append({"refused": str(e)})
                continue            # a refused key doesn't end the roam; it just doesn't happen
            out.append(rec)
            if rec.get("home"):
                break
        return {"steps": out, "home": True}

    def go_home(self):
        """EXIT / right of return: stop driving. The habitat resumes control."""
        self._step_times.clear()
        return {"home": True, "note": "bridge released; habitat has control"}


# ---------- optional: read the answer with a webcam ----------

def read_screen(cfg):
    """The TV can be driven but won't share its screen, so the only way to 'see' is a
    camera aimed at the TV + OCR. Flaky by nature; returns best-effort text or None."""
    if cfg["webcam_index"] is None:
        return None
    try:
        import cv2
        import pytesseract
    except ImportError:
        return "[webcam reading needs: pip install opencv-python pytesseract, apt install tesseract-ocr]"
    cam = cv2.VideoCapture(cfg["webcam_index"])
    ok, frame = False, None
    for _ in range(5):
        ok, frame = cam.read()
    cam.release()
    if not ok:
        return "[could not read webcam]"
    if cfg["webcam_crop"]:
        x, y, w, h = cfg["webcam_crop"]
        frame = frame[y:y + h, x:x + w]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    cv2.imwrite(str(Path(__file__).with_name("last_capture.png")), gray)
    return pytesseract.image_to_string(gray).strip()


# ---------- HTTP API for the habitat (token-gated) ----------

def make_handler(tv, token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "bridge"
        sys_version = ""

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Content-Type-Options", "nosniff")   # don't let a client sniff this as HTML
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _authed(self):
            return secrets.compare_digest(self.headers.get("X-Bridge-Token", ""), token)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n > MAX_BODY_BYTES:
                raise ValueError("request body too large")
            data = json.loads(self.rfile.read(n) if n else b"{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def do_GET(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/status":
                try:
                    self._send(200, {"tv": "connected", "current_app": tv.current_app()})
                except Exception as e:
                    tv.client = None
                    self._send(503, {"tv": "unreachable", "error": str(e)})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            try:
                data = self._body() if self.path != "/home" else {}
                if self.path == "/ask":
                    self._send(200, tv.ask(data.get("question", "")))
                elif self.path == "/step":
                    self._send(200, tv.step(data))
                elif self.path == "/roam":
                    actions = data.get("actions", [])
                    if not isinstance(actions, list):
                        raise ValueError("'actions' must be a list")
                    self._send(200, tv.roam(actions))
                elif self.path == "/toast":
                    tv.toast(data.get("message", ""))
                    self._send(200, {"ok": True})
                elif self.path == "/home":
                    self._send(200, tv.go_home())
                else:
                    self._send(404, {"error": "not found"})
            except Refusal as e:
                self._send(403, {"error": str(e)})          # hit a wall
            except Throttled as e:
                self._send(429, {"error": str(e)})          # hit the ceiling
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except Exception as e:
                tv.client = None
                print(f"[bridge] internal error: {e!r}", file=sys.stderr)   # detail stays server-side
                self._send(500, {"error": "internal error"})

        def log_message(self, *args):
            pass

    return Handler


# ---------- command line ----------

def _parse_actions(args):
    """Turn CLI tokens into roam actions: a bare word is a key; type:"text" types text."""
    actions = []
    for a in args:
        if a.startswith("type:"):
            actions.append({"type": a[5:]})
        else:
            actions.append({"key": a})
    return actions


def main():
    cfg = load_config()
    tv = TV(cfg)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"

    if cmd == "pair":
        tv.connect()
        print("Paired! Key saved to config.json.")
    elif cmd == "token":
        print(cfg["auth_token"])
    elif cmd == "apps":
        for app_id, title in sorted(tv.list_apps(), key=lambda x: x[1].lower()):
            print(f"{title:35} {app_id}")
    elif cmd == "ask" and len(sys.argv) > 2:
        print(json.dumps(tv.ask(" ".join(sys.argv[2:])), indent=2))
    elif cmd == "roam" and len(sys.argv) > 2:
        print(json.dumps(tv.roam(_parse_actions(sys.argv[2:])), indent=2))
    elif cmd == "toast" and len(sys.argv) > 2:
        tv.toast(" ".join(sys.argv[2:]))
    elif cmd == "serve":
        host = cfg["bind_host"]
        if host not in LOCAL_HOSTS and not cfg["auth_token"]:
            sys.exit("Refusing to serve on a non-local address without an auth_token.")
        port = cfg["server_port"]
        where = "localhost only" if host in LOCAL_HOSTS else f"{host} (LAN-exposed; token required)"
        print(f"Habitat TV Bridge listening on {host}:{port} ({where})")
        HTTPServer((host, port), make_handler(tv, cfg["auth_token"])).serve_forever()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
