#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CODEX KEY SYSTEM - advanced Telegram control bot + app API.

One file, Python standard library only. Works as a Vercel function
(api/index.py) and as a polling bot (python3 api/index.py).

What it controls
  * App dialog / update / announcement config, per app id.
  * Force update: version-gated (old builds blocked, new build runs)
    or emergency force-all.
  * Device approvals, blocks and a live device registry.
  * One-device licence keys stored in Firebase Realtime Database.
  * The web Key Studio panel reads/writes the same Firebase tree.

Environment (or config.env next to this file):
  BOT_TOKEN, ADMIN_IDS, FIREBASE_URL, FIREBASE_SECRET (optional),
  SUPPORT_URL, LOGO_URL, IMAGE_URL, KEY_SECRET, WEBHOOK_SECRET (optional)

Firebase tree:
  codex/apps/<app>/...        dialog config (default app inherits)
  codex/devices/<did>         registry + approval state
  codex/licenses/<KEY>        licence record, maxDevices = 1
  codex/blocks/<did>          blocked devices
  codex/pending/<uid>         bot input state
  codex/ui/<uid>              small UI index cache
  codex/events/<push>         metadata only, never message text

No message text, phone numbers, tokens or keys are ever printed to logs.
"""
import html
import json
import os
import random
import re
import secrets
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler

APP_VERSION = "2.0"
DEFAULT_APP = "default"
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
KEY_PREFIX = "CDX"
MAX_DEVICES_PER_KEY = 1
DEFAULT_VALID_DAYS = 30
DEFAULT_VALID_HOURS = 48
FAR_FUTURE = "2099-12-31"


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

def _read_env_file():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "config.env"),
        os.path.join(here, "..", "config.env"),
        os.path.join(os.getcwd(), "config.env"),
    ]
    out = {}
    for path in candidates:
        try:
            if not os.path.isfile(path):
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            continue
    return out


_FILE_ENV = _read_env_file()


def env(name, default=""):
    return str(os.environ.get(name, _FILE_ENV.get(name, default)) or "").strip()


BOT_TOKEN = env("BOT_TOKEN")
ADMIN_IDS = {x.strip() for x in env("ADMIN_IDS", env("OWNER_ID", env("ADMIN_CHAT_ID"))).split(",") if x.strip()}
FIREBASE_URL = env("FIREBASE_URL", "https://codexassistant-86de8-default-rtdb.firebaseio.com").rstrip("/")
FIREBASE_SECRET = env("FIREBASE_SECRET")
SUPPORT_URL = env("SUPPORT_URL", "https://t.me/CodexControl")
LOGO_URL = env("LOGO_URL", "https://files.catbox.moe/g7su2i.png")
IMAGE_URL = env("IMAGE_URL", "https://files.catbox.moe/g7su2i.png")
KEY_SECRET = env("KEY_SECRET", "CODEX-KEY-SYSTEM-2027")
WEBHOOK_SECRET = env("WEBHOOK_SECRET")
TG = "https://api.telegram.org/bot" + BOT_TOKEN

DEFAULT_CONFIG = {
    "enabled": True,
    "show_dialog": True,
    "force_update": False,
    "force_update_below": 0,
    "latest_version": 0,
    "title": "CODEX",
    "app_name": "CODEX",
    "developer": "CODEX",
    "description": "Powered by CODEX Key System",
    "telegram_link": SUPPORT_URL,
    "update_link": SUPPORT_URL,
    "announcement": "",
    "announcement_id": 0,
    "show_text": True,
    "expire_date": "",
    "expire_message": "This build has expired. Please update to continue.",
    "image_url": IMAGE_URL,
    "button_text": "Join Telegram",
    "update_button_text": "Update Now",
}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def now_ms():
    return int(time.time() * 1000)


def clean_id(value, limit=80):
    return re.sub(r"[^A-Za-z0-9_.:-]", "", str(value or ""))[:limit]


def clean_app(value):
    v = re.sub(r"[^a-z0-9_-]", "", str(value or "").lower())[:32]
    return v or DEFAULT_APP


def esc(value):
    return html.escape(str(value or ""), quote=False)


def short(value, limit=60):
    s = str(value or "").replace("\n", " ").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def as_int(value, default=0):
    try:
        return int(str(value).strip())
    except Exception:
        return default


def valid_days(token, fallback=DEFAULT_VALID_DAYS):
    t = str(token or "").strip().lower()
    if t in ("", "default"):
        return fallback
    if t in ("0", "life", "lifetime", "forever", "never"):
        return 0
    if t.endswith("d") and t[:-1].isdigit():
        return max(0, int(t[:-1]))
    if t.isdigit():
        return max(0, int(t))
    try:
        d = datetime.strptime(t, "%Y-%m-%d").date()
        return max(1, (d - date.today()).days)
    except Exception:
        return fallback


def expiry_from_token(token, fallback=DEFAULT_VALID_DAYS):
    """0 means lifetime. Date input expires at 23:59 that day."""
    t = str(token or "").strip().lower()
    if t in ("0", "life", "lifetime", "forever", "never"):
        return 0
    try:
        d = datetime.strptime(t, "%Y-%m-%d").date()
        end = datetime(d.year, d.month, d.day, 23, 59, 59)
        return int(end.timestamp() * 1000)
    except Exception:
        pass
    days = valid_days(t, fallback)
    return 0 if days == 0 else now_ms() + days * 86400000


def expiry_spec(expires_at):
    if not expires_at:
        return FAR_FUTURE
    try:
        return datetime.fromtimestamp(expires_at / 1000.0).strftime("%Y-%m-%d")
    except Exception:
        return FAR_FUTURE


def expiry_label(expires_at):
    if not expires_at:
        return "Lifetime"
    try:
        return datetime.fromtimestamp(expires_at / 1000.0).strftime("%d %b %Y")
    except Exception:
        return "-"


def key_active(rec):
    if not isinstance(rec, dict) or not rec.get("enabled", False):
        return False
    exp = as_int(rec.get("expiresAt"), 0)
    return exp == 0 or exp > now_ms()


def new_key():
    a = "".join(secrets.choice(KEY_ALPHABET) for _ in range(8))
    b = "".join(secrets.choice(KEY_ALPHABET) for _ in range(12))
    return "%s-%s-%s" % (KEY_PREFIX, a, b)


def key_shape_ok(key):
    parts = str(key or "").upper().split("-")
    return len(parts) == 3 and parts[0] == KEY_PREFIX and len(parts[1]) == 8 and len(parts[2]) == 12


def ago(ms):
    if not ms:
        return "never"
    sec = max(0, int(time.time() - ms / 1000.0))
    if sec < 90:
        return "just now"
    if sec < 3600:
        return "%d min ago" % (sec // 60)
    if sec < 86400:
        return "%d h ago" % (sec // 3600)
    return "%d d ago" % (sec // 86400)


# --------------------------------------------------------------------------
# Firebase REST
# --------------------------------------------------------------------------

class FbError(Exception):
    pass


def _fb_url(path):
    url = FIREBASE_URL + "/" + str(path).strip("/") + ".json"
    if FIREBASE_SECRET:
        url += "?auth=" + urllib.parse.quote(FIREBASE_SECRET, safe="")
    return url


def _fb_request(method, path, data=None):
    body = None
    headers = {"Content-Type": "application/json"}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(_fb_url(path), data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        raise FbError("HTTP %s" % exc.code)
    except Exception as exc:
        raise FbError(type(exc).__name__)


_FB_CACHE = {}
_FB_CACHE_TTL = 12.0


def fb_get(path, default=None):
    """Read with a very short TTL cache so one screen is not 10 round trips."""
    key = str(path)
    now = time.time()
    hit = _FB_CACHE.get(key)
    if hit and hit[0] > now:
        value = hit[1]
        return default if value is None else value
    try:
        value = _fb_request("GET", path)
    except FbError:
        return default
    _FB_CACHE[key] = (now + _FB_CACHE_TTL, value)
    return default if value is None else value


def fb_prefetch(paths):
    """Warm several independent paths in parallel (one screen = one round trip)."""
    todo = []
    now = time.time()
    for path in paths:
        hit = _FB_CACHE.get(str(path))
        if not hit or hit[0] <= now:
            todo.append(path)
    if not todo:
        return
    try:
        with ThreadPoolExecutor(max_workers=min(6, len(todo))) as pool:
            list(pool.map(lambda p: fb_get(p), todo))
    except Exception:
        pass


def fb_put(path, value):
    _FB_CACHE.clear()
    return _fb_request("PUT", path, value)


def fb_patch(path, value):
    _FB_CACHE.clear()
    return _fb_request("PATCH", path, value)


def fb_post(path, value):
    _FB_CACHE.clear()
    return _fb_request("POST", path, value)


def fb_delete(path):
    _FB_CACHE.clear()
    return _fb_request("DELETE", path, None)


def fb_ping():
    try:
        _fb_request("GET", "codex/meta")
        return True
    except FbError:
        return False


def fb_update(path, transform, retries=3):
    for _ in range(retries):
        old = fb_get(path, None)
        new = transform(old)
        if new is None:
            fb_delete(path)
        else:
            fb_put(path, new)
        return new
    return None


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def tg(method, payload=None):
    if not BOT_TOKEN:
        return {"ok": False, "description": "BOT_TOKEN missing"}
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        TG + "/" + method, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        print("TG", method, type(exc).__name__)
        return {"ok": False}


def send(chat_id, text, kb=None):
    payload = {
        "chat_id": chat_id,
        "text": text[:3900],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if kb:
        payload["reply_markup"] = {"inline_keyboard": kb}
    return tg("sendMessage", payload)


def edit(chat_id, message_id, text, kb=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text[:3900],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if kb:
        payload["reply_markup"] = {"inline_keyboard": kb}
    return tg("editMessageText", payload)


def answer_cb(cb_id, text=""):
    return tg("answerCallbackQuery", {"callback_query_id": cb_id, "text": text[:190]})


def btn(text, data):
    return {"text": text, "callback_data": data[:64]}


def is_admin(uid):
    return str(uid) in ADMIN_IDS


def admin_denied(uid):
    return (
        "<b>CODEX KEY SYSTEM</b>\n\n"
        "This bot is private.\nYour Telegram ID: <code>%s</code>" % esc(uid)
    )


# --------------------------------------------------------------------------
# data helpers
# --------------------------------------------------------------------------

def app_ids():
    data = fb_get("codex/apps", {}) or {}
    ids = sorted([k for k in data.keys() if re.match(r"^[a-z0-9_-]{1,32}$", k)])
    if DEFAULT_APP not in ids:
        ids.insert(0, DEFAULT_APP)
    return ids


def app_name(app):
    app = clean_app(app)
    cfg = fb_get("codex/apps/" + app, {}) or {}
    return str(cfg.get("name") or app)


def get_config(app=DEFAULT_APP):
    app = clean_app(app)
    base = fb_get("codex/apps/" + DEFAULT_APP, {}) or {}
    if app != DEFAULT_APP:
        over = fb_get("codex/apps/" + app, {}) or {}
        base = dict(base, **over)
    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in base.items() if k in DEFAULT_CONFIG or k in ("name", "package")})
    cfg["telegram_link"] = cfg.get("telegram_link") or SUPPORT_URL
    cfg["update_link"] = cfg.get("update_link") or SUPPORT_URL
    return cfg


def save_config(app, patch):
    app = clean_app(app)
    fb_patch("codex/apps/" + app, patch)
    log_event("config", app=app, keys=",".join(sorted(patch.keys()))[:80])


def ensure_app(app, name=""):
    app = clean_app(app)
    current = fb_get("codex/apps/" + app, None)
    if not isinstance(current, dict):
        fb_put("codex/apps/" + app, {"name": name or app})
    elif name:
        fb_patch("codex/apps/" + app, {"name": name})
    return app


def device_get(did):
    did = clean_id(did)
    if not did:
        return {}
    return fb_get("codex/devices/" + did, {}) or {}


def device_patch(did, patch):
    did = clean_id(did)
    if not did:
        return
    current = device_get(did)
    if not current:
        current = {"id": did, "first": now_ms(), "last": now_ms()}
    current.update(patch)
    current["id"] = did
    fb_put("codex/devices/" + did, current)


def devices_all():
    data = fb_get("codex/devices", {}) or {}
    out = []
    seen = set()
    for did, rec in data.items():
        if isinstance(rec, dict):
            rec = dict(rec)
            rec["id"] = rec.get("id") or did
            out.append(rec)
            seen.add(rec["id"])
    # devices bound by the login module exist only under licenses/<KEY>/devices
    for key, lic in licenses_all().items():
        if not isinstance(lic, dict):
            continue
        exp = as_int(lic.get("expiresAt"), 0)
        state = "ACTIVE" if key_active(lic) else "EXPIRED"
        for did, info in (lic.get("devices") or {}).items():
            did = clean_id(did)
            if not did or did in seen:
                continue
            info = info if isinstance(info, dict) else {}
            out.append({
                "id": did,
                "model": info.get("name") or "Android device",
                "status": state,
                "key": key,
                "expiresAt": exp,
                "first": as_int(info.get("firstSeen"), 0),
                "last": as_int(info.get("lastSeen"), 0),
            })
            seen.add(did)
    out.sort(key=lambda x: as_int(x.get("last"), 0), reverse=True)
    return out


def is_blocked(did):
    did = clean_id(did)
    if not did:
        return False
    data = fb_get("codex/blocks", {}) or {}
    return did in data


def block_device(did, reason="blocked by admin"):
    did = clean_id(did)
    if not did:
        return False
    fb_put("codex/blocks/" + did, {"at": now_ms(), "reason": short(reason, 120)})
    device_patch(did, {"status": "REVOKED", "blockedAt": now_ms()})
    log_event("block", did=did)
    return True


def unblock_device(did):
    did = clean_id(did)
    fb_delete("codex/blocks/" + did)
    rec = device_get(did)
    if rec.get("status") == "REVOKED":
        device_patch(did, {"status": "PENDING"})
    log_event("unblock", did=did)
    return True


def approve_device(did, token="30"):
    did = clean_id(did)
    exp = expiry_from_token(token)
    device_patch(did, {
        "status": "ACTIVE",
        "expiresAt": exp,
        "approvedAt": now_ms(),
    })
    fb_delete("codex/blocks/" + did)
    log_event("approve", did=did)
    return exp


def licenses_all():
    data = fb_get("codex/licenses", {}) or {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def get_license(key):
    key = str(key or "").strip().upper()
    if not key:
        return None
    return fb_get("codex/licenses/" + key, None)


def put_license(key, rec):
    key = str(key or "").strip().upper()
    if not key:
        raise ValueError("empty licence key")
    fb_put("codex/licenses/" + key, rec)


def key_for_device(did):
    """Find an active licence bound to this device (device.key first)."""
    did = clean_id(did)
    dev = device_get(did)
    direct = str(dev.get("key") or "").upper()
    if direct:
        rec = get_license(direct)
        if key_active(rec) and did in (rec.get("devices") or {}):
            return direct, rec
    for key, rec in licenses_all().items():
        if not key_active(rec):
            continue
        if did in (rec.get("devices") or {}):
            return key.upper(), rec
    return None, None


def device_active(did):
    did = clean_id(did)
    if not did or is_blocked(did):
        return False, 0
    dev = device_get(did)
    if str(dev.get("status", "")).upper() == "ACTIVE":
        exp = as_int(dev.get("expiresAt"), 0)
        if exp == 0 or exp > now_ms():
            return True, exp
    key, rec = key_for_device(did)
    if key:
        return True, as_int(rec.get("expiresAt"), 0)
    return False, 0


def bind_key(key, did, name="Android device"):
    key = str(key or "").upper()
    did = clean_id(did)
    rec = get_license(key)
    if not isinstance(rec, dict):
        return False, "Key not found"
    if not rec.get("enabled", False):
        return False, "Key is disabled"
    exp = as_int(rec.get("expiresAt"), 0)
    if exp and exp <= now_ms():
        return False, "Key expired"
    devices = rec.get("devices") or {}
    if did not in devices and len(devices) >= max(1, as_int(rec.get("maxDevices"), 1)):
        return False, "Key already bound to another device"
    first = as_int((devices.get(did) or {}).get("firstSeen"), now_ms())
    devices[did] = {"name": short(name, 60) or "Android device", "firstSeen": first, "lastSeen": now_ms()}
    fb_patch("codex/licenses/" + key, {"devices": devices})
    device_patch(did, {"status": "ACTIVE", "key": key, "expiresAt": exp})
    return True, "Bound"


def create_key(did=None, token="30", note="", label=""):
    for _ in range(8):
        key = new_key()
        if not get_license(key):
            break
    else:
        raise RuntimeError("could not allocate a key")
    exp = expiry_from_token(token)
    rec = {
        "enabled": True,
        "createdAt": now_ms(),
        "expiresAt": exp,
        "maxDevices": MAX_DEVICES_PER_KEY,
        "label": short(label or ("Device-bound" if did else "Unbound"), 60),
        "note": short(note, 120),
        "devices": {},
    }
    if did:
        did = clean_id(did)
        rec["devices"][did] = {"name": "Android device", "firstSeen": now_ms(), "lastSeen": now_ms()}
    put_license(key, rec)
    if did:
        device_patch(did, {"status": "ACTIVE", "key": key, "expiresAt": exp})
        fb_delete("codex/blocks/" + did)
    log_event("genkey", did=did or "", key=key)
    return key, rec


def revoke_key(key):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    rec = get_license(key)
    if not isinstance(rec, dict):
        return False, "Key not found"
    fb_patch("codex/licenses/" + key, {"enabled": False, "revokedAt": now_ms()})
    for did in (rec.get("devices") or {}).keys():
        block_device(did, "key revoked")
    log_event("revoke", key=key)
    return True, "Key revoked and bound devices blocked"


def unbind_key(key):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    rec = get_license(key)
    if not isinstance(rec, dict):
        return False, "Key not found"
    devices = list((rec.get("devices") or {}).keys())
    fb_patch("codex/licenses/" + key, {"devices": {}})
    for did in devices:
        dev = device_get(did)
        if str(dev.get("key") or "").upper() == key:
            device_patch(did, {"key": "", "status": "PENDING"})
    log_event("unbind", key=key)
    return True, "Unbound %d device(s)" % len(devices)


def extend_key(key, token="30"):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    rec = get_license(key)
    if not isinstance(rec, dict):
        return False, "Key not found"
    old = as_int(rec.get("expiresAt"), 0)
    if str(token or "").strip().lower() in ("0", "life", "lifetime", "forever"):
        new = 0
    else:
        base = max(now_ms(), old) if old else now_ms()
        new = base + valid_days(token) * 86400000
    fb_patch("codex/licenses/" + key, {"expiresAt": new, "enabled": True})
    for did in (rec.get("devices") or {}).keys():
        device_patch(did, {"expiresAt": new, "status": "ACTIVE"})
    log_event("extend", key=key)
    return True, "Expiry: %s" % expiry_label(new)


def meta_get():
    meta = fb_get("codex/meta", {}) or {}
    return {
        "validDays": as_int(meta.get("validDays"), DEFAULT_VALID_DAYS),
        "validHours": as_int(meta.get("validHours"), DEFAULT_VALID_HOURS),
        "supportUrl": meta.get("supportUrl") or SUPPORT_URL,
        "logoUrl": meta.get("logoUrl") or LOGO_URL,
        "imageUrl": meta.get("imageUrl") or IMAGE_URL,
    }


def log_event(kind, **fields):
    try:
        event = {"at": now_ms(), "kind": short(kind, 24)}
        for k, v in fields.items():
            if v not in (None, ""):
                event[short(k, 16)] = short(v, 100)
        fb_post("codex/events", event)
    except Exception:
        pass


# --------------------------------------------------------------------------
# app API
# --------------------------------------------------------------------------

def api_config(app):
    app = clean_app(app)
    fb_prefetch(["codex/apps/" + DEFAULT_APP, "codex/apps/" + app, "codex/meta"])
    cfg = get_config(app)
    cfg["server_time"] = now_ms()
    cfg["app"] = clean_app(app)
    return cfg


def api_state(query):
    did = clean_id((query.get("did") or [""])[0])
    report = (query.get("report") or ["0"])[0] == "1"
    model = short((query.get("model") or ["Unknown"])[0], 60)
    battery = as_int((query.get("battery") or ["-1"])[0], -1)
    status = (query.get("status") or ["PENDING"])[0].upper()
    app = clean_app((query.get("app") or [DEFAULT_APP])[0])
    if did:
        fb_prefetch(["codex/blocks", "codex/licenses", "codex/devices/" + did, "codex/meta"])
    meta = meta_get()
    lines = ["VALID_DAYS=%d" % meta["validDays"], "VALID_HOURS=%d" % meta["validHours"]]
    if not did:
        return "\n".join(lines)
    blocked = is_blocked(did)
    active, exp = device_active(did)
    if report:
        patch = {
            "model": model or "Unknown",
            "battery": battery,
            "last": now_ms(),
            "app": app,
            "status": "ACTIVE" if active else ("REVOKED" if blocked else "PENDING"),
        }
        if not device_get(did).get("first"):
            patch["first"] = now_ms()
        device_patch(did, patch)
        if not active and not blocked:
            dev = device_get(did)
            if now_ms() - as_int(dev.get("notified"), 0) > 6 * 3600 * 1000:
                device_patch(did, {"notified": now_ms()})
                send(admin_first(), (
                    "<b>New device request</b>\n"
                    "ID: <code>%s</code>\nModel: %s\nBattery: %s%%\nApp: %s\n\n"
                    "Use /approve %s 30"
                ) % (esc(did), esc(model), esc(battery), esc(app), esc(did)))
    if blocked:
        lines.append("#X|" + did)
    elif active:
        lines.append("%s | %s" % (did, expiry_spec(exp)))
    dev = device_get(did)
    lines.append("#U|%s|%s|%d|%d|%s|%d" % (
        did, model or "Unknown", battery, as_int(dev.get("last"), now_ms()),
        "ACTIVE" if active else ("REVOKED" if blocked else "PENDING"),
        as_int(dev.get("first"), now_ms()),
    ))
    return "\n".join(lines)


def api_health():
    fb_prefetch(["codex/apps", "codex/devices", "codex/licenses", "codex/meta"])
    fb_ok = fb_ping()
    return {
        "ok": True,
        "bot": "CODEX KEY SYSTEM",
        "version": APP_VERSION,
        "firebase": fb_ok,
        "apps": len(app_ids()),
        "devices": len(devices_all()),
        "keys": len(licenses_all()),
        "time": now_ms(),
    }


# --------------------------------------------------------------------------
# bot UI
# --------------------------------------------------------------------------

def ui_get(uid):
    return fb_get("codex/ui/" + str(uid), {}) or {}


def ui_patch(uid, patch):
    current = ui_get(uid)
    current.update(patch)
    fb_put("codex/ui/" + str(uid), current)


def current_app(uid):
    return clean_app(ui_get(uid).get("app") or DEFAULT_APP)


def set_current_app(uid, app):
    app = ensure_app(app)
    ui_patch(uid, {"app": app})
    return app


def pending_get(uid):
    return fb_get("codex/pending/" + str(uid), {}) or {}


def pending_set(uid, action, step="", data=""):
    fb_put("codex/pending/" + str(uid), {"action": action, "step": step, "data": data, "at": now_ms()})


def pending_clear(uid):
    fb_delete("codex/pending/" + str(uid))


def admin_first():
    return sorted(ADMIN_IDS)[0] if ADMIN_IDS else ""


def mode_label(cfg):
    if not cfg.get("enabled", True):
        return "⚫ OFF"
    if cfg.get("force_update", False):
        return "🚨 FORCE ALL"
    below = as_int(cfg.get("force_update_below"), 0)
    if below > 0:
        return "🔴 FORCE BELOW v%d" % below
    if not cfg.get("show_dialog", True):
        return "🔴 DIALOG HIDDEN"
    return "🟢 NORMAL"


def kb(rows):
    return [[btn(t, d) for t, d in row] for row in rows]


def main_kb(uid):
    app = current_app(uid)
    return kb([
        [("🎛 App Control", "m:app:" + app), ("📱 Devices", "m:dev")],
        [("🔑 Keys", "m:keys"), ("📊 Stats", "m:stats")],
        [("🧩 Apps", "m:apps"), ("⚙️ Settings", "m:set")],
        [("📱 Login Remote", "lrm:home"), ("❓ Help", "m:help")],
        [("🔄 Refresh", "m:home")],
    ])


def screen_home(uid):
    app = current_app(uid)
    fb_prefetch(["codex/apps/" + app, "codex/apps/" + DEFAULT_APP, "codex/devices", "codex/licenses"])
    cfg = get_config(app)
    devs = devices_all()
    keys = licenses_all()
    active_devs = sum(1 for d in devs if str(d.get("status", "")).upper() == "ACTIVE")
    pending_devs = sum(1 for d in devs if str(d.get("status", "")).upper() == "PENDING")
    active_keys = sum(1 for k in keys.values() if key_active(k))
    text = (
        "<b>CODEX KEY SYSTEM</b>\n"
        "<i>Advanced control panel · v%s</i>\n\n"
        "App: <b>%s</b>\n"
        "Mode: <b>%s</b>\n\n"
        "📱 Devices: <b>%d</b>  ·  ✅ Active: <b>%d</b>  ·  ⏳ Pending: <b>%d</b>\n"
        "🔑 Keys: <b>%d</b>  ·  ✅ Active: <b>%d</b>\n\n"
        "Choose a section below."
    ) % (APP_VERSION, esc(app_name(app)), mode_label(cfg), len(devs), active_devs, pending_devs, len(keys), active_keys)
    return text, main_kb(uid)


# --------------------------------------------------------------------------
# CODEX login remote v8 (app API at /api/bot, controls inside this bot)
# --------------------------------------------------------------------------

LR_OWNER_URL = "https://t.me/Code_x_120"
LR_PATH = "codex/login"
LR_DEFAULTS = {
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
LR_PROMPTS = {
    "video_url": "🎬 Send the new direct MP4 video URL (https://...mp4):",
    "logo_url": "🖼 Send the new logo image URL (https://...png):",
    "announcement": "📢 Send the announcement text (send 'off' to disable):",
    "welcome_text": "👋 Send the welcome toast text:",
    "voice_text": "🎙 Send the voice welcome message (spoken in English):",
    "lock_text": "🔒 Send the app lock screen text:",
    "maintenance_text": "🛠 Send the maintenance screen text:",
    "update_url": "🔗 Send the update download URL:",
    "channel_url": "📢 Send your CODEX Telegram channel link (example: https://t.me/CodexChannel):",
    "update_text": "🔄 Send the force update message text:",
    "latest_version": "🔢 Send the latest versionCode number (example: 5):",
    "_genkey": "➕ Send the user's Device ID (shown on the login page, example: CDX-AB12-CD34):",
    "_genkey_days": "📅 How many days should this key work? Send a number (example: 30):",
    "_ban": "🚫 Send the key to ban / unban (example: CDX-ABCD-1234):",
    "_del": "🗑 Send the key to delete permanently:",
    "_reset": "📱 Send the key whose device should be reset:",
}


def lr_load_config(force=False):
    if force:
        _FB_CACHE.pop(LR_PATH, None)
    saved = fb_get(LR_PATH, {}) or {}
    config = dict(LR_DEFAULTS)
    if isinstance(saved, dict):
        config.update(saved)
    if not isinstance(config.get("keys"), dict):
        config["keys"] = {}
    return config


def lr_save_config(config):
    try:
        fb_put(LR_PATH, config)
        return True
    except Exception as exc:
        print("LR save error", type(exc).__name__)
        return False


def lr_public_config(config):
    pub = dict(config)
    for k in ("_awaiting", "_temp_device", "password", "auth_mode", "keys"):
        pub.pop(k, None)
    return pub


def lr_on_off(v):
    return "ON" if v else "OFF"


def lr_verify_key(key, device):
    config = lr_load_config(True)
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
        lr_save_config(config)
    return {"ok": True, "expiry": expiry}


def lr_make_key():
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part = lambda: "".join(random.choice(chars) for _ in range(4))
    return "CDX-" + part() + "-" + part()


def lr_menu_kb(config):
    rows = [
        [{"text": "➕ Generate Key (Device ID)", "callback_data": "genkey"},
         {"text": "📋 List Keys", "callback_data": "listkeys"}],
        [{"text": "🚫 Ban / Unban Key", "callback_data": "set:_ban"},
         {"text": "🗑 Delete Key", "callback_data": "set:_del"}],
        [{"text": "📱 Reset Key Device", "callback_data": "set:_reset"},
         {"text": "🎬 Change Video URL", "callback_data": "set:video_url"}],
        [{"text": "🖼 Change Logo URL", "callback_data": "set:logo_url"},
         {"text": "📢 Announcement", "callback_data": "set:announcement"}],
        [{"text": "👋 Welcome Toast", "callback_data": "set:welcome_text"},
         {"text": "🎙 Voice Message", "callback_data": "set:voice_text"}],
        [{"text": "🔊 Voice Welcome: " + lr_on_off(config.get("voice_enabled")), "callback_data": "toggle:voice_enabled"},
         {"text": "🔐 Login: " + lr_on_off(config.get("login_enabled")), "callback_data": "toggle:login_enabled"}],
        [{"text": "🔒 App Lock: " + lr_on_off(config.get("locked")), "callback_data": "toggle:locked"},
         {"text": "✏️ Lock Text", "callback_data": "set:lock_text"}],
        [{"text": "🛠 Maintenance: " + lr_on_off(config.get("maintenance")), "callback_data": "toggle:maintenance"},
         {"text": "✏️ Maintenance Text", "callback_data": "set:maintenance_text"}],
        [{"text": "🔄 Force Update: " + lr_on_off(config.get("force_update")), "callback_data": "toggle:force_update"},
         {"text": "🔗 Update URL", "callback_data": "set:update_url"}],
        [{"text": "✏️ Update Text", "callback_data": "set:update_text"},
         {"text": "🔢 Latest Version: " + str(config.get("latest_version", 0)), "callback_data": "set:latest_version"}],
        [{"text": "📢 Channel URL (Get Access)", "callback_data": "set:channel_url"},
         {"text": "📊 Show Full Config", "callback_data": "show"}],
    ]
    if config.get("channel_url"):
        rows.append([
            {"text": "📢 CODEX Channel", "url": config.get("channel_url")},
            {"text": "👤 Owner", "url": LR_OWNER_URL},
        ])
    else:
        rows.append([{"text": "👤 Owner", "url": LR_OWNER_URL}])
    rows.append([{"text": "🧩 CODEX Key System", "callback_data": "m:home"}])
    return rows


def lr_menu_text(config, note=""):
    text = ((note + "\n\n") if note else "") + (
        "🤖 <b>CODEX LOGIN REMOTE CONTROL v8</b>\n"
        "Everything you change here updates in the app instantly.\n\n"
        "🔑 Online Key System: <b>ACTIVE</b> (no offline password)\n"
        "🔑 Keys: %d | 🔒 Lock: %s | 🔄 Force Update: %s (v%s)\n"
        "👤 Owner: <a href=\"%s\">@Code_x_120</a>"
        % (
            len(config.get("keys") or {}),
            lr_on_off(config.get("locked")),
            lr_on_off(config.get("force_update")),
            config.get("latest_version", 0),
            LR_OWNER_URL,
        )
    )
    return text


def lr_send_menu(chat_id, config, note=""):
    return send(chat_id, lr_menu_text(config, note), lr_menu_kb(config))


def lr_screen():
    config = lr_load_config(True)
    return lr_menu_text(config), lr_menu_kb(config)


def lr_is_callback(data):
    return data in ("genkey", "listkeys", "show") or data.startswith("set:") or data.startswith("toggle:")


def lr_handle_callback(uid, chat_id, mid, data, show):
    config = lr_load_config(True)
    if data == "genkey":
        ask(uid, "lr:_genkey", LR_PROMPTS["_genkey"])
        return
    if data == "listkeys":
        keys = config.get("keys") or {}
        if not keys:
            text = "🔑 No keys yet. Tap Generate Key."
        else:
            lines = []
            for k, rec in keys.items():
                if not isinstance(rec, dict):
                    rec = {}
                exp = as_int(rec.get("expiry"), 0)
                lines.append(
                    "<code>%s</code> | %s | Expires: %s | Device: %s"
                    % (
                        esc(k),
                        "🚫 BANNED" if rec.get("banned") else "✅ Active",
                        esc(expiry_label(exp)),
                        esc(rec.get("device") or "Not set"),
                    )
                )
            text = "🔑 <b>All Keys</b>\n" + "\n".join(lines)
        show(text, lr_menu_kb(config))
        return
    if data == "show":
        show(
            "📊 <b>Current Config</b>\n<pre>"
            + esc(json.dumps(lr_public_config(config), indent=2, ensure_ascii=False))
            + "</pre>",
            lr_menu_kb(config),
        )
        return
    if data.startswith("set:"):
        field = data[4:]
        if field in LR_PROMPTS:
            ask(uid, "lr:" + field, LR_PROMPTS[field])
        return
    if data.startswith("toggle:"):
        key = data[7:]
        config[key] = not bool(config.get(key))
        lr_save_config(config)
        show(
            lr_menu_text(config, "✅ %s is now %s." % (key, lr_on_off(config.get(key)))),
            lr_menu_kb(config),
        )
        return


def lr_handle_pending(uid, action, text, data):
    if action == "_genkey":
        device_id = text.strip().upper()
        if not re.match(r"^CDX-[A-Z0-9]{4}-[A-Z0-9]{4}$", device_id):
            pending_set(uid, "lr:_genkey")
            send(
                uid,
                "❌ Wrong Device ID format. It looks like CDX-AB12-CD34 (shown on the user's login page). Send it again:",
                kb([[("❌ Cancel", "a:cancel")]]),
            )
            return
        pending_set(uid, "lr:_genkey_days", data=device_id)
        send(
            uid,
            "📱 Device ID: <code>%s</code>\n%s" % (esc(device_id), LR_PROMPTS["_genkey_days"]),
            kb([[("❌ Cancel", "a:cancel")]]),
        )
        return

    config = lr_load_config(True)

    if action == "_genkey_days":
        try:
            days = int(text.strip())
        except Exception:
            days = 0
        if days <= 0:
            pending_set(uid, "lr:_genkey_days", data=data)
            send(
                uid,
                "❌ Send a valid number of days, example: 30",
                kb([[("❌ Cancel", "a:cancel")]]),
            )
            return
        keys = config.get("keys") or {}
        key = lr_make_key()
        while key in keys:
            key = lr_make_key()
        now = now_ms()
        keys[key] = {
            "expiry": now + days * 86400000,
            "device": data.upper(),
            "banned": False,
            "created": now,
        }
        config["keys"] = keys
        lr_save_config(config)
        lr_send_menu(
            uid,
            config,
            "✅ Key created for Device ID <code>%s</code> (%d days):\n<code>%s</code>\n"
            "This key works ONLY on that device. Fake keys never work." % (esc(data), days, esc(key)),
        )
        return

    if action in ("_ban", "_del", "_reset"):
        key = text.strip().upper()
        keys = config.get("keys") or {}
        if key not in keys and action != "_del":
            lr_send_menu(uid, config, "❌ Key not found: <code>%s</code>" % esc(key))
            return
        if key not in keys:
            lr_send_menu(uid, config, "❌ Key not found: <code>%s</code>" % esc(key))
            return
        rec = keys[key]
        if not isinstance(rec, dict):
            rec = {}
            keys[key] = rec
        if action == "_ban":
            rec["banned"] = not bool(rec.get("banned"))
        elif action == "_del":
            del keys[key]
        elif action == "_reset":
            rec["device"] = ""
        config["keys"] = keys
        lr_save_config(config)
        lr_send_menu(uid, config, "✅ Done for key <code>%s</code>." % esc(key))
        return

    if action in ("video_url", "logo_url", "update_url", "channel_url") and not re.match(
        r"^https?://", text.strip(), re.I
    ):
        pending_set(uid, "lr:" + action)
        send(
            uid,
            "❌ That is not a valid URL. Send a link starting with https://",
            kb([[("❌ Cancel", "a:cancel")]]),
        )
        return

    if action == "latest_version":
        try:
            v = int(text.strip())
        except Exception:
            v = -1
        if v < 0:
            pending_set(uid, "lr:" + action)
            send(
                uid,
                "❌ Send a number, example: 5",
                kb([[("❌ Cancel", "a:cancel")]]),
            )
            return
        config["latest_version"] = v
    elif action == "announcement" and text.strip().lower() == "off":
        config["announcement"] = ""
    elif action in LR_DEFAULTS and action != "keys":
        config[action] = text.strip()
    else:
        lr_send_menu(uid, config, "❌ Unknown setting.")
        return

    ok = lr_save_config(config)
    lr_send_menu(
        uid,
        config,
        (
            "✅ <b>%s</b> updated! The app will use the new value on next open." % esc(action)
            if ok
            else "❌ Save failed. Please try again."
        ),
    )


def screen_apps(uid):
    app = current_app(uid)
    fb_prefetch(["codex/apps"])
    rows = []
    for a in app_ids()[:12]:
        mark = "✅ " if a == app else ""
        rows.append([(mark + app_name(a) + "  ·  " + a, "m:app:" + a)])
    rows.append([("➕ Add app", "a:addapp"), ("⬅️ Back", "m:home")])
    text = (
        "<b>🧩 Apps</b>\n\n"
        "Every app can have its own dialog, announcement and force-update rule.\n"
        "Hook example: <code>?config&amp;app=APPID</code>\n\n"
        "Current: <b>%s</b>"
    ) % esc(app)
    return text, kb(rows)


def screen_app(uid):
    app = current_app(uid)
    fb_prefetch(["codex/apps/" + app, "codex/apps/" + DEFAULT_APP])
    cfg = get_config(app)
    ann = short(cfg.get("announcement") or "—", 90)
    below = as_int(cfg.get("force_update_below"), 0)
    text = (
        "<b>🎛 App Control · %s</b>\n"
        "<i>%s</i>\n\n"
        "Mode: <b>%s</b>\n"
        "Title: <b>%s</b>\n"
        "Description: %s\n"
        "Announcement: %s\n"
        "Force below version: <b>%s</b>\n"
        "Expiry: <b>%s</b>\n"
        "Telegram: %s\n"
        "Update link: %s\n"
    ) % (
        esc(app_name(app)), esc(app), mode_label(cfg), esc(cfg.get("title")),
        esc(short(cfg.get("description") or "—", 80)), esc(ann),
        ("v%d" % below) if below else "off",
        esc(cfg.get("expire_date") or "off"),
        esc(short(cfg.get("telegram_link") or "—", 50)),
        esc(short(cfg.get("update_link") or "—", 50)),
    )
    rows = [
        [("🟢 Normal", "a:%s:normal" % app), ("⚫ Off", "a:%s:off" % app), ("🟢 On", "a:%s:on" % app)],
        [("🔴 Force old versions", "a:%s:force" % app), ("🚨 Force all", "a:%s:forceall" % app)],
        [("📢 Announcement", "a:%s:announce" % app), ("✏️ Title", "a:%s:title" % app)],
        [("📝 Text", "a:%s:text" % app), ("🔗 TG link", "a:%s:tglink" % app)],
        [("⬇️ Update link", "a:%s:applink" % app), ("📅 Expiry", "a:%s:expire" % app)],
        [("🧩 Switch app", "m:apps"), ("⬅️ Back", "m:home")],
    ]
    return text, kb(rows)


def screen_devices(uid):
    fb_prefetch(["codex/devices", "codex/licenses", "codex/blocks"])
    devs = devices_all()
    pending = [d for d in devs if str(d.get("status", "")).upper() == "PENDING"]
    active = [d for d in devs if str(d.get("status", "")).upper() == "ACTIVE"]
    other = [d for d in devs if str(d.get("status", "")).upper() not in ("PENDING", "ACTIVE")]
    ordered = pending + active + other
    shown = ordered[:8]
    ui_patch(uid, {"devices": [d.get("id") for d in shown]})
    lines = ["<b>📱 Devices</b>\n", "⏳ Pending: <b>%d</b>  ·  ✅ Active: <b>%d</b>  ·  🚫 Other: <b>%d</b>\n" % (len(pending), len(active), len(other))]
    rows = []
    for i, d in enumerate(shown):
        did = d.get("id", "")
        status = str(d.get("status", "?")).upper()
        icon = "⏳" if status == "PENDING" else ("✅" if status == "ACTIVE" else "🚫")
        lines.append("%s <code>%s</code>\n   %s · %s%% · %s · %s" % (
            icon, esc(short(did, 28)), esc(short(d.get("model", "Unknown"), 24)),
            esc(d.get("battery", "?")), esc(status), esc(ago(as_int(d.get("last"), 0))),
        ))
        if status == "PENDING":
            rows.append([("✅ Approve", "d:a:%d" % i), ("🚫 Block", "d:b:%d" % i), ("ℹ️ Info", "d:i:%d" % i)])
        elif status == "ACTIVE":
            rows.append([("🚫 Block", "d:b:%d" % i), ("ℹ️ Info", "d:i:%d" % i)])
        else:
            rows.append([("♻️ Unblock", "d:u:%d" % i), ("ℹ️ Info", "d:i:%d" % i)])
    if not shown:
        lines.append("\nNo devices yet. Open an injected app to register it.")
    rows.append([("➕ Approve by ID", "a:approve"), ("⬅️ Back", "m:home")])
    return "\n".join(lines), kb(rows)


def screen_keys(uid):
    fb_prefetch(["codex/licenses", "codex/devices"])
    keys = licenses_all()
    active = sum(1 for k in keys.values() if key_active(k))
    bound = sum(len((k.get("devices") or {})) for k in keys.values() if isinstance(k, dict))
    items = sorted(keys.items(), key=lambda kv: as_int(kv[1].get("createdAt"), 0), reverse=True)[:8]
    lines = [
        "<b>🔑 Licence Keys</b>\n",
        "Total: <b>%d</b>  ·  Active: <b>%d</b>  ·  Bound devices: <b>%d</b>\n" % (len(keys), active, bound),
        "<i>One key = one device. Unbound keys bind on first use.</i>\n",
    ]
    rows = []
    for key, rec in items:
        state = "✅" if key_active(rec) else "🚫"
        n = len(rec.get("devices") or {})
        lines.append("%s <code>%s</code>\n   %s · %d/%d device(s)" % (
            state, esc(key), esc(expiry_label(as_int(rec.get("expiresAt"), 0))), n, as_int(rec.get("maxDevices"), 1),
        ))
        rows.append([
            ("ℹ️ " + key[-6:], "k:i:" + key),
            ("➕30d", "k:e:%s:30" % key),
            ("🚫", "k:r:" + key),
        ])
    if not items:
        lines.append("No keys yet.")
    rows.append([("➕ Key for device", "a:genkey"), ("🎲 Random keys", "a:genlist")])
    rows.append([("🔎 Key info", "a:keyinfo"), ("⬅️ Back", "m:home")])
    return "\n".join(lines), kb(rows)


def screen_settings(uid):
    fb_prefetch(["codex/meta"])
    meta = meta_get()
    text = (
        "<b>⚙️ Settings</b>\n\n"
        "Valid days (pending): <b>%d</b>\n"
        "Valid hours: <b>%d</b>\n"
        "Support: %s\n"
        "Image: %s\n"
        "Firebase: <code>%s</code>\n\n"
        "<i>Bot token and secrets are environment variables, never shown.</i>"
    ) % (
        meta["validDays"], meta["validHours"], esc(short(meta["supportUrl"], 60)),
        esc(short(meta["imageUrl"], 60)), esc(FIREBASE_URL),
    )
    rows = [
        [("📅 Valid days", "a:valid"), ("🖼 Image", "a:image")],
        [("🔗 Support link", "a:support"), ("🩺 Health", "m:health")],
        [("🪝 Webhook info", "a:webhook"), ("🧹 Clear my state", "a:clear")],
        [("⬅️ Back", "m:home")],
    ]
    return text, kb(rows)


def screen_help(uid):
    text = (
        "<b>❓ CODEX KEY SYSTEM — commands</b>\n\n"
        "<b>App control</b>\n"
        "/apps · /app ID · /addapp ID [name] · /delapp ID\n"
        "/normal · /force VERSION · /forceall · /off · /on\n"
        "/announce TEXT · /announce off · /title TEXT · /text TEXT\n"
        "/tglink URL · /applink URL · /expire DATE|off · /minver VERSION\n\n"
        "<b>Devices</b>\n"
        "/devices · /pending · /approve DID [days|date] · /block DID\n"
        "/unblock DID · /id\n\n"
        "<b>Keys (one device each)</b>\n"
        "/keys · /genkey DID [days|date] · /genlist [count] [days]\n"
        "/keyinfo KEY · /revoke KEY · /unbind KEY · /extend KEY days\n"
        "/enable KEY · /disable KEY\n\n"
        "<b>Login Remote (CODEX login popup)</b>\n"
        "/remote · /loginremote\n\n"
        "<b>System</b>\n"
        "/stats · /health · /webhook · /setwebhook URL · /delwebhook\n"
        "/logs · /broadcast TEXT · /menu"
    )
    return text, kb([[("⬅️ Back", "m:home")]])


# --------------------------------------------------------------------------
# screens for info
# --------------------------------------------------------------------------

def device_info_text(did):
    did = clean_id(did)
    d = device_get(did)
    if not d:
        return "<b>Device not found.</b>"
    active, exp = device_active(did)
    key, _ = key_for_device(did)
    return (
        "<b>📱 Device</b>\n"
        "ID: <code>%s</code>\n"
        "Model: %s\nBattery: %s%%\nApp: %s\nStatus: %s\n"
        "First seen: %s\nLast seen: %s\nKey: <code>%s</code>\nExpiry: %s\nBlocked: %s"
    ) % (
        esc(did), esc(d.get("model", "Unknown")), esc(d.get("battery", "?")),
        esc(d.get("app", DEFAULT_APP)), "ACTIVE" if active else esc(d.get("status", "PENDING")),
        esc(expiry_label(as_int(d.get("first"), 0))), esc(ago(as_int(d.get("last"), 0))),
        esc(key or "—"), esc(expiry_label(exp)), "yes" if is_blocked(did) else "no",
    )


def key_info_text(key):
    key = str(key or "").upper()
    rec = get_license(key)
    if not isinstance(rec, dict):
        return "<b>Key not found.</b>"
    devs = rec.get("devices") or {}
    lines = [
        "<b>🔑 Key</b> <code>%s</code>\n" % esc(key),
        "State: %s\n" % ("ACTIVE" if key_active(rec) else "DISABLED/EXPIRED"),
        "Created: %s\n" % esc(expiry_label(as_int(rec.get("createdAt"), 0))),
        "Expiry: %s\n" % esc(expiry_label(as_int(rec.get("expiresAt"), 0))),
        "Max devices: %s\n" % as_int(rec.get("maxDevices"), 1),
        "Label: %s\n" % esc(rec.get("label", "—")),
    ]
    if devs:
        lines.append("\nDevices:\n")
        for did, info in list(devs.items())[:5]:
            lines.append("• <code>%s</code> — %s\n" % (esc(short(did, 24)), esc((info or {}).get("name", "device"))))
    else:
        lines.append("\nNo device bound yet.")
    return "".join(lines)


# --------------------------------------------------------------------------
# pending text input
# --------------------------------------------------------------------------

def ask(uid, action, text, data=""):
    pending_set(uid, action, "input", data)
    send(uid, text, kb([[("❌ Cancel", "a:cancel")]]))


def handle_pending(uid, text):
    p = pending_get(uid)
    action = str(p.get("action") or "")
    if not action:
        return False
    data = str(p.get("data") or "")
    pending_clear(uid)
    if action.startswith("lr:"):
        lr_handle_pending(uid, action[3:], text, data)
        return True

    app = clean_app(data) if data else current_app(uid)

    if action == "title":
        save_config(app, {"title": short(text, 60)})
        send(uid, "✅ Title saved for <b>%s</b>." % esc(app), main_kb(uid))
    elif action == "text":
        save_config(app, {"description": short(text, 300)})
        send(uid, "✅ Description saved.", main_kb(uid))
    elif action == "announce":
        if text.strip().lower() in ("off", "none", "clear"):
            save_config(app, {"announcement": "", "announcement_id": int(time.time())})
            send(uid, "✅ Announcement cleared.", main_kb(uid))
        else:
            save_config(app, {"announcement": short(text, 500), "announcement_id": int(time.time())})
            send(uid, "✅ Announcement saved for <b>%s</b>." % esc(app), main_kb(uid))
    elif action == "tglink":
        save_config(app, {"telegram_link": text.strip()[:300]})
        send(uid, "✅ Telegram link saved.", main_kb(uid))
    elif action == "applink":
        save_config(app, {"update_link": text.strip()[:300]})
        send(uid, "✅ Update link saved.", main_kb(uid))
    elif action == "expire":
        val = text.strip()
        if val.lower() in ("off", "none", "0", ""):
            save_config(app, {"expire_date": ""})
            send(uid, "✅ Expiry removed.", main_kb(uid))
        else:
            save_config(app, {"expire_date": val[:10]})
            send(uid, "✅ Expiry set to <b>%s</b>." % esc(val[:10]), main_kb(uid))
    elif action == "force":
        ver = as_int(text, 0)
        if ver <= 0:
            send(uid, "Send a positive version code, for example <code>48</code>.", main_kb(uid))
        else:
            save_config(app, {
                "enabled": True, "show_dialog": True, "force_update": False,
                "force_update_below": ver, "latest_version": ver,
            })
            send(uid, (
                "✅ <b>Force update armed</b>\n\n"
                "App: <b>%s</b>\nApps below <b>v%d</b> will see only Update Now.\n"
                "Version <b>v%d</b> and above will run normally."
            ) % (esc(app), ver, ver), main_kb(uid))
    elif action == "minver":
        ver = as_int(text, 0)
        save_config(app, {"latest_version": max(0, ver)})
        send(uid, "✅ Latest version set to <b>v%d</b>." % max(0, ver), main_kb(uid))
    elif action == "genkey":
        parts = text.split()
        did = clean_id(parts[0] if parts else "")
        token = parts[1] if len(parts) > 1 else "30"
        if len(did) < 8:
            send(uid, "Send: <code>DEVICEID [days|date]</code>", main_kb(uid))
        else:
            try:
                key, rec = create_key(did, token)
                send(uid, (
                    "✅ <b>Device key created</b>\n\n"
                    "Device: <code>%s</code>\nKey: <code>%s</code>\nExpiry: %s\n\n"
                    "This key is bound to that one device."
                ) % (esc(did), esc(key), esc(expiry_label(rec["expiresAt"]))), main_kb(uid))
            except Exception as exc:
                send(uid, "❌ Could not create key: %s" % esc(type(exc).__name__), main_kb(uid))
    elif action == "genlist":
        parts = text.split()
        count = max(1, min(20, as_int(parts[0] if parts else "1", 1)))
        token = parts[1] if len(parts) > 1 else "30"
        keys = []
        for _ in range(count):
            key, _rec = create_key(None, token)
            keys.append(key)
        send(uid, "✅ <b>%d unbound key(s)</b> created:\n\n%s\n\n<i>Each key binds to the first device that uses it.</i>" % (
            len(keys), "\n".join("<code>%s</code>" % esc(k) for k in keys)), main_kb(uid))
    elif action == "approve":
        parts = text.split()
        did = clean_id(parts[0] if parts else "")
        token = parts[1] if len(parts) > 1 else "30"
        if len(did) < 8:
            send(uid, "Send: <code>DEVICEID [days|date]</code>", main_kb(uid))
        else:
            exp = approve_device(did, token)
            send(uid, "✅ Approved <code>%s</code> until <b>%s</b>." % (esc(did), esc(expiry_label(exp))), main_kb(uid))
    elif action == "block":
        parts = text.split(maxsplit=1)
        did = clean_id(parts[0] if parts else "")
        reason = parts[1] if len(parts) > 1 else "blocked by admin"
        if len(did) < 8:
            send(uid, "Send: <code>DEVICEID [reason]</code>", main_kb(uid))
        else:
            block_device(did, reason)
            send(uid, "🚫 Blocked <code>%s</code>." % esc(did), main_kb(uid))
    elif action == "unblock":
        did = clean_id(text.split()[0] if text.split() else "")
        if len(did) < 8:
            send(uid, "Send the device ID.", main_kb(uid))
        else:
            unblock_device(did)
            send(uid, "♻️ Unblocked <code>%s</code>." % esc(did), main_kb(uid))
    elif action == "keyinfo":
        key = text.strip().upper()
        send(uid, key_info_text(key), main_kb(uid))
    elif action == "revoke":
        ok, msg = revoke_key(text.strip().upper())
        send(uid, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif action == "unbind":
        ok, msg = unbind_key(text.strip().upper())
        send(uid, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif action == "extend":
        parts = text.split()
        key = parts[0].upper() if parts else ""
        token = parts[1] if len(parts) > 1 else "30"
        ok, msg = extend_key(key, token)
        send(uid, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif action == "addapp":
        parts = text.split(maxsplit=1)
        app_id = clean_app(parts[0] if parts else "")
        name = parts[1] if len(parts) > 1 else app_id
        if app_id == DEFAULT_APP:
            send(uid, "❌ That id is reserved.", main_kb(uid))
        else:
            ensure_app(app_id, name)
            set_current_app(uid, app_id)
            send(uid, "✅ App <b>%s</b> added. Hook: <code>?config&amp;app=%s</code>" % (esc(name), esc(app_id)), main_kb(uid))
    elif action == "delapp":
        app_id = clean_app(text.split()[0] if text.split() else "")
        if app_id == DEFAULT_APP:
            send(uid, "❌ The default app cannot be deleted.", main_kb(uid))
        else:
            fb_delete("codex/apps/" + app_id)
            set_current_app(uid, DEFAULT_APP)
            send(uid, "✅ App deleted.", main_kb(uid))
    elif action == "valid":
        days = max(1, min(3650, as_int(text, DEFAULT_VALID_DAYS)))
        fb_patch("codex/meta", {"validDays": days})
        send(uid, "✅ Valid days set to <b>%d</b>." % days, main_kb(uid))
    elif action == "support":
        fb_patch("codex/meta", {"supportUrl": text.strip()[:300]})
        send(uid, "✅ Support link saved.", main_kb(uid))
    elif action == "image":
        fb_patch("codex/meta", {"imageUrl": text.strip()[:300]})
        send(uid, "✅ Image URL saved.", main_kb(uid))
    elif action == "broadcast":
        sent = 0
        for admin in ADMIN_IDS:
            r = send(admin, "<b>📢 Broadcast</b>\n\n" + esc(text[:3000]))
            if r.get("ok"):
                sent += 1
        send(uid, "✅ Broadcast sent to %d admin(s)." % sent, main_kb(uid))
    elif action in ("enable", "disable"):
        key = text.strip().upper()
        rec = get_license(key)
        if not isinstance(rec, dict):
            send(uid, "❌ Key not found.", main_kb(uid))
        else:
            fb_patch("codex/licenses/" + key, {"enabled": action == "enable"})
            send(uid, "✅ Key %s." % ("enabled" if action == "enable" else "disabled"), main_kb(uid))
    elif action == "setwebhook":
        url = text.strip()
        if not url.startswith("https://"):
            send(uid, "❌ HTTPS URL required.", main_kb(uid))
        else:
            payload = {"url": url}
            if WEBHOOK_SECRET:
                payload["secret_token"] = WEBHOOK_SECRET
            r = tg("setWebhook", payload)
            send(uid, ("✅ Webhook set." if r.get("ok") else "❌ Failed: %s" % esc(r.get("description", ""))), main_kb(uid))
    else:
        send(uid, "State cleared.", main_kb(uid))
    return True


# --------------------------------------------------------------------------
# callbacks
# --------------------------------------------------------------------------

def handle_callback(cb):
    uid = str(((cb.get("from") or {}).get("id")) or "")
    data = str(cb.get("data") or "")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or uid
    mid = message.get("message_id")
    answer_cb(cb.get("id"), "")
    if not is_admin(uid):
        send(chat_id, admin_denied(uid))
        return

    def show(text, keyboard):
        if mid:
            r = edit(chat_id, mid, text, keyboard)
            if not r.get("ok"):
                send(chat_id, text, keyboard)
        else:
            send(chat_id, text, keyboard)

    if data == "lrm:home":
        show(*lr_screen())
        return
    if lr_is_callback(data):
        lr_handle_callback(uid, chat_id, mid, data, show)
        return

    if data == "m:home" or data == "m:menu":
        show(*screen_home(uid))
    elif data == "m:apps":
        show(*screen_apps(uid))
    elif data.startswith("m:app:"):
        set_current_app(uid, data[6:])
        show(*screen_app(uid))
    elif data == "m:dev":
        show(*screen_devices(uid))
    elif data == "m:keys":
        show(*screen_keys(uid))
    elif data == "m:set":
        show(*screen_settings(uid))
    elif data == "m:help":
        show(*screen_help(uid))
    elif data == "m:stats":
        show(*screen_stats(uid))
    elif data == "m:health":
        show(*screen_health(uid))
    elif data == "a:cancel":
        pending_clear(uid)
        show(*screen_home(uid))
    elif data == "a:addapp":
        ask(uid, "addapp", "Send <code>APPID [name]</code>.\nExample: <code>whatsapp WhatsApp Mod</code>")
    elif data == "a:delapp":
        ask(uid, "delapp", "Send the app id to delete.")
    elif data == "a:approve":
        ask(uid, "approve", "Send <code>DEVICEID [days|date]</code>.\nExample: <code>d_abc... 30</code>")
    elif data == "a:genkey":
        ask(uid, "genkey", "Send <code>DEVICEID [days|date]</code>.\nThe key will be bound to that device.")
    elif data == "a:genlist":
        ask(uid, "genlist", "Send <code>COUNT [days|date]</code>.\nExample: <code>5 30</code>")
    elif data == "a:keyinfo":
        ask(uid, "keyinfo", "Send the licence key.")
    elif data == "a:valid":
        ask(uid, "valid", "Send pending valid days (1–3650).")
    elif data == "a:image":
        ask(uid, "image", "Send the image URL (https).")
    elif data == "a:support":
        ask(uid, "support", "Send the support / Telegram URL.")
    elif data == "a:webhook":
        r = tg("getWebhookInfo", {})
        info = r.get("result") or {}
        text = (
            "<b>🪝 Webhook</b>\n\nURL: <code>%s</code>\nPending: %s\nLast error: %s"
        ) % (esc(info.get("url") or "not set"), esc(info.get("pending_update_count", 0)),
             esc(info.get("last_error_message") or "none"))
        show(text, kb([[("⬅️ Back", "m:set")]]))
    elif data == "a:clear":
        pending_clear(uid)
        fb_delete("codex/ui/" + uid)
        show("✅ Your bot state was cleared.", kb([[("⬅️ Back", "m:home")]]))
    elif data.startswith("d:"):
        handle_device_cb(uid, chat_id, mid, data, show)
    elif data.startswith("k:"):
        handle_key_cb(uid, data, show)
    elif data.startswith("a:"):
        handle_app_action(uid, data, show)
    else:
        show(*screen_home(uid))


def handle_device_cb(uid, chat_id, mid, data, show):
    parts = data.split(":")
    if len(parts) < 3:
        show(*screen_devices(uid))
        return
    action = parts[1]
    try:
        idx = int(parts[2])
    except Exception:
        idx = -1
    ids = ui_get(uid).get("devices") or []
    did = clean_id(ids[idx]) if 0 <= idx < len(ids) else ""
    if not did:
        show(*screen_devices(uid))
        return
    if action == "a":
        exp = approve_device(did, "30")
        send(chat_id, "✅ Approved <code>%s</code> until <b>%s</b>." % (esc(did), esc(expiry_label(exp))))
        show(*screen_devices(uid))
    elif action == "b":
        block_device(did, "blocked from panel")
        show(*screen_devices(uid))
    elif action == "u":
        unblock_device(did)
        show(*screen_devices(uid))
    elif action == "i":
        show(device_info_text(did), kb([[("⬅️ Back", "m:dev")]]))
    else:
        show(*screen_devices(uid))


def handle_key_cb(uid, data, show):
    parts = data.split(":")
    if len(parts) < 3:
        show(*screen_keys(uid))
        return
    action = parts[1]
    key = parts[2].upper()
    if action == "i":
        show(key_info_text(key), kb([[("⬅️ Back", "m:keys")]]))
    elif action == "r":
        revoke_key(key)
        show(*screen_keys(uid))
    elif action == "u":
        unbind_key(key)
        show(*screen_keys(uid))
    elif action == "e":
        extend_key(key, "30")
        show(*screen_keys(uid))
    else:
        show(*screen_keys(uid))


def handle_app_action(uid, data, show):
    parts = data.split(":")
    if len(parts) < 3:
        show(*screen_home(uid))
        return
    app = clean_app(parts[1])
    action = parts[2]
    set_current_app(uid, app)
    if action == "normal":
        save_config(app, {"enabled": True, "show_dialog": True, "force_update": False, "force_update_below": 0})
        show(*screen_app(uid))
    elif action == "forceall":
        save_config(app, {"enabled": True, "show_dialog": True, "force_update": True})
        show(*screen_app(uid))
    elif action == "off":
        save_config(app, {"enabled": False})
        show(*screen_app(uid))
    elif action == "on":
        save_config(app, {"enabled": True, "show_dialog": True})
        show(*screen_app(uid))
    elif action == "force":
        ask(uid, "force", "Send the new version code, e.g. <code>48</code>.\nApps below it will be forced to update; v48+ will run.", app)
    elif action == "announce":
        ask(uid, "announce", "Send the announcement text, or <code>off</code> to clear.", app)
    elif action == "title":
        ask(uid, "title", "Send the dialog title.", app)
    elif action == "text":
        ask(uid, "text", "Send the description text.", app)
    elif action == "tglink":
        ask(uid, "tglink", "Send the Telegram link.", app)
    elif action == "applink":
        ask(uid, "applink", "Send the update/download link.", app)
    elif action == "expire":
        ask(uid, "expire", "Send expiry date <code>YYYY-MM-DD</code>, or <code>off</code>.", app)
    else:
        show(*screen_app(uid))


def screen_stats(uid):
    fb_prefetch(["codex/apps", "codex/devices", "codex/licenses", "codex/blocks", "codex/meta"])
    devs = devices_all()
    keys = licenses_all()
    blocks = fb_get("codex/blocks", {}) or {}
    pending = sum(1 for d in devs if str(d.get("status", "")).upper() == "PENDING")
    active = sum(1 for d in devs if str(d.get("status", "")).upper() == "ACTIVE")
    text = (
        "<b>📊 Statistics</b>\n\n"
        "Apps: <b>%d</b>\nDevices: <b>%d</b>  ·  Active: <b>%d</b>  ·  Pending: <b>%d</b>\n"
        "Blocked: <b>%d</b>\nKeys: <b>%d</b>  ·  Active: <b>%d</b>\n"
        "Bound devices: <b>%d</b>\n\n"
        "<i>Firebase: %s</i>"
    ) % (
        len(app_ids()), len(devs), active, pending, len(blocks), len(keys),
        sum(1 for k in keys.values() if key_active(k)),
        sum(len(k.get("devices") or {}) for k in keys.values()),
        "connected" if fb_ping() else "unreachable",
    )
    return text, kb([[("🔄 Refresh", "m:stats"), ("⬅️ Back", "m:home")]])


def screen_health(uid):
    data = api_health()
    text = (
        "<b>🩺 Health</b>\n\n"
        "Bot: <b>%s</b>\nVersion: %s\nFirebase: <b>%s</b>\n"
        "Apps: %d · Devices: %d · Keys: %d\nTime: %s"
    ) % (
        esc(data["bot"]), esc(data["version"]),
        "✅ connected" if data["firebase"] else "❌ unreachable",
        data["apps"], data["devices"], data["keys"],
        esc(datetime.now().strftime("%d %b %H:%M")),
    )
    return text, kb([[("🔄 Refresh", "m:health"), ("⬅️ Back", "m:set")]])


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def handle_command(uid, chat_id, text):
    if not text.startswith("/"):
        return False
    parts = text.split(maxsplit=1)
    cmd = parts[0][1:].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    app = current_app(uid)

    if cmd == "id":
        send(chat_id, "Your Telegram ID: <code>%s</code>" % esc(uid))
        return True
    if not is_admin(uid):
        send(chat_id, admin_denied(uid))
        return True

    if cmd in ("remote", "loginremote", "start", "menu"):
        lr_send_menu(chat_id, lr_load_config(True))
        return True
    if cmd in ("ks", "keysystem", "panel"):
        send(chat_id, *screen_home(uid))
    elif cmd == "help":
        send(chat_id, *screen_help(uid))
    elif cmd == "apps":
        send(chat_id, *screen_apps(uid))
    elif cmd == "app":
        if arg:
            set_current_app(uid, arg)
        send(chat_id, *screen_app(uid))
    elif cmd == "addapp":
        bits = arg.split(maxsplit=1)
        if not bits:
            send(chat_id, "Usage: /addapp APPID [name]")
        else:
            app_id = ensure_app(bits[0], bits[1] if len(bits) > 1 else bits[0])
            set_current_app(uid, app_id)
            send(chat_id, "✅ App <b>%s</b> added.\nHook: <code>?config&amp;app=%s</code>" % (esc(app_id), esc(app_id)))
    elif cmd == "delapp":
        app_id = clean_app(arg)
        if app_id == DEFAULT_APP:
            send(chat_id, "❌ Default app cannot be deleted.")
        else:
            fb_delete("codex/apps/" + app_id)
            set_current_app(uid, DEFAULT_APP)
            send(chat_id, "✅ Deleted <b>%s</b>." % esc(app_id))
    elif cmd == "normal":
        save_config(app, {"enabled": True, "show_dialog": True, "force_update": False, "force_update_below": 0})
        send(chat_id, "🟢 Normal mode for <b>%s</b>." % esc(app), main_kb(uid))
    elif cmd == "force":
        ver = as_int(arg, 0)
        if ver <= 0:
            ask(uid, "force", "Send the new version code, e.g. <code>48</code>.", app)
        else:
            save_config(app, {"enabled": True, "show_dialog": True, "force_update": False, "force_update_below": ver, "latest_version": ver})
            send(chat_id, "🔴 Force update armed: apps below <b>v%d</b> are blocked; v%d+ runs." % (ver, ver), main_kb(uid))
    elif cmd == "forceall":
        save_config(app, {"enabled": True, "show_dialog": True, "force_update": True})
        send(chat_id, "🚨 Force-all ON: every app must update.", main_kb(uid))
    elif cmd == "off":
        save_config(app, {"enabled": False})
        send(chat_id, "⚫ Dialog OFF.", main_kb(uid))
    elif cmd == "on":
        save_config(app, {"enabled": True, "show_dialog": True})
        send(chat_id, "🟢 Dialog ON.", main_kb(uid))
    elif cmd == "announce":
        if arg.lower() in ("off", "none", "clear"):
            save_config(app, {"announcement": "", "announcement_id": int(time.time())})
            send(chat_id, "✅ Announcement cleared.", main_kb(uid))
        elif arg:
            save_config(app, {"announcement": short(arg, 500), "announcement_id": int(time.time())})
            send(chat_id, "✅ Announcement saved.", main_kb(uid))
        else:
            ask(uid, "announce", "Send the announcement text.", app)
    elif cmd == "title":
        if arg:
            save_config(app, {"title": short(arg, 60)})
            send(chat_id, "✅ Title saved.", main_kb(uid))
        else:
            ask(uid, "title", "Send the dialog title.", app)
    elif cmd in ("text", "desc"):
        if arg:
            save_config(app, {"description": short(arg, 300)})
            send(chat_id, "✅ Description saved.", main_kb(uid))
        else:
            ask(uid, "text", "Send the description text.", app)
    elif cmd == "tglink":
        if arg:
            save_config(app, {"telegram_link": arg[:300]})
            send(chat_id, "✅ Telegram link saved.", main_kb(uid))
        else:
            ask(uid, "tglink", "Send the Telegram link.", app)
    elif cmd == "applink":
        if arg:
            save_config(app, {"update_link": arg[:300]})
            send(chat_id, "✅ Update link saved.", main_kb(uid))
        else:
            ask(uid, "applink", "Send the update link.", app)
    elif cmd == "expire":
        if arg.lower() in ("off", "none", "0", ""):
            save_config(app, {"expire_date": ""})
            send(chat_id, "✅ Expiry removed.", main_kb(uid))
        else:
            save_config(app, {"expire_date": arg[:10]})
            send(chat_id, "✅ Expiry set to <b>%s</b>." % esc(arg[:10]), main_kb(uid))
    elif cmd == "minver":
        ver = as_int(arg, 0)
        save_config(app, {"latest_version": max(0, ver)})
        send(chat_id, "✅ Latest version set to <b>v%d</b>." % max(0, ver), main_kb(uid))
    elif cmd == "devices":
        send(chat_id, *screen_devices(uid))
    elif cmd == "pending":
        devs = [d for d in devices_all() if str(d.get("status", "")).upper() == "PENDING"]
        if not devs:
            send(chat_id, "No pending devices.", main_kb(uid))
        else:
            send(chat_id, "⏳ <b>%d pending</b>\n\n%s" % (len(devs), "\n".join("<code>%s</code> · %s" % (esc(short(d.get("id"), 30)), esc(short(d.get("model", "?"), 20))) for d in devs[:15])), main_kb(uid))
    elif cmd == "approve":
        bits = arg.split()
        did = clean_id(bits[0] if bits else "")
        token = bits[1] if len(bits) > 1 else "30"
        if len(did) < 8:
            ask(uid, "approve", "Send <code>DEVICEID [days|date]</code>.", "")
        else:
            exp = approve_device(did, token)
            send(chat_id, "✅ Approved <code>%s</code> until <b>%s</b>." % (esc(did), esc(expiry_label(exp))), main_kb(uid))
    elif cmd == "block":
        bits = arg.split(maxsplit=1)
        did = clean_id(bits[0] if bits else "")
        if len(did) < 8:
            ask(uid, "block", "Send <code>DEVICEID [reason]</code>.", "")
        else:
            block_device(did, bits[1] if len(bits) > 1 else "blocked by admin")
            send(chat_id, "🚫 Blocked <code>%s</code>." % esc(did), main_kb(uid))
    elif cmd == "unblock":
        did = clean_id(arg.split()[0] if arg.split() else "")
        if len(did) < 8:
            ask(uid, "unblock", "Send the device ID.", "")
        else:
            unblock_device(did)
            send(chat_id, "♻️ Unblocked <code>%s</code>." % esc(did), main_kb(uid))
    elif cmd == "keys":
        send(chat_id, *screen_keys(uid))
    elif cmd == "genkey":
        bits = arg.split()
        did = clean_id(bits[0] if bits else "")
        token = bits[1] if len(bits) > 1 else "30"
        if len(did) < 8:
            ask(uid, "genkey", "Send <code>DEVICEID [days|date]</code>.", "")
        else:
            key, rec = create_key(did, token)
            send(chat_id, "✅ Key: <code>%s</code>\nDevice: <code>%s</code>\nExpiry: %s" % (esc(key), esc(did), esc(expiry_label(rec["expiresAt"]))), main_kb(uid))
    elif cmd == "genlist":
        bits = arg.split()
        count = max(1, min(20, as_int(bits[0] if bits else "1", 1)))
        token = bits[1] if len(bits) > 1 else "30"
        keys = [create_key(None, token)[0] for _ in range(count)]
        send(chat_id, "✅ %d keys:\n\n%s" % (len(keys), "\n".join("<code>%s</code>" % esc(k) for k in keys)), main_kb(uid))
    elif cmd == "keyinfo":
        key = arg.strip().upper()
        if not key:
            ask(uid, "keyinfo", "Send the licence key.", "")
        else:
            send(chat_id, key_info_text(key), main_kb(uid))
    elif cmd == "revoke":
        if not arg.strip():
            ask(uid, "revoke", "Send the licence key to revoke.", "")
        else:
            ok, msg = revoke_key(arg)
            send(chat_id, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif cmd == "unbind":
        if not arg.strip():
            ask(uid, "unbind", "Send the licence key to unbind.", "")
        else:
            ok, msg = unbind_key(arg)
            send(chat_id, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif cmd == "extend":
        bits = arg.split()
        if not bits:
            ask(uid, "extend", "Send <code>KEY [days|date]</code>.", "")
        else:
            key = bits[0]
            token = bits[1] if len(bits) > 1 else "30"
            ok, msg = extend_key(key, token)
            send(chat_id, ("✅ " if ok else "❌ ") + esc(msg), main_kb(uid))
    elif cmd in ("enable", "disable"):
        if not arg.strip():
            ask(uid, cmd, "Send the licence key.", "")
        else:
            key = arg.strip().upper()
            rec = get_license(key)
            if not isinstance(rec, dict):
                send(chat_id, "❌ Key not found.", main_kb(uid))
            else:
                fb_patch("codex/licenses/" + key, {"enabled": cmd == "enable"})
                send(chat_id, "✅ Key %s." % ("enabled" if cmd == "enable" else "disabled"), main_kb(uid))
    elif cmd == "stats":
        send(chat_id, *screen_stats(uid))
    elif cmd == "health":
        send(chat_id, *screen_health(uid))
    elif cmd == "webhook":
        r = tg("getWebhookInfo", {})
        info = r.get("result") or {}
        send(chat_id, "<b>🪝 Webhook</b>\nURL: <code>%s</code>\nPending: %s\nLast error: %s" % (
            esc(info.get("url") or "not set"), esc(info.get("pending_update_count", 0)),
            esc(info.get("last_error_message") or "none")))
    elif cmd == "setwebhook":
        if not arg.startswith("https://"):
            ask(uid, "setwebhook", "Send the HTTPS webhook URL.", "")
        else:
            payload = {"url": arg}
            if WEBHOOK_SECRET:
                payload["secret_token"] = WEBHOOK_SECRET
            r = tg("setWebhook", payload)
            send(chat_id, "✅ Webhook set." if r.get("ok") else "❌ %s" % esc(r.get("description", "")))
    elif cmd == "delwebhook":
        r = tg("deleteWebhook", {"drop_pending_updates": False})
        send(chat_id, "✅ Webhook deleted." if r.get("ok") else "❌ %s" % esc(r.get("description", "")))
    elif cmd == "logs":
        events = fb_get("codex/events", {}) or {}
        rows = sorted(events.items(), key=lambda kv: as_int((kv[1] or {}).get("at"), 0), reverse=True)[:20]
        lines = ["<b>🧾 Recent events</b>\n"] + [
            "%s · %s · %s" % (esc(datetime.fromtimestamp(as_int((v or {}).get("at"), 0) / 1000).strftime("%d %b %H:%M")),
                              esc((v or {}).get("kind", "?")), esc(short((v or {}).get("did") or (v or {}).get("key") or (v or {}).get("app") or "", 30)))
            for _, v in rows
        ]
        send(chat_id, "\n".join(lines) if rows else "No events yet.", main_kb(uid))
    elif cmd == "broadcast":
        if arg:
            ask(uid, "broadcast", "Send the broadcast text.", "")
        else:
            send(chat_id, "Usage: /broadcast TEXT")
    elif cmd == "backup":
        send(chat_id, "Use the Key Studio panel for a full JSON export, or /stats for counts.", main_kb(uid))
    else:
        send(chat_id, "Unknown command. /help", main_kb(uid))
    return True


# --------------------------------------------------------------------------
# update processing
# --------------------------------------------------------------------------

def process_update(upd):
    try:
        if "message" in upd:
            msg = upd["message"]
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            uid = str((msg.get("from") or {}).get("id") or "")
            text = (msg.get("text") or "").strip()
            if not chat_id or not uid:
                return
            if text.startswith("/"):
                handle_command(uid, chat_id, text)
            elif is_admin(uid):
                if not handle_pending(uid, text):
                    send(chat_id, "Use /menu.", main_kb(uid))
        elif "callback_query" in upd:
            handle_callback(upd["callback_query"])
    except Exception as exc:
        print("update error", type(exc).__name__)


# --------------------------------------------------------------------------
# HTTP handler (Vercel / any WSGI-less host)
# --------------------------------------------------------------------------

_PANEL_CACHE = {"html": ""}


def panel_html():
    """Panel ko function se serve karo, taake static routing ki zaroorat na pade."""
    if _PANEL_CACHE["html"]:
        return _PANEL_CACHE["html"]
    here = os.path.dirname(os.path.abspath(__file__))
    for rel in ("../panel/index.html", "panel/index.html"):
        path = os.path.normpath(os.path.join(here, rel))
        try:
            with open(path, "r", encoding="utf-8") as fh:
                _PANEL_CACHE["html"] = fh.read()
                return _PANEL_CACHE["html"]
        except Exception:
            continue
    return ""


class handler(BaseHTTPRequestHandler):
    server_version = "CodexKeySystem/" + APP_VERSION

    def _send(self, code, body, content_type="application/json", extra=None):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            # API checks pehle: Vercel rewrite root requests ko ?panel=1 deta hai,
            # is liye ?health / ?config / ?codex=state ko panel se pehle handle karna zaroori hai.
            if (q.get("verify") or [""])[0]:
                key = (q.get("verify") or [""])[0].strip().upper()
                device = (q.get("device") or [""])[0].strip()
                self._send(200, json.dumps(lr_verify_key(key, device), ensure_ascii=False))
                return
            if (q.get("config") or [""])[0] == "1":
                cfg = lr_load_config(True)
                self._send(200, json.dumps(lr_public_config(cfg), ensure_ascii=False))
                return
            if (q.get("diag") or [""])[0] == "1":
                self._send(200, json.dumps({
                    "me": tg("getMe"),
                    "webhook": tg("getWebhookInfo"),
                }, ensure_ascii=False))
                return
            if (q.get("testmenu") or [""])[0] == "1":
                config = lr_load_config(True)
                r = send(admin_first(), lr_menu_text(config), lr_menu_kb(config))
                self._send(200, json.dumps(r, ensure_ascii=False))
                return
            if (q.get("setup") or [""])[0] == "1":
                host = (self.headers.get("x-forwarded-host") or self.headers.get("host") or "").split(",")[0].strip()
                payload = {
                    "url": "https://" + host + "/api/index",
                    "allowed_updates": ["message", "callback_query"],
                    "drop_pending_updates": False,
                }
                if WEBHOOK_SECRET:
                    payload["secret_token"] = WEBHOOK_SECRET
                self._send(200, json.dumps(tg("setWebhook", payload), ensure_ascii=False))
                return
            if "config" in q or parsed.path.rstrip("/").endswith("/config"):
                app = clean_app((q.get("app") or [DEFAULT_APP])[0])
                self._send(200, json.dumps(api_config(app), ensure_ascii=False))
                return
            if (q.get("codex") or [""])[0] == "state":
                self._send(200, api_state(q), "text/plain")
                return
            if "health" in q:
                self._send(200, json.dumps(api_health(), ensure_ascii=False))
                return
            if "panel" in q or parsed.path in ("/panel", "/panel/", "/panel/index.html", "/index.html"):
                page = panel_html()
                if page:
                    self._send(200, page, "text/html")
                    return
            self._send(200, json.dumps({
                "ok": True, "bot": "CODEX KEY SYSTEM", "version": APP_VERSION,
                "endpoints": ["?config&app=ID", "?codex=state&did=...", "?health", "?verify=KEY&device=ID"],
            }, ensure_ascii=False))
        except Exception as exc:
            print("GET error", type(exc).__name__)
            self._send(500, json.dumps({"ok": False, "error": "server"}))

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length).decode("utf-8", "replace") if length else "{}"
            upd = json.loads(raw or "{}")
            if isinstance(upd, dict) and upd.get("codex") == "request":
                did = clean_id(upd.get("did"))
                if did:
                    device_patch(did, {"model": short(upd.get("model"), 60), "battery": as_int(upd.get("battery"), -1), "last": now_ms(), "status": "PENDING"})
            else:
                if WEBHOOK_SECRET:
                    got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                    if got != WEBHOOK_SECRET:
                        self._send(403, b'{"ok":false}')
                        return
                process_update(upd)
        except Exception as exc:
            print("POST error", type(exc).__name__)
        self._send(200, b'{"ok":true}')

    def log_message(self, *args):
        pass


# --------------------------------------------------------------------------
# polling mode
# --------------------------------------------------------------------------

def main():
    if not BOT_TOKEN:
        print("BOT_TOKEN missing")
        return
    print("CODEX KEY SYSTEM polling, admins:", len(ADMIN_IDS), "firebase:", bool(FIREBASE_URL))
    tg("deleteWebhook", {"drop_pending_updates": False})
    offset = 0
    while True:
        r = tg("getUpdates", {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]})
        if r.get("ok"):
            for upd in r.get("result", []):
                offset = upd.get("update_id", offset) + 1
                process_update(upd)
        else:
            time.sleep(3)


if __name__ == "__main__":
    main()
