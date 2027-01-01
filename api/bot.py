#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# CODEX LOGIN REMOTE v8 - app API (/api/bot) for CODE-X-120/CodexKeySystem.
# Config + keys are stored in Firebase under codex/login.
# Telegram control menu is handled by the main bot in api/index.py (/remote).
#
#   GET /api/bot?config=1
#   GET /api/bot?verify=KEY&device=ID
#   GET /api/bot?setup=1      (sets webhook to /api/index after first deploy)
#   GET /api/bot?health=1
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler


def _read_env_file():
    here = os.path.dirname(os.path.abspath(__file__))
    out = {}
    for path in (os.path.join(here, "config.env"), os.path.join(here, "..", "config.env")):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
    return out


_FILE_ENV = _read_env_file()


def env(key, default=""):
    val = os.environ.get(key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    val = _FILE_ENV.get(key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    return default


BOT_TOKEN = env("BOT_TOKEN")
ADMIN_IDS = [x.strip() for x in env("ADMIN_IDS", env("OWNER_ID", env("ADMIN_CHAT_ID"))).split(",") if x.strip()]
OWNER = env("OWNER_ID") or (ADMIN_IDS[0] if ADMIN_IDS else "7862405106")
FIREBASE_URL = env("FIREBASE_URL", "https://codexassistant-86de8-default-rtdb.firebaseio.com").rstrip("/")
FIREBASE_SECRET = env("FIREBASE_SECRET")
WEBHOOK_SECRET = env("WEBHOOK_SECRET")
TG_API = "https://api.telegram.org/bot" + BOT_TOKEN
LOGIN_PATH = "codex/login"

DEFAULTS = {
    "video_url": "https://www.image2url.com/r2/default/videos/1798515815387-15e93261-10d9-4ff8-86e2-f09b281e5390.mp4",
    "logo_url": "https://files.catbox.moe/g7su2i.png",
    "announcement": "",
    "welcome_text": "Welcome to CODEX Assistant",
    "voice_enabled": True,
    "voice_text": "Welcome to CODEX Assistant",
    "login_enabled": True,
    "locked": False,
    "lock_text": "CODEX Assistant is locked by the owner.",
    "maintenance": False,
    "maintenance_text": "CODEX Assistant is under maintenance. Please try again later.",
    "force_update": False,
    "update_url": "",
    "update_text": "A new version of CODEX Assistant is available. Please update the app.",
    "latest_version": 0,
    "channel_url": "https://t.me/codexisgreat",
    "keys": {},
}

CACHE = {"at": 0.0, "config": None}


def _fb_url(path):
    url = FIREBASE_URL + "/" + str(path).strip("/") + ".json"
    if FIREBASE_SECRET:
        url += "?auth=" + urllib.parse.quote(FIREBASE_SECRET, safe="")
    return url


def fb_get(path, default=None):
    req = urllib.request.Request(_fb_url(path), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read().decode("utf-8", "replace")
            return default if not raw.strip() else json.loads(raw)
    except Exception:
        return default


def fb_put(path, value):
    body = json.dumps(value, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        _fb_url(path), data=body, method="PUT", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
        return True
    except Exception:
        return False


def tg(method, payload=None, timeout=10):
    if not BOT_TOKEN:
        return {"ok": False, "description": "BOT_TOKEN missing"}
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        TG_API + "/" + method, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "description": type(exc).__name__}


def load_config(force=False):
    now = time.time()
    if not force and CACHE["config"] is not None and now - CACHE["at"] < 1.5:
        return CACHE["config"]
    config = dict(DEFAULTS)
    saved = fb_get(LOGIN_PATH, {}) or {}
    if isinstance(saved, dict):
        config.update(saved)
    if not isinstance(config.get("keys"), dict):
        config["keys"] = {}
    CACHE["at"] = now
    CACHE["config"] = config
    return config


def save_config(config):
    ok = fb_put(LOGIN_PATH, config)
    if ok:
        CACHE["at"] = time.time()
        CACHE["config"] = config
    return ok


def public_config(config):
    pub = dict(config)
    for k in ("_awaiting", "_temp_device", "password", "auth_mode", "keys"):
        pub.pop(k, None)
    return pub


def verify_key(key, device):
    config = load_config(True)
    rec = (config.get("keys") or {}).get(key)
    if not isinstance(rec, dict):
        return {"ok": False, "reason": "invalid"}
    if rec.get("banned"):
        return {"ok": False, "reason": "banned"}
    expiry = rec.get("expiry") or 0
    if expiry and time.time() * 1000 > float(expiry):
        return {"ok": False, "reason": "expired"}
    if rec.get("device") and device and rec.get("device") != device:
        return {"ok": False, "reason": "device"}
    if not rec.get("device") and device:
        rec["device"] = device
        save_config(config)
    return {"ok": True, "expiry": expiry}


class handler(BaseHTTPRequestHandler):
    server_version = "CodexLoginRemote/8"

    def _send(self, code, body, content_type="text/plain"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if (q.get("config") or [""])[0] == "1":
                cfg = load_config(False)
                return self._send(200, json.dumps(public_config(cfg), ensure_ascii=False), "application/json")
            if (q.get("verify") or [""])[0]:
                key = (q.get("verify") or [""])[0].strip().upper()
                device = (q.get("device") or [""])[0].strip()
                return self._send(200, json.dumps(verify_key(key, device), ensure_ascii=False), "application/json")
            if (q.get("setup") or [""])[0] == "1":
                host = (self.headers.get("x-forwarded-host") or self.headers.get("host") or "").split(",")[0].strip()
                payload = {
                    "url": "https://" + host + "/api/index",
                    "allowed_updates": ["message", "callback_query"],
                    "drop_pending_updates": False,
                }
                if WEBHOOK_SECRET:
                    payload["secret_token"] = WEBHOOK_SECRET
                return self._send(200, json.dumps(tg("setWebhook", payload), ensure_ascii=False), "application/json")
            if (q.get("health") or [""])[0] == "1":
                return self._send(200, json.dumps({
                    "ok": True, "bot": "CODEX LOGIN REMOTE v8",
                    "time": int(time.time() * 1000),
                }, ensure_ascii=False), "application/json")
            return self._send(200, "CODEX LOGIN REMOTE BOT v8 - running", "text/plain")
        except Exception:
            return self._send(200, "ok")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length:
                self.rfile.read(length)
        except Exception:
            pass
        return self._send(200, "ok")

    def log_message(self, *args):
        pass
