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
CANON_PATH = "codex/keys"
CANON_KINDS = ("licence", "login")
KEY_STATUSES = ("active", "banned", "revoked", "disabled", "expired")
PENDING_TTL_MS = 15 * 60 * 1000
MIGRATION_BACKUP_PATH = "codex/backups"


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
KEY_SECRET = env("KEY_SECRET", "")
# Dedicated WEBHOOK_SECRET is preferred; when unset, the configured KEY_SECRET is
# used as the webhook secret so the webhook never runs unauthenticated.
WEBHOOK_SECRET = env("WEBHOOK_SECRET") or KEY_SECRET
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


# --------------------------------------------------------------------------
# Canonical key model + legacy migration
# --------------------------------------------------------------------------

def _record_status(rec, kind):
    """Derive canonical status without mutating legacy data."""
    if not isinstance(rec, dict):
        return "revoked"
    if kind == "login":
        if rec.get("banned"):
            return "banned"
        exp = as_int(rec.get("expiry"), 0)
        if exp and exp <= now_ms():
            return "expired"
        return "active"
    if rec.get("revokedAt"):
        return "revoked"
    if rec.get("enabled") is False:
        return "disabled"
    exp = as_int(rec.get("expiresAt"), 0)
    if exp and exp <= now_ms():
        return "expired"
    return "active"


def canonical_from_legacy(key, rec, kind):
    key = str(key or "").strip().upper()
    rec = rec if isinstance(rec, dict) else {}
    if kind == "login":
        device = clean_id(rec.get("device") or "")
        return {
            "key_id": key,
            "kind": "login",
            "status": _record_status(rec, "login"),
            "device_id": device,
            "app_id": clean_app(rec.get("app_id") or DEFAULT_APP),
            "expires_at": as_int(rec.get("expiry"), 0),
            "updated_at": as_int(rec.get("updated_at") or rec.get("created"), 0),
            "created_at": as_int(rec.get("created"), 0),
            "banned": bool(rec.get("banned")),
            "label": short(rec.get("label") or "Login Remote", 60),
        }
    devices = rec.get("devices") if isinstance(rec.get("devices"), dict) else {}
    clean_devices = {}
    for did, info in devices.items():
        did_clean = clean_id(did)
        if did_clean:
            clean_devices[did_clean] = info if isinstance(info, dict) else {}
    device_ids = sorted(clean_devices.keys())
    return {
        "key_id": key,
        "kind": "licence",
        "status": _record_status(rec, "licence"),
        "device_id": device_ids[0] if device_ids else "",
        "devices": clean_devices,
        "app_id": clean_app(rec.get("app_id") or DEFAULT_APP),
        "expires_at": as_int(rec.get("expiresAt"), 0),
        "updated_at": as_int(rec.get("updatedAt") or rec.get("createdAt"), 0),
        "created_at": as_int(rec.get("createdAt"), 0),
        "enabled": bool(rec.get("enabled", True)),
        "label": short(rec.get("label") or "Licence", 60),
    }


def legacy_licences():
    data = fb_get("codex/licenses", {}) or {}
    out = {}
    if isinstance(data, dict):
        for key, rec in data.items():
            if isinstance(rec, dict):
                out[str(key).strip().upper()] = rec
    return out


def legacy_login_keys():
    data = fb_get(LR_PATH, {}) or {}
    keys = data.get("keys") if isinstance(data, dict) else {}
    out = {}
    if isinstance(keys, dict):
        for key, rec in keys.items():
            if isinstance(rec, dict):
                out[str(key).strip().upper()] = rec
    return out


def unified_keys():
    """One merged read model: canonical codex/keys overlaid on legacy records."""
    out = {}
    for key, rec in legacy_licences().items():
        out[key] = canonical_from_legacy(key, rec, "licence")
    for key, rec in legacy_login_keys().items():
        if key not in out:
            out[key] = canonical_from_legacy(key, rec, "login")
    canon = fb_get(CANON_PATH, {}) or {}
    if isinstance(canon, dict):
        for key, rec in canon.items():
            key = str(key or "").strip().upper()
            if not key or not isinstance(rec, dict):
                continue
            base = out.get(key, {})
            merged = dict(base)
            merged.update({k: v for k, v in rec.items() if v is not None})
            merged["key_id"] = key
            merged.setdefault("kind", "licence")
            merged.setdefault("updated_at", 0)
            if base and as_int(base.get("updated_at"), 0) > as_int(rec.get("updated_at"), 0):
                merged["status"] = base.get("status", merged.get("status"))
                merged["device_id"] = base.get("device_id", merged.get("device_id"))
                merged["expires_at"] = base.get("expires_at", merged.get("expires_at"))
            out[key] = merged
    return out


def get_key_record(key):
    key = str(key or "").strip().upper()
    if not key:
        return None
    canon = fb_get(CANON_PATH + "/" + key, None)
    legacy = None
    kind = None
    lic = get_license(key)
    if isinstance(lic, dict):
        legacy = canonical_from_legacy(key, lic, "licence")
        kind = "licence"
    else:
        cfg = fb_get(LR_PATH, {}) or {}
        keys = cfg.get("keys") if isinstance(cfg, dict) else {}
        rec = keys.get(key) if isinstance(keys, dict) else None
        if isinstance(rec, dict):
            legacy = canonical_from_legacy(key, rec, "login")
            kind = "login"
    if isinstance(canon, dict):
        base = legacy or {}
        merged = dict(base)
        merged.update({k: v for k, v in canon.items() if v is not None})
        merged["key_id"] = key
        merged.setdefault("kind", kind or "licence")
        if legacy and as_int(legacy.get("updated_at"), 0) > as_int(canon.get("updated_at"), 0):
            merged["status"] = legacy.get("status", merged.get("status"))
            merged["device_id"] = legacy.get("device_id", merged.get("device_id"))
            merged["expires_at"] = legacy.get("expires_at", merged.get("expires_at"))
            merged.update({k: legacy.get(k) for k in ("devices", "banned", "enabled") if k in legacy})
        return merged
    return legacy


def sync_canonical(key, rec, kind):
    """Dual-write the canonical model; legacy paths remain readable for old clients."""
    try:
        canonical = canonical_from_legacy(key, rec, kind)
        fb_put(CANON_PATH + "/" + str(key).strip().upper(), canonical)
        return canonical
    except Exception:
        return None


def migration_backup():
    # Firebase keys cannot contain "/" so store path snapshots under safe names.
    return {
        "exported_at": now_ms(),
        "paths": {
            "login": fb_get(LR_PATH, {}),
            "licenses": fb_get("codex/licenses", {}),
            "keys": fb_get(CANON_PATH, {}),
        },
    }


def migrate_legacy(dry_run=True):
    """Idempotent backfill of codex/licenses + codex/login/keys -> codex/keys."""
    backup = migration_backup()
    legacy = unified_keys()
    existing = fb_get(CANON_PATH, {}) or {}
    if not isinstance(existing, dict):
        existing = {}
    plan_create, plan_update, plan_skip = [], [], []
    to_write = {}
    for key, rec in sorted(legacy.items()):
        cur = existing.get(key)
        if not isinstance(cur, dict):
            plan_create.append(key)
            to_write[key] = rec
            continue
        def _cmp_val(val):
            # Real Firebase drops empty objects, so {} and missing are equivalent.
            return None if val in ({}, None) else val
        changed = any(
            _cmp_val(cur.get(f)) != _cmp_val(rec.get(f))
            for f in ("kind", "status", "device_id", "app_id", "expires_at", "updated_at", "banned", "devices")
        )
        if changed and as_int(rec.get("updated_at"), 0) >= as_int(cur.get("updated_at"), 0):
            merged = dict(cur)
            merged.update({k: v for k, v in rec.items() if v is not None})
            plan_update.append(key)
            to_write[key] = merged
        else:
            plan_skip.append(key)
    result = {
        "dry_run": bool(dry_run),
        "backup_at": backup["exported_at"],
        "create": plan_create,
        "update": plan_update,
        "skip": plan_skip,
        "count": len(to_write),
    }
    if dry_run:
        return result
    stamp = str(now_ms())
    try:
        fb_put(MIGRATION_BACKUP_PATH + "/" + stamp, backup)
    except Exception:
        return dict(result, ok=False, error="backup_failed")
    for key, rec in to_write.items():
        fb_put(CANON_PATH + "/" + key, rec)
    fb_patch("codex/meta", {"migrationBackup": stamp, "migrationAt": now_ms()})
    log_event("migrate", count=len(to_write))
    return dict(result, ok=True, backup_id=stamp, written=len(to_write))


def rollback_migration(backup_id):
    backup = fb_get(MIGRATION_BACKUP_PATH + "/" + str(backup_id), None)
    if not isinstance(backup, dict):
        return {"ok": False, "error": "backup_not_found"}
    paths = backup.get("paths") or {}
    login = paths.get("login") if "login" in paths else paths.get("codex/login")
    licenses = paths.get("licenses") if "licenses" in paths else paths.get("codex/licenses")
    keys = paths.get("keys") if "keys" in paths else paths.get("codex/keys")
    fb_put(LR_PATH, login or {})
    fb_put("codex/licenses", licenses or {})
    fb_put(CANON_PATH, keys or {})
    log_event("rollback", backup=backup_id)
    return {"ok": True, "backup_id": backup_id}


def access_decision(key, device, app_version, app_id=DEFAULT_APP):
    """Single heartbeat decision: banned/revoked/device_mismatch > maintenance > force_update > valid."""
    key = str(key or "").strip().upper()
    device = clean_id(device)
    app_version = as_int(app_version, 0)
    config = lr_load_config(True)
    rec = get_key_record(key) if key else None
    result = {
        "ok": False,
        "state": "invalid",
        "reason": "invalid",
        "server_time": now_ms(),
        "app_version": app_version,
        "maintenance": bool(config.get("maintenance")),
        "force_update": bool(config.get("force_update")),
        "min_supported_version": as_int(config.get("min_supported_version"), 0),
        "update_url": "",
        "update_text": config.get("update_text") or "",
        "maintenance_text": config.get("maintenance_text") or "",
        "lock_text": config.get("lock_text") or "",
        "announcement": config.get("announcement") or "",
        "channel_url": config.get("channel_url") or "",
        "grace_ttl_seconds": 30 * 60,
    }
    if not rec:
        return result
    kind = rec.get("kind") or "login"
    status = rec.get("status") or _record_status(rec, kind)
    result.update({
        "key_id": key,
        "kind": kind,
        "status": status,
        "device_id": rec.get("device_id") or "",
        "expires_at": as_int(rec.get("expires_at"), 0),
    })
    # 1) hard blocks always win over maintenance/update
    if status == "banned":
        result.update(state="banned", reason="banned")
        return result
    if status in ("revoked", "disabled"):
        result.update(state="revoked", reason="revoked")
        return result
    if status == "expired":
        result.update(state="expired", reason="expired")
        return result
    bound_device = clean_id(rec.get("device_id") or "")
    if kind == "licence":
        devices = rec.get("devices") or {}
        if isinstance(devices, dict) and devices:
            if not device or device not in devices:
                result.update(state="device_mismatch", reason="device")
                return result
            if is_blocked(device):
                result.update(state="revoked", reason="revoked")
                return result
        elif device:
            # Unbound licence key binds on first use (atomic below).
            ok, _msg = bind_key(key, device)
            if not ok:
                result.update(state="device_mismatch", reason="device")
                return result
        else:
            result.update(state="device_mismatch", reason="device")
            return result
    else:
        if not device:
            result.update(state="device_mismatch", reason="device")
            return result
        if bound_device and bound_device != device:
            result.update(state="device_mismatch", reason="device")
            return result
        if not bound_device:
            outcome = lr_bind_login_device(key, device)
            if not outcome.get("ok"):
                reason = outcome.get("reason") or "device"
                state = reason if reason in ("banned", "expired") else "device_mismatch"
                result.update(state=state, reason="device" if state == "device_mismatch" else reason)
                return result
        if is_blocked(device):
            result.update(state="revoked", reason="revoked")
            return result
    # 2) maintenance
    if config.get("maintenance"):
        result.update(state="maintenance", reason="maintenance")
        return result
    # 3) force update only when flag is ON AND app version < min_supported_version.
    min_version = as_int(config.get("min_supported_version"), 0)
    update_url = str(config.get("update_url") or "").strip()
    url_ok = bool(re.match(r"^https?://\S+$", update_url, re.I))
    if config.get("force_update") and min_version > 0 and app_version < min_version and url_ok:
        result.update(state="force_update", reason="force_update", update_url=update_url)
        return result
    # 4) valid (missing update_url never blocks a valid login)
    result.update(state="valid", reason="ok", ok=True)
    return result
def new_key():
    # Unified format for both licence and Login keys: CDX-XXXX-XXXX.
    # Legacy CDX-XXXXXXXX-XXXXXXXXXXXX keys remain valid and readable.
    a = "".join(secrets.choice(KEY_ALPHABET) for _ in range(4))
    b = "".join(secrets.choice(KEY_ALPHABET) for _ in range(4))
    return "%s-%s-%s" % (KEY_PREFIX, a, b)


def key_shape_ok(key):
    return bool(re.match(r"^CDX-([A-Z0-9]{4}-[A-Z0-9]{4}|[A-Z0-9]{8}-[A-Z0-9]{12})$", str(key or "").upper()))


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


class FbConflict(Exception):
    pass


def _fb_get_with_etag(path):
    """GET + ETag for optimistic concurrency (Firebase REST if-match)."""
    url = _fb_url(path)
    req = urllib.request.Request(
        url, method="GET", headers={"X-Firebase-ETag": "true", "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            value = json.loads(raw) if raw.strip() else None
            return value, resp.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        raise FbError("HTTP %s" % exc.code)
    except Exception as exc:
        raise FbError(type(exc).__name__)


def _fb_put_if_match(path, data, etag):
    url = _fb_url(path)
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "if-match": etag}
    req = urllib.request.Request(url, data=body, method="PUT", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        if exc.code == 412:
            raise FbConflict("etag mismatch")
        raise FbError("HTTP %s" % exc.code)
    except Exception as exc:
        raise FbError(type(exc).__name__)


def fb_cas(path, transform, retries=5):
    """Atomic read-modify-write using Firebase ETag. Returns (value, ok)."""
    for _ in range(retries):
        try:
            old, etag = _fb_get_with_etag(path)
        except FbError:
            return None, False
        new = transform(old)
        if new == old:
            return new, True
        if new is None:
            try:
                fb_delete(path)
            except FbError:
                return None, False
            _FB_CACHE.clear()
            return None, True
        if etag:
            try:
                _fb_put_if_match(path, new, etag)
                _FB_CACHE.clear()
                return new, True
            except FbConflict:
                continue
            except FbError:
                return None, False
        # No ETag available: fall back to conditional test via normal request
        try:
            fb_put(path, new)
            return new, True
        except FbError:
            return None, False
    return None, False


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
        seed = {}
        if app != DEFAULT_APP:
            # Each app owns a full config snapshot (no stale default values leaking in).
            base = fb_get("codex/apps/" + DEFAULT_APP, {}) or {}
            if isinstance(base, dict):
                seed = dict(base)
        seed["name"] = name or app
        fb_put("codex/apps/" + app, seed)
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
    if not key or not did:
        return False, "Key and device required"
    outcome = {"ok": False, "msg": "Key not found", "exp": 0}

    def transform(old):
        if not isinstance(old, dict):
            outcome["msg"] = "Key not found"
            return old
        if not old.get("enabled", False):
            outcome["msg"] = "Key is disabled"
            return old
        exp = as_int(old.get("expiresAt"), 0)
        if exp and exp <= now_ms():
            outcome["msg"] = "Key expired"
            return old
        devices = dict(old.get("devices") or {})
        if did not in devices and len(devices) >= max(1, as_int(old.get("maxDevices"), 1)):
            outcome["msg"] = "Key already bound to another device"
            return old
        first = as_int((devices.get(did) or {}).get("firstSeen"), now_ms())
        devices[did] = {
            "name": short(name, 60) or "Android device",
            "firstSeen": first, "lastSeen": now_ms(),
        }
        new = dict(old)
        new["devices"] = devices
        new["updatedAt"] = now_ms()
        outcome.update(ok=True, msg="Bound", exp=exp)
        return new

    saved, ok = fb_cas("codex/licenses/" + key, transform)
    if not ok or not outcome["ok"]:
        return False, outcome["msg"]
    device_patch(did, {"status": "ACTIVE", "key": key, "expiresAt": outcome["exp"]})
    if isinstance(saved, dict):
        sync_canonical(key, saved, "licence")
    return True, "Bound"


def create_key(did=None, token="30", note="", label=""):
    exp = expiry_from_token(token)
    now = now_ms()
    rec = {
        "enabled": True,
        "createdAt": now,
        "updatedAt": now,
        "expiresAt": exp,
        "maxDevices": MAX_DEVICES_PER_KEY,
        "label": short(label or ("Device-bound" if did else "Unbound"), 60),
        "note": short(note, 120),
        "devices": {},
        "app_id": DEFAULT_APP,
    }
    if did:
        did = clean_id(did)
        rec["devices"][did] = {"name": "Android device", "firstSeen": now, "lastSeen": now}
    created = None
    for _ in range(8):
        key = new_key()
        saved, ok = fb_cas("codex/licenses/" + key, lambda old, r=rec: r if old is None else old)
        if ok and isinstance(saved, dict) and as_int(saved.get("createdAt"), 0) == now:
            created = key
            break
    if not created:
        raise RuntimeError("could not allocate a key")
    sync_canonical(created, rec, "licence")
    if did:
        device_patch(did, {"status": "ACTIVE", "key": created, "expiresAt": exp})
        fb_delete("codex/blocks/" + did)
    log_event("genkey", did=did or "", key=created)
    return created, rec


def revoke_key(key):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    rec = get_license(key)
    if not isinstance(rec, dict):
        # Login Remote keys live under codex/login/keys: revoke via CAS there too.
        outcome = {"ok": False}

        def transform_cfg(cfg):
            if not isinstance(cfg, dict):
                return cfg
            keys = dict(cfg.get("keys") or {})
            item = keys.get(key)
            if not isinstance(item, dict):
                return cfg
            item = dict(item)
            item["banned"] = True
            item["updated_at"] = now_ms()
            keys[key] = item
            new = dict(cfg)
            new["keys"] = keys
            outcome["ok"] = True
            outcome["rec"] = item
            return new

        saved_cfg, ok = fb_cas(LR_PATH, transform_cfg)
        if ok and outcome["ok"] and isinstance(saved_cfg, dict):
            sync_canonical(key, outcome["rec"], "login")
            log_event("revoke", key=key)
            return True, "Login key banned"
        return False, "Key not found"
    outcome = {"ok": False, "rec": None}

    def transform(old):
        if not isinstance(old, dict):
            return old
        new = dict(old)
        new["enabled"] = False
        new["revokedAt"] = now_ms()
        new["updatedAt"] = now_ms()
        outcome.update(ok=True, rec=new)
        return new

    saved, ok = fb_cas("codex/licenses/" + key, transform)
    if not ok or not outcome["ok"]:
        return False, "Key not found"
    if isinstance(saved, dict):
        sync_canonical(key, saved, "licence")
    for did in (saved.get("devices") or {}).keys():
        block_device(did, "key revoked")
    log_event("revoke", key=key)
    return True, "Key revoked and bound devices blocked"


def toggle_login_ban(key):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    if isinstance(get_license(key), dict):
        return revoke_key(key)
    outcome = {"ok": False, "rec": None}

    def mutate(cfg):
        if not isinstance(cfg, dict):
            return cfg
        keys = dict(cfg.get("keys") or {})
        item = keys.get(key)
        if not isinstance(item, dict):
            return cfg
        item = dict(item)
        item["banned"] = not bool(item.get("banned"))
        item["updated_at"] = now_ms()
        keys[key] = item
        cfg = dict(cfg)
        cfg["keys"] = keys
        outcome.update(ok=True, rec=item)
        return cfg

    saved, ok = fb_cas(LR_PATH, mutate)
    if not ok or not outcome["ok"]:
        return False, "Key not found"
    if outcome["rec"]:
        sync_canonical(key, outcome["rec"], "login")
    log_event("toggleban", key=key)
    return True, "Key banned" if outcome["rec"].get("banned") else "Key unbanned"


def unbind_key(key):
    key = str(key or "").strip().upper()
    if not key:
        return False, "Key required"
    rec = get_license(key)
    if not isinstance(rec, dict):
        outcome = {"ok": False, "rec": None}

        def transform_cfg(cfg):
            if not isinstance(cfg, dict):
                return cfg
            keys = dict(cfg.get("keys") or {})
            item = keys.get(key)
            if not isinstance(item, dict):
                return cfg
            item = dict(item)
            item["device"] = ""
            item["updated_at"] = now_ms()
            keys[key] = item
            new = dict(cfg)
            new["keys"] = keys
            outcome.update(ok=True, rec=item)
            return new

        saved_cfg, ok = fb_cas(LR_PATH, transform_cfg)
        if ok and outcome["ok"] and isinstance(saved_cfg, dict):
            sync_canonical(key, outcome["rec"], "login")
            log_event("unbind", key=key)
            return True, "Login key device reset"
        return False, "Key not found"
    outcome = {"ok": False, "rec": None}

    def transform(old):
        if not isinstance(old, dict):
            return old
        new = dict(old)
        new["devices"] = {}
        new["updatedAt"] = now_ms()
        outcome.update(ok=True, rec=new)
        return new

    saved, ok = fb_cas("codex/licenses/" + key, transform)
    if not ok or not outcome["ok"]:
        return False, "Key not found"
    devices = list((rec.get("devices") or {}).keys())
    if isinstance(saved, dict):
        sync_canonical(key, saved, "licence")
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
        # Login Remote key expiry support
        outcome = {"ok": False, "rec": None, "new": 0}

        def transform_cfg(cfg):
            if not isinstance(cfg, dict):
                return cfg
            keys = dict(cfg.get("keys") or {})
            item = keys.get(key)
            if not isinstance(item, dict):
                return cfg
            item = dict(item)
            old = as_int(item.get("expiry"), 0)
            if str(token or "").strip().lower() in ("0", "life", "lifetime", "forever"):
                new_exp = 0
            else:
                base = max(now_ms(), old) if old else now_ms()
                new_exp = base + valid_days(token) * 86400000
            item["expiry"] = new_exp
            item["updated_at"] = now_ms()
            keys[key] = item
            new = dict(cfg)
            new["keys"] = keys
            outcome.update(ok=True, rec=item, new=new_exp)
            return new

        saved_cfg, ok = fb_cas(LR_PATH, transform_cfg)
        if ok and outcome["ok"] and isinstance(saved_cfg, dict):
            sync_canonical(key, outcome["rec"], "login")
            log_event("extend", key=key)
            return True, "Expiry: %s" % expiry_label(outcome["new"])
        return False, "Key not found"
    outcome = {"ok": False, "rec": None, "new": 0}

    def transform(old_rec):
        if not isinstance(old_rec, dict):
            return old_rec
        old = as_int(old_rec.get("expiresAt"), 0)
        if str(token or "").strip().lower() in ("0", "life", "lifetime", "forever"):
            new_exp = 0
        else:
            base = max(now_ms(), old) if old else now_ms()
            new_exp = base + valid_days(token) * 86400000
        new_rec = dict(old_rec)
        new_rec["expiresAt"] = new_exp
        new_rec["enabled"] = True
        new_rec["revokedAt"] = None
        new_rec["updatedAt"] = now_ms()
        outcome.update(ok=True, rec=new_rec, new=new_exp)
        return new_rec

    saved, ok = fb_cas("codex/licenses/" + key, transform)
    if not ok or not outcome["ok"]:
        return False, "Key not found"
    if isinstance(saved, dict):
        sync_canonical(key, saved, "licence")
    for did in (rec.get("devices") or {}).keys():
        device_patch(did, {"expiresAt": outcome["new"], "status": "ACTIVE"})
    log_event("extend", key=key)
    return True, "Expiry: %s" % expiry_label(outcome["new"])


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
    unified = unified_keys()
    return {
        "ok": True,
        "bot": "CODEX KEY SYSTEM",
        "version": APP_VERSION,
        "firebase": fb_ok,
        "apps": len(app_ids()),
        "devices": len(devices_all()),
        "keys": len(unified),
        "licence_keys": sum(1 for k in unified.values() if k.get("kind") == "licence"),
        "login_keys": sum(1 for k in unified.values() if k.get("kind") == "login"),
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
    rec = fb_get("codex/pending/" + str(uid), {}) or {}
    if not isinstance(rec, dict):
        return {}
    if now_ms() - as_int(rec.get("at"), 0) > PENDING_TTL_MS:
        pending_clear(uid)
        return {}
    return rec


def pending_set(uid, action, step="", data=""):
    fb_put("codex/pending/" + str(uid), {
        "action": action, "step": step, "data": data,
        "at": now_ms(), "expires": now_ms() + PENDING_TTL_MS,
    })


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
    # Unified CODEX Control Panel keyboard (Login Remote + Key System, no duplicate switches)
    return lr_menu_kb(lr_load_config(False), uid)


def screen_home(uid):
    config = lr_load_config(True)
    return lr_menu_text(config, "", uid), lr_menu_kb(config, uid)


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
    "min_supported_version": 0,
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


def lr_patch_config(patch):
    """Merge a small config patch atomically; never replaces key records."""
    def transform(cfg):
        new = dict(cfg or {})
        if not isinstance(new.get("keys"), dict):
            new["keys"] = {}
        new.update(patch)
        return new
    saved, ok = fb_cas(LR_PATH, transform)
    _FB_CACHE.clear()
    return ok


def lr_public_config(config):
    pub = dict(config)
    for k in ("_awaiting", "_temp_device", "password", "auth_mode", "keys"):
        pub.pop(k, None)
    return pub


def lr_on_off(v):
    return "ON" if v else "OFF"


def lr_bind_login_device(key, device):
    """Atomic first-use binding for a Login Remote key via ETag CAS."""
    key = str(key or "").strip().upper()
    device = clean_id(device)
    outcome = {"ok": False, "reason": "invalid", "rec": None}

    def transform(cfg):
        if not isinstance(cfg, dict):
            outcome["reason"] = "invalid"
            return cfg
        keys = dict(cfg.get("keys") or {})
        rec = keys.get(key)
        if not isinstance(rec, dict):
            outcome["reason"] = "invalid"
            return cfg
        if rec.get("banned"):
            outcome["reason"] = "banned"
            return cfg
        expiry = as_int(rec.get("expiry"), 0)
        if expiry and expiry <= now_ms():
            outcome["reason"] = "expired"
            return cfg
        bound = clean_id(rec.get("device") or "")
        if bound and bound != device:
            outcome["reason"] = "device"
            return cfg
        if not bound:
            rec = dict(rec)
            rec["device"] = device
            rec["updated_at"] = now_ms()
            keys[key] = rec
            new = dict(cfg)
            new["keys"] = keys
        else:
            new = cfg
        outcome.update(ok=True, reason="ok", rec=rec)
        return new

    saved, ok = fb_cas(LR_PATH, transform)
    if not ok or not outcome["ok"]:
        return outcome
    if isinstance(outcome["rec"], dict):
        sync_canonical(key, outcome["rec"], "login")
    return outcome


def lr_verify_key(key, device):
    key = str(key or "").strip().upper()
    device = clean_id(device)
    rec = get_key_record(key)
    if not isinstance(rec, dict):
        return {"ok": False, "reason": "invalid", "status": "invalid", "server_time": now_ms()}
    kind = rec.get("kind") or "login"
    status = rec.get("status") or _record_status(rec, "login" if kind == "login" else "licence")
    expiry = as_int(rec.get("expires_at"), 0)
    base = {
        "key_id": key, "kind": kind, "status": status, "expiry": expiry,
        "server_time": now_ms(),
    }
    if status == "banned":
        return dict(base, ok=False, reason="banned")
    if status in ("revoked", "disabled"):
        return dict(base, ok=False, reason="revoked")
    if status == "expired":
        return dict(base, ok=False, reason="expired")
    if kind == "licence":
        devices = rec.get("devices") or {}
        if isinstance(devices, dict) and devices:
            if not device or device not in devices:
                return dict(base, ok=False, reason="device")
            if is_blocked(device):
                return dict(base, ok=False, reason="revoked")
        else:
            if not device:
                return dict(base, ok=False, reason="device")
            bound, msg = bind_key(key, device)
            if not bound:
                return dict(base, ok=False, reason="device", detail=msg)
        return dict(base, ok=True, reason="ok")
    bound = clean_id(rec.get("device_id") or "")
    if not device:
        return dict(base, ok=False, reason="device")
    if bound and bound != device:
        return dict(base, ok=False, reason="device")
    if not bound:
        outcome = lr_bind_login_device(key, device)
        if not outcome.get("ok"):
            return dict(base, ok=False, reason=outcome.get("reason") or "invalid")
    if is_blocked(device):
        return dict(base, ok=False, reason="revoked")
    return dict(base, ok=True, reason="ok", device_id=device)


def lr_access(key, device, app_version, app_id=DEFAULT_APP):
    """Heartbeat/access endpoint with the required status precedence."""
    decision = access_decision(key, device, app_version, app_id)
    decision["server_time"] = now_ms()
    return decision


def lr_make_key():
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part = lambda: "".join(random.choice(chars) for _ in range(4))
    return "CDX-" + part() + "-" + part()


def lr_menu_kb(config, uid=None):
    app = DEFAULT_APP
    if uid:
        try:
            app = current_app(uid)
        except Exception:
            app = DEFAULT_APP
    rows = [
        # ---- CODEX Login Remote (popup / lock / keys) ----
        [{"text": "➕ Generate Login Key", "callback_data": "genkey"},
         {"text": "🔑 Keys", "callback_data": "m:keys"}],
        [{"text": "🚫 Ban / Unban Key", "callback_data": "set:_ban"},
         {"text": "🗑 Delete Login Key", "callback_data": "set:_del"}],
        [{"text": "♻️ Reset Key Device", "callback_data": "set:_reset"},
         {"text": "📊 Show Login Config", "callback_data": "show"}],
        [{"text": "🔒 App Lock: " + lr_on_off(config.get("locked")), "callback_data": "toggle:locked"},
         {"text": "🔐 Login: " + lr_on_off(config.get("login_enabled")), "callback_data": "toggle:login_enabled"}],
        [{"text": "🛠 Maintenance: " + lr_on_off(config.get("maintenance")), "callback_data": "toggle:maintenance"},
         {"text": "🔄 Force Update: " + lr_on_off(config.get("force_update")), "callback_data": "toggle:force_update"}],
        [{"text": "🔊 Voice Welcome: " + lr_on_off(config.get("voice_enabled")), "callback_data": "toggle:voice_enabled"},
         {"text": "🔢 Latest Version: " + str(config.get("latest_version", 0)), "callback_data": "set:latest_version"}],
        [{"text": "🖼 Logo URL", "callback_data": "set:logo_url"},
         {"text": "🎬 Video URL", "callback_data": "set:video_url"}],
        [{"text": "📢 Announcement", "callback_data": "set:announcement"},
         {"text": "🔗 Channel URL", "callback_data": "set:channel_url"}],
        [{"text": "👋 Welcome Toast", "callback_data": "set:welcome_text"},
         {"text": "🎙 Voice Message", "callback_data": "set:voice_text"}],
        [{"text": "✏️ Lock Text", "callback_data": "set:lock_text"},
         {"text": "✏️ Maintenance Text", "callback_data": "set:maintenance_text"}],
        [{"text": "✏️ Update Text", "callback_data": "set:update_text"},
         {"text": "🔗 Update URL", "callback_data": "set:update_url"}],
        # ---- CODEX Key System (apps / devices / licence keys) ----
        [{"text": "🎛 App Control · " + app, "callback_data": "m:app"},
         {"text": "📱 Devices", "callback_data": "m:dev"}],
        [{"text": "🔑 Keys", "callback_data": "m:keys"},
         {"text": "📊 Stats", "callback_data": "m:stats"}],
        [{"text": "🧩 Apps", "callback_data": "m:apps"},
         {"text": "⚙️ Key System Settings", "callback_data": "m:set"}],
        [{"text": "❓ Help", "callback_data": "m:help"},
         {"text": "🔄 Refresh", "callback_data": "m:home"}],
    ]
    if config.get("channel_url"):
        rows.append([
            {"text": "📢 CODEX Channel", "url": config.get("channel_url")},
            {"text": "👤 Owner", "url": LR_OWNER_URL},
        ])
    else:
        rows.append([{"text": "👤 Owner", "url": LR_OWNER_URL}])
    return rows


def lr_menu_text(config, note="", uid=None):
    app_line = ""
    if uid:
        try:
            app_line = "🧩 Key System App: <b>%s</b>\n" % esc(current_app(uid))
        except Exception:
            app_line = ""
    text = ((note + "\n\n") if note else "") + (
        "🤖 <b>CODEX CONTROL PANEL</b>\n"
        "<i>Login Remote + Key System · unified v8</i>\n\n"
        "🔑 Online Key System: <b>ACTIVE</b> (no offline password)\n"
        "🔑 Login Keys: %d | 🔐 Login: %s | 🔒 App Lock: %s\n"
        "🛠 Maintenance: %s | 🔄 Force Update: %s (v%s)\n"
        "%s"
        "👤 Owner: <a href=\"%s\">@Code_x_120</a>"
        % (
            len(config.get("keys") or {}),
            lr_on_off(config.get("login_enabled")),
            lr_on_off(config.get("locked")),
            lr_on_off(config.get("maintenance")),
            lr_on_off(config.get("force_update")),
            config.get("latest_version", 0),
            app_line,
            LR_OWNER_URL,
        )
    )
    return text


def lr_send_menu(chat_id, config, note="", uid=None):
    owner = str(uid) if uid is not None else str(chat_id)
    return send(chat_id, lr_menu_text(config, note, owner), lr_menu_kb(config, owner))


def lr_is_callback(data):
    return data in ("genkey", "listkeys", "show") or data.startswith("set:") or data.startswith("toggle:")


def lr_handle_callback(uid, chat_id, mid, data, show):
    config = lr_load_config(True)
    if data == "genkey":
        ask(uid, "lr:_genkey", LR_PROMPTS["_genkey"])
        return
    if data == "listkeys":
        show(*screen_keys(uid))
        return
    if data == "show":
        show(
            "📊 <b>Current Config</b>\n<pre>"
            + esc(json.dumps(lr_public_config(config), indent=2, ensure_ascii=False))
            + "</pre>",
            lr_menu_kb(config, uid),
        )
        return
    if data.startswith("set:"):
        field = data[4:]
        if field in LR_PROMPTS:
            ask(uid, "lr:" + field, LR_PROMPTS[field])
        return
    if data.startswith("toggle:"):
        key = data[7:]
        if key not in LR_DEFAULTS or key == "keys":
            return
        new_value = not bool(config.get(key))
        lr_patch_config({key: new_value})
        config = lr_load_config(True)
        show(
            lr_menu_text(config, "✅ %s is now %s." % (key, lr_on_off(config.get(key))), uid),
            lr_menu_kb(config, uid),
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
        created = {"key": "", "rec": None}
        now = now_ms()

        def add_key(cfg):
            cfg = dict(cfg or {})
            keys = dict(cfg.get("keys") or {})
            key = lr_make_key()
            while key in keys:
                key = lr_make_key()
            rec = {
                "expiry": now + days * 86400000,
                "device": clean_id(data).upper(),
                "banned": False,
                "created": now,
                "updated_at": now,
            }
            keys[key] = rec
            cfg["keys"] = keys
            created.update(key=key, rec=rec)
            return cfg

        saved_cfg, ok = fb_cas(LR_PATH, add_key)
        if not ok or not created["key"]:
            lr_send_menu(uid, config, "❌ Could not create key. Please retry.")
            return
        sync_canonical(created["key"], created["rec"], "login")
        config = lr_load_config(True)
        lr_send_menu(
            uid,
            config,
            "✅ Key created for Device ID <code>%s</code> (%d days):\n<code>%s</code>\n"
            "This key works ONLY on that device. Fake keys never work." % (esc(data), days, esc(created["key"])),
        )
        return

    if action in ("_ban", "_del", "_reset"):
        key = text.strip().upper()
        outcome = {"found": False, "rec": None, "deleted": False}

        def mutate(cfg):
            cfg = dict(cfg or {})
            keys = dict(cfg.get("keys") or {})
            if key not in keys:
                return cfg
            rec = keys[key]
            if not isinstance(rec, dict):
                rec = {}
            rec = dict(rec)
            if action == "_ban":
                rec["banned"] = not bool(rec.get("banned"))
            elif action == "_del":
                del keys[key]
                outcome.update(found=True, deleted=True)
                cfg["keys"] = keys
                return cfg
            elif action == "_reset":
                rec["device"] = ""
            rec["updated_at"] = now_ms()
            keys[key] = rec
            cfg["keys"] = keys
            outcome.update(found=True, rec=rec)
            return cfg

        saved_cfg, ok = fb_cas(LR_PATH, mutate)
        if not ok or not outcome["found"]:
            lr_send_menu(uid, config, "❌ Key not found: <code>%s</code>" % esc(key))
            return
        if outcome["deleted"]:
            try:
                fb_delete(CANON_PATH + "/" + key)
            except Exception:
                pass
        elif isinstance(outcome["rec"], dict):
            sync_canonical(key, outcome["rec"], "login")
        config = lr_load_config(True)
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
        config["min_supported_version"] = v
    elif action == "announcement" and text.strip().lower() == "off":
        config["announcement"] = ""
    elif action in LR_DEFAULTS and action != "keys":
        config[action] = text.strip()
    else:
        lr_send_menu(uid, config, "❌ Unknown setting.")
        return

    # Patch only the changed field via CAS so concurrent key binding cannot be lost.
    patch = {}
    if action == "latest_version":
        patch["latest_version"] = config.get("latest_version", 0)
        patch["min_supported_version"] = config.get("min_supported_version", 0)
    elif action == "announcement" and text.strip().lower() == "off":
        patch["announcement"] = ""
    elif action in LR_DEFAULTS and action != "keys":
        patch[action] = config.get(action)
    ok = lr_patch_config(patch)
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
    rows.append([("📦 Default Apps", "m:default"), ("➕ Add app", "a:addapp")])
    rows.append([("⬅️ Back", "m:home")])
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


KEY_FILTERS = ("all", "licence", "login", "bound")


def screen_keys(uid, flt=None):
    fb_prefetch(["codex/licenses", "codex/login", "codex/keys", "codex/devices"])
    if flt in KEY_FILTERS:
        ui_patch(uid, {"keyfilter": flt})
    else:
        flt = str(ui_get(uid).get("keyfilter") or "all")
        if flt not in KEY_FILTERS:
            flt = "all"
    all_keys = unified_keys()
    licence_n = sum(1 for k in all_keys.values() if k.get("kind") == "licence")
    login_n = sum(1 for k in all_keys.values() if k.get("kind") == "login")
    active_n = sum(1 for k in all_keys.values() if k.get("status") == "active")
    bound_n = sum(
        1 for k in all_keys.values()
        if clean_id(k.get("device_id") or "") or (isinstance(k.get("devices"), dict) and k.get("devices"))
    )
    items = sorted(
        all_keys.items(),
        key=lambda kv: as_int(kv[1].get("updated_at") or kv[1].get("created_at"), 0),
        reverse=True,
    )
    if flt == "licence":
        items = [(k, v) for k, v in items if v.get("kind") == "licence"]
    elif flt == "login":
        items = [(k, v) for k, v in items if v.get("kind") == "login"]
    elif flt == "bound":
        items = [
            (k, v) for k, v in items
            if clean_id(v.get("device_id") or "") or (isinstance(v.get("devices"), dict) and v.get("devices"))
        ]
    label = {"all": "All", "licence": "Licence", "login": "Login", "bound": "Device-Bound"}[flt]
    lines = [
        "<b>🔑 Keys</b>\n",
        "Total: <b>%d</b>  ·  Active: <b>%d</b>  ·  Bound: <b>%d</b>\n" % (len(all_keys), active_n, bound_n),
        "Licence: <b>%d</b>  ·  Login: <b>%d</b>\n" % (licence_n, login_n),
        "<i>Filter: %s · one key = one device; unbound keys bind on first use.</i>\n" % esc(label),
    ]
    rows = []
    shown = items[:10]
    for key, rec in shown:
        kind = rec.get("kind") or "licence"
        status = str(rec.get("status") or "").lower()
        icon = "✅" if status == "active" else ("⌛" if status == "expired" else "🚫")
        dev = clean_id(rec.get("device_id") or "")
        devs = rec.get("devices") if isinstance(rec.get("devices"), dict) else {}
        if not dev and devs:
            dev = sorted(devs.keys())[0]
        tag = "LOGIN" if kind == "login" else "LICENCE"
        device_txt = ("📱 <code>%s</code>" % esc(short(dev, 24))) if dev else "unbound"
        lines.append("%s <code>%s</code>\n   %s · %s · %s · %s" % (
            icon, esc(key), tag, esc(status.upper() or "UNKNOWN"),
            device_txt, esc(expiry_label(as_int(rec.get("expires_at"), 0))),
        ))
        if kind == "login":
            rows.append([
                ("ℹ️ " + key[-6:], "k:i:" + key),
                ("➕30d", "k:e:%s:30" % key),
                ("Ban/Unban", "k:b:" + key),
                ("♻️", "k:u:" + key),
            ])
        else:
            rows.append([
                ("ℹ️ " + key[-6:], "k:i:" + key),
                ("➕30d", "k:e:%s:30" % key),
                ("🚫 Revoke", "k:r:" + key),
                ("♻️", "k:u:" + key),
            ])
    if not shown:
        lines.append("No keys in this filter.")
    elif len(items) > len(shown):
        lines.append("\n… +%d more key(s). Use 🔎 Key info or narrow filter." % (len(items) - len(shown)))
    def mark(name, value):
        return ("• " if flt == value else "") + name
    rows.append([
        (mark("All", "all"), "k:f:all"),
        (mark("Licence", "licence"), "k:f:licence"),
        (mark("Login", "login"), "k:f:login"),
        (mark("Device-Bound", "bound"), "k:f:bound"),
    ])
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
        "/logs · /broadcast TEXT · /migrate [apply] · /rollback [ID] · /menu"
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
    key = str(key or "").strip().upper()
    rec = get_key_record(key)
    if not isinstance(rec, dict):
        return "<b>Key not found.</b>"
    kind = rec.get("kind") or "licence"
    status = rec.get("status") or ""
    device = clean_id(rec.get("device_id") or "")
    devs = rec.get("devices") if isinstance(rec.get("devices"), dict) else {}
    if not device and devs:
        device = sorted(devs.keys())[0]
    exp = as_int(rec.get("expires_at"), 0)
    created = as_int(rec.get("created_at"), 0)
    updated = as_int(rec.get("updated_at"), 0)
    lines = [
        "<b>🔑 Key</b> <code>%s</code>\n" % esc(key),
        "Type: <b>%s</b>\n" % ("LOGIN" if kind == "login" else "LICENCE"),
        "Status: <b>%s</b>\n" % esc(status.upper() or "UNKNOWN"),
        "Device: %s\n" % (("<code>%s</code>" % esc(device)) if device else "unbound"),
        "Expiry: %s\n" % esc(expiry_label(exp)),
        "Created: %s\n" % esc(expiry_label(created)),
        "Updated: %s\n" % esc(expiry_label(updated)),
        "Label: %s\n" % esc(rec.get("label") or "—"),
    ]
    if devs:
        lines.append("\nDevices:\n")
        for did, info in list(devs.items())[:5]:
            lines.append("• <code>%s</code> — %s\n" % (esc(short(did, 24)), esc((info or {}).get("name", "device"))))
    elif not device:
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
        show(*screen_home(uid))
        return
    if lr_is_callback(data):
        lr_handle_callback(uid, chat_id, mid, data, show)
        return

    if data in ("m:home", "m:menu", "default_apps", "defaultapps", "apps", "m:apps:default"):
        if data in ("default_apps", "defaultapps", "apps", "m:apps:default"):
            set_current_app(uid, DEFAULT_APP)
        show(*screen_home(uid))
    elif data == "m:default":
        # Legacy "Default Apps" entry now lands in the unified Control Panel.
        set_current_app(uid, DEFAULT_APP)
        show(*screen_home(uid))
    elif data == "m:apps":
        show(*screen_apps(uid))
    elif data == "m:app":
        # App Control button is dynamic: always open the currently selected app.
        show(*screen_app(uid))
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
    if action == "f":
        show(*screen_keys(uid, parts[2].lower()))
    elif action == "i":
        show(key_info_text(key), kb([[("⬅️ Back", "m:keys")]]))
    elif action == "b":
        toggle_login_ban(key)
        show(*screen_keys(uid))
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
    fb_prefetch(["codex/apps", "codex/devices", "codex/licenses", "codex/blocks",
                 "codex/meta", "codex/keys", LR_PATH])
    devs = devices_all()
    keys = unified_keys()
    blocks = fb_get("codex/blocks", {}) or {}
    pending = sum(1 for d in devs if str(d.get("status", "")).upper() == "PENDING")
    active_dev = sum(1 for d in devs if str(d.get("status", "")).upper() == "ACTIVE")
    licence = [k for k in keys.values() if k.get("kind") == "licence"]
    login = [k for k in keys.values() if k.get("kind") == "login"]
    bound = [k for k in keys.values() if clean_id(k.get("device_id") or "")]
    active_keys = [k for k in keys.values() if k.get("status") == "active"]
    meta = fb_get("codex/meta", {}) or {}
    text = (
        "<b>📊 Statistics (live)</b>\n\n"
        "Apps: <b>%d</b>\nDevices: <b>%d</b>  ·  Active: <b>%d</b>  ·  Pending: <b>%d</b>\n"
        "Blocked: <b>%d</b>\n"
        "Unified keys: <b>%d</b>  ·  Active: <b>%d</b>  ·  Device-bound: <b>%d</b>\n"
        "· Licence: <b>%d</b>  ·  Login: <b>%d</b>\n"
        "Migration backup: %s\n\n"
        "<i>Firebase: %s</i>"
    ) % (
        len(app_ids()), len(devs), active_dev, pending, len(blocks),
        len(keys), len(active_keys), len(bound), len(licence), len(login),
        esc(str(meta.get("migrationBackup") or "none")),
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
        lr_send_menu(chat_id, lr_load_config(True), uid=uid)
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
    elif cmd == "migrate":
        mode = arg.strip().lower()
        if mode == "apply":
            res = migrate_legacy(dry_run=False)
            if res.get("ok"):
                msg = ("✅ <b>Migration applied</b>\nWritten: %d\nCreated: %d · Updated: %d · Skipped: %d\nBackup: <code>%s</code>\nRollback: <code>/rollback %s</code>") % (
                    res.get("written", 0), len(res.get("create", [])), len(res.get("update", [])),
                    len(res.get("skip", [])), esc(res.get("backup_id", "")), esc(res.get("backup_id", "")))
            else:
                msg = "❌ Migration failed: %s" % esc(res.get("error", "unknown"))
            send(chat_id, msg, main_kb(uid))
        else:
            res = migrate_legacy(dry_run=True)
            send(chat_id, (
                "🧪 <b>Migration dry-run</b>\n"
                "Create: %d · Update: %d · Skip: %d\n"
                "Nothing written. Run <code>/migrate apply</code> to back up and write."
            ) % (len(res.get("create", [])), len(res.get("update", [])), len(res.get("skip", []))), main_kb(uid))
    elif cmd == "rollback":
        bid = arg.strip()
        if not bid:
            meta = fb_get("codex/meta", {}) or {}
            bid = str(meta.get("migrationBackup") or "")
        if not bid:
            send(chat_id, "❌ No migration backup found. Usage: /rollback BACKUP_ID", main_kb(uid))
        else:
            res = rollback_migration(bid)
            send(chat_id, ("✅ Rolled back to backup <code>%s</code>." % esc(bid)) if res.get("ok") else ("❌ Rollback failed: %s" % esc(res.get("error", ""))), main_kb(uid))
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

def _webhook_authorized(got):
    """Telegram webhook updates are accepted only with a configured, matching secret."""
    if not WEBHOOK_SECRET:
        return False
    return secrets.compare_digest(str(got or ""), WEBHOOK_SECRET)


def _admin_secret_ok(query):
    got = str((query.get("secret") or [""])[0] or "").strip()
    if not got:
        return False
    expected = [x for x in (WEBHOOK_SECRET, KEY_SECRET) if x]
    if not expected:
        return False
    return any(secrets.compare_digest(got, item) for item in expected)


def env_diag():
    """Report only whether required env vars exist; never return their values."""
    raw_hook = env("WEBHOOK_SECRET")
    return {
        "ok": True,
        "env": {
            "BOT_TOKEN": bool(BOT_TOKEN),
            "ADMIN_IDS": len(ADMIN_IDS),
            "FIREBASE_URL": bool(FIREBASE_URL),
            "FIREBASE_SECRET": bool(FIREBASE_SECRET),
            "KEY_SECRET": bool(KEY_SECRET),
            "WEBHOOK_SECRET_env": bool(raw_hook),
            "WEBHOOK_SECRET_effective": bool(WEBHOOK_SECRET),
        },
    }


def _rules_file_text():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "..", "firebase.rules.json"),
        os.path.join(here, "firebase.rules.json"),
        os.path.join(os.getcwd(), "firebase.rules.json"),
    ]
    for path in candidates:
        try:
            with open(os.path.normpath(path), "r", encoding="utf-8") as fh:
                text = fh.read().strip()
                if text:
                    return json.loads(text)
        except Exception:
            continue
    return None


def _rules_url():
    if not FIREBASE_SECRET:
        raise FbError("FIREBASE_SECRET missing")
    return FIREBASE_URL + "/.settings/rules.json?auth=" + urllib.parse.quote(FIREBASE_SECRET, safe="")


def _rules_request(method, data=None):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    req = urllib.request.Request(_rules_url(), data=body, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        raise FbError("HTTP %s" % exc.code)
    except Exception as exc:
        raise FbError(type(exc).__name__)


def firebase_rules_sync(mode="dryrun"):
    """Show, dry-run or apply the repository firebase.rules.json via DB secret."""
    if not FIREBASE_SECRET:
        return {"ok": False, "error": "FIREBASE_SECRET_missing", "hint": "Set FIREBASE_SECRET in Vercel env and redeploy first."}
    if mode == "show":
        return {"ok": True, "has_secret": True, "rules": _rules_request("GET")}
    rules = _rules_file_text()
    if rules is None:
        return {"ok": False, "error": "rules_file_missing"}
    import hashlib
    digest = hashlib.sha256(json.dumps(rules, sort_keys=True).encode("utf-8")).hexdigest()
    if mode != "apply":
        return {"ok": True, "dry_run": True, "has_secret": True, "sha256": digest, "root": rules.get("rules", {})}
    _rules_request("PUT", rules)
    live = _rules_request("GET")
    return {"ok": True, "applied": True, "sha256": digest, "live_root": (live or {}).get("rules", live)}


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
            if (q.get("access") or [""])[0] == "1":
                key = (q.get("key") or q.get("verify") or [""])[0].strip().upper()
                device = (q.get("device") or [""])[0].strip()
                version = as_int((q.get("version") or q.get("v") or ["0"])[0], 0)
                app = clean_app((q.get("app") or [DEFAULT_APP])[0])
                self._send(200, json.dumps(lr_access(key, device, version, app), ensure_ascii=False))
                return
            if (q.get("config") or [""])[0] == "1":
                cfg = lr_public_config(lr_load_config(True))
                cfg["server_time"] = now_ms()
                self._send(200, json.dumps(cfg, ensure_ascii=False))
                return
            if (q.get("setup") or [""])[0] == "1":
                if not _admin_secret_ok(q):
                    self._send(403, json.dumps({"ok": False, "error": "forbidden", "hint": "secret required"}, ensure_ascii=False))
                    return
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
            if (q.get("migrate") or [""])[0] in ("dryrun", "apply"):
                if not _admin_secret_ok(q):
                    self._send(403, json.dumps({"ok": False, "error": "forbidden"}, ensure_ascii=False))
                    return
                mode = (q.get("migrate") or [""])[0]
                res = migrate_legacy(dry_run=(mode != "apply"))
                self._send(200, json.dumps(res, ensure_ascii=False))
                return
            if (q.get("rollback") or [""])[0]:
                if not _admin_secret_ok(q):
                    self._send(403, json.dumps({"ok": False, "error": "forbidden"}, ensure_ascii=False))
                    return
                res = rollback_migration((q.get("rollback") or [""])[0])
                self._send(200, json.dumps(res, ensure_ascii=False))
                return
            if (q.get("envcheck") or [""])[0] == "1":
                if not _admin_secret_ok(q):
                    self._send(403, json.dumps({"ok": False, "error": "forbidden"}, ensure_ascii=False))
                    return
                self._send(200, json.dumps(env_diag(), ensure_ascii=False))
                return
            if (q.get("rules") or [""])[0] in ("show", "dryrun", "apply"):
                if not _admin_secret_ok(q):
                    self._send(403, json.dumps({"ok": False, "error": "forbidden"}, ensure_ascii=False))
                    return
                mode = (q.get("rules") or [""])[0]
                try:
                    res = firebase_rules_sync(mode)
                except FbError as exc:
                    res = {"ok": False, "error": str(exc)}
                self._send(200 if res.get("ok") else 400, json.dumps(res, ensure_ascii=False))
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
                    existing = device_get(did)
                    patch = {
                        "model": short(upd.get("model"), 60),
                        "battery": max(-1, min(100, as_int(upd.get("battery"), -1))),
                        "last": now_ms(),
                        "app": clean_app(upd.get("app") or DEFAULT_APP),
                    }
                    if not existing:
                        patch.update(status="PENDING", first=now_ms())
                    elif str(existing.get("status", "")).upper() not in ("ACTIVE", "REVOKED"):
                        patch["status"] = "PENDING"
                    device_patch(did, patch)
            else:
                got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if not _webhook_authorized(got):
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
