import copy
import importlib.util
import os
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("codex_api", os.path.join(ROOT, "api", "index.py"))
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class FakeFirebase:
    def __init__(self):
        self.store = {}
        self.version = 0
        self.versions = {}
        self._install()

    def _get(self, path):
        cur = self.store
        for part in str(path).strip("/").split("/"):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return copy.deepcopy(cur)

    def _set(self, path, value):
        parts = [p for p in str(path).strip("/").split("/") if p]
        if not parts:
            self.store = value
            return
        cur = self.store
        for p in parts[:-1]:
            if p not in cur or not isinstance(cur[p], dict):
                cur[p] = {}
            cur = cur[p]
        if value is None:
            cur.pop(parts[-1], None)
        else:
            cur[parts[-1]] = copy.deepcopy(value)
        self.version += 1
        self.versions[str(path)] = self.version

    def _tag(self, path):
        return "etag-%s" % self.versions.get(str(path), 0)

    def _install(self):
        fb = self

        def fb_get(path, default=None):
            val = fb._get(path)
            return default if val is None else val

        def fb_put(path, value):
            fb._set(path, value)
            return value

        def fb_patch(path, value):
            cur = fb._get(path)
            if not isinstance(cur, dict):
                cur = {}
            cur.update(copy.deepcopy(value))
            fb._set(path, cur)
            return cur

        def fb_delete(path):
            fb._set(path, None)
            return None

        def fb_post(path, value):
            key = "-N%d" % (time.time_ns())
            fb._set(str(path).strip("/") + "/" + key, value)
            return key

        def get_etag(path):
            return fb._get(path), fb._tag(path)

        def put_if_match(path, data, etag):
            if etag != fb._tag(path):
                raise api.FbConflict("etag mismatch")
            fb._set(path, data)
            return data

        api.fb_get = fb_get
        api.fb_put = fb_put
        api.fb_patch = fb_patch
        api.fb_delete = fb_delete
        api.fb_post = fb_post
        api._fb_get_with_etag = get_etag
        api._fb_put_if_match = put_if_match
        api._FB_CACHE.clear()


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.fb = FakeFirebase()
        api.ADMIN_IDS = {"1"}

    def seed_login(self, **overrides):
        cfg = dict(api.LR_DEFAULTS)
        cfg.update(overrides)
        self.fb._set("codex/login", cfg)
        return cfg


class UnifiedLookupTest(BaseCase):
    def test_unified_lookup_merges_licence_and_login_keys(self):
        now = api.now_ms()
        self.fb._set("codex/licenses/CDX-AAAA-BBBB", {
            "enabled": True, "createdAt": now, "expiresAt": now + 100000,
            "maxDevices": 1, "devices": {"CDX-1111-2222": {"name": "phone"}},
        })
        self.seed_login(keys={"CDX-CCCC-DDDD": {
            "expiry": now + 100000, "device": "CDX-3333-4444", "banned": False, "created": now
        }})
        unified = api.unified_keys()
        self.assertEqual(2, len(unified))
        self.assertEqual("licence", unified["CDX-AAAA-BBBB"]["kind"])
        self.assertEqual("CDX-1111-2222", unified["CDX-AAAA-BBBB"]["device_id"])
        self.assertEqual("login", unified["CDX-CCCC-DDDD"]["kind"])
        self.assertEqual("CDX-3333-4444", unified["CDX-CCCC-DDDD"]["device_id"])
        for rec in unified.values():
            for field in ("key_id", "kind", "status", "device_id", "app_id", "expires_at", "updated_at"):
                self.assertIn(field, rec)

    def test_licence_binding_is_atomic_and_single_device(self):
        key, rec = api.create_key(None, "30")
        ok, _ = api.bind_key(key, "CDX-1111-2222")
        self.assertTrue(ok)
        ok2, msg2 = api.bind_key(key, "CDX-9999-8888")
        self.assertFalse(ok2)
        self.assertIn("another device", msg2)
        stored = api.fb_get("codex/licenses/" + key)
        self.assertEqual(["CDX-1111-2222"], list(stored["devices"].keys()))
        canonical = api.fb_get("codex/keys/" + key)
        self.assertEqual("CDX-1111-2222", canonical["device_id"])
        self.assertEqual("active", canonical["status"])

    def test_login_first_bind_is_atomic_and_blocks_second_device(self):
        now = api.now_ms()
        key = "CDX-TEST-BIND"
        self.seed_login(keys={key: {
            "expiry": now + 100000, "device": "", "banned": False, "created": now
        }})
        first = api.lr_verify_key(key, "CDX-1111-2222")
        self.assertTrue(first["ok"])
        self.assertEqual("CDX-1111-2222", api.fb_get("codex/login")["keys"][key]["device"])
        second = api.lr_verify_key(key, "CDX-3333-4444")
        self.assertFalse(second["ok"])
        self.assertEqual("device", second["reason"])
        canonical = api.fb_get("codex/keys/" + key)
        self.assertEqual("login", canonical["kind"])
        self.assertEqual("CDX-1111-2222", canonical["device_id"])


class MigrationTest(BaseCase):
    def _seed_seven(self):
        now = api.now_ms()
        licences = {}
        for i in range(7):
            key = "CDX-AAAA-000%d" % i
            licences[key] = {
                "enabled": True, "createdAt": now + i, "expiresAt": now + 999999,
                "maxDevices": 1, "devices": {"CDX-1111-000%d" % i: {"name": "d%d" % i}},
            }
        self.fb._set("codex/licenses", licences)
        self.seed_login(keys={
            "CDX-LOGN-0001": {"expiry": now + 999999, "device": "CDX-2222-0001", "banned": False, "created": now},
            "CDX-LOGN-0002": {"expiry": now + 999999, "device": "", "banned": True, "created": now},
        })
        return licences

    def test_dry_run_writes_nothing(self):
        self._seed_seven()
        before = copy.deepcopy(self.fb.store)
        res = api.migrate_legacy(dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(9, len(res["create"]) + len(res["update"]))
        self.assertEqual(before, self.fb.store)
        self.assertIsNone(api.fb_get("codex/keys"))

    def test_apply_is_idempotent_and_preserves_bindings(self):
        legacy_before = copy.deepcopy(self._seed_seven())
        res = api.migrate_legacy(dry_run=False)
        self.assertTrue(res["ok"])
        canon = api.fb_get("codex/keys")
        self.assertEqual(9, len(canon))
        self.assertEqual("CDX-1111-0000", canon["CDX-AAAA-0000"]["device_id"])
        self.assertEqual("banned", canon["CDX-LOGN-0002"]["status"])
        self.assertEqual(legacy_before, api.fb_get("codex/licenses"))
        second = api.migrate_legacy(dry_run=False)
        self.assertEqual(0, len(second["create"]) + len(second["update"]))
        self.assertEqual(9, len(second["skip"]))

    def test_unbound_key_migration_stays_idempotent_when_empty_devices_dropped(self):
        now = api.now_ms()
        self.fb._set("codex/licenses", {
            "CDX-AAAA-0001": {"enabled": True, "createdAt": now, "expiresAt": now + 999999, "maxDevices": 1, "devices": {}},
        })
        first = api.migrate_legacy(dry_run=False)
        self.assertTrue(first["ok"])
        canon = api.fb_get("codex/keys")
        # Real RTDB omits empty objects like devices:{}.
        canon["CDX-AAAA-0001"].pop("devices", None)
        self.fb._set("codex/keys", canon)
        second = api.migrate_legacy(dry_run=True)
        self.assertEqual(0, len(second["create"]) + len(second["update"]))
        self.assertEqual(1, len(second["skip"]))

    def test_rollback_restores_backup(self):
        legacy_before = copy.deepcopy(self._seed_seven())
        res = api.migrate_legacy(dry_run=False)
        rolled = api.rollback_migration(res["backup_id"])
        self.assertTrue(rolled["ok"])
        self.assertEqual(legacy_before, api.fb_get("codex/licenses"))
        self.assertEqual({}, api.fb_get("codex/keys") or {})


class AccessPrecedenceTest(BaseCase):
    KEY = "CDX-PREC-0001"
    DEV = "CDX-1111-2222"

    def _seed_key(self, banned=False, enabled=True, expired=False, bound="CDX-1111-2222"):
        now = api.now_ms()
        self.seed_login(
            maintenance=True,
            force_update=True,
            min_supported_version=50,
            update_url="https://example.com/app.apk",
            keys={self.KEY: {
                "expiry": now - 1000 if expired else now + 999999,
                "device": bound, "banned": banned, "created": now,
            }},
        )

    def test_banned_beats_maintenance_and_force_update(self):
        self._seed_key(banned=True)
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("banned", d["state"])
        self.assertFalse(d["ok"])

    def test_revoked_beats_maintenance(self):
        self._seed_key()
        cfg = api.fb_get("codex/login")
        cfg["keys"][self.KEY]["banned"] = False
        cfg["keys"][self.KEY]["expiry"] = 0
        api.fb_put("codex/login", cfg)
        api.fb_put("codex/keys/" + self.KEY, {
            **api.canonical_from_legacy(self.KEY, cfg["keys"][self.KEY], "login"),
            "status": "revoked", "updated_at": api.now_ms() + 10,
        })
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("revoked", d["state"])

    def test_device_mismatch_beats_maintenance(self):
        self._seed_key()
        # remove banned key helper: seed again clean
        self._seed_key(banned=False)
        d = api.lr_access(self.KEY, "CDX-9999-8888", 48)
        self.assertEqual("device_mismatch", d["state"])

    def test_maintenance_beats_force_update(self):
        self._seed_key(banned=False)
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("maintenance", d["state"])

    def test_force_update_when_maintenance_off_and_version_below_min(self):
        self._seed_key(banned=False)
        api.lr_patch_config({"maintenance": False})
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("force_update", d["state"])
        self.assertEqual("https://example.com/app.apk", d["update_url"])

    def test_force_update_false_never_blocks_old_version(self):
        self._seed_key(banned=False)
        api.lr_patch_config({"maintenance": False, "force_update": False, "latest_version": 99, "min_supported_version": 99})
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("valid", d["state"])
        self.assertTrue(d["ok"])

    def test_missing_update_url_does_not_block_valid_login(self):
        self._seed_key(banned=False)
        api.lr_patch_config({"maintenance": False, "update_url": ""})
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("valid", d["state"])
        self.assertTrue(d["ok"])

    def test_version_at_or_above_min_is_valid(self):
        self._seed_key(banned=False)
        api.lr_patch_config({"maintenance": False})
        d = api.lr_access(self.KEY, self.DEV, 50)
        self.assertEqual("valid", d["state"])

    def test_unbound_login_key_binds_atomically_on_access_and_rejects_second_device(self):
        now = api.now_ms()
        key = "CDX-ACCS-BIND"
        self.seed_login(keys={key: {"expiry": now + 999999, "device": "", "banned": False, "created": now}})
        d1 = api.lr_access(key, "CDX-1111-2222", 48)
        self.assertEqual("valid", d1["state"])
        stored = api.fb_get("codex/login")["keys"][key]
        self.assertEqual("CDX-1111-2222", stored["device"])
        canonical = api.fb_get("codex/keys/" + key)
        self.assertEqual("CDX-1111-2222", canonical["device_id"])
        d2 = api.lr_access(key, "CDX-9999-8888", 48)
        self.assertEqual("device_mismatch", d2["state"])

    def test_access_without_device_is_rejected(self):
        self._seed_key(banned=False)
        d = api.lr_access(self.KEY, "", 48)
        self.assertEqual("device_mismatch", d["state"])

    def test_expired_key_is_rejected(self):
        self._seed_key(banned=False, expired=True)
        d = api.lr_access(self.KEY, self.DEV, 48)
        self.assertEqual("expired", d["state"])


class AppMenuTest(BaseCase):
    def test_menu_button_is_dynamic_and_follows_current_app(self):
        api.set_current_app("1", "default")
        rows = api.lr_menu_kb(api.lr_load_config(True), "1")
        flat = [b for row in rows for b in row]
        app_btn = [b for b in flat if "App Control" in b["text"]][0]
        self.assertEqual("m:app", app_btn["callback_data"])
        self.assertIn("default", app_btn["text"])
        api.set_current_app("1", "whatsapp")
        rows = api.lr_menu_kb(api.lr_load_config(True), "1")
        app_btn = [b for row in rows for b in row if "App Control" in b["text"]][0]
        self.assertEqual("m:app", app_btn["callback_data"])
        self.assertIn("whatsapp", app_btn["text"])
        self.assertEqual("whatsapp", api.current_app("1"))

    def test_old_app_control_callback_does_not_switch_back(self):
        api.set_current_app("1", "app2")
        captured = {}

        def fake_send(chat, text, kb=None):
            captured["text"] = text
            captured["kb"] = kb
            return {"ok": True}

        def fake_edit(chat, mid, text, kb=None):
            captured["text"] = text
            captured["kb"] = kb
            return {"ok": True}

        old_answer, old_edit, old_send = api.answer_cb, api.edit, api.send
        try:
            api.answer_cb = lambda *a, **k: {"ok": True}
            api.edit = fake_edit
            api.send = fake_send
            api.handle_callback({
                "id": "cb1",
                "from": {"id": 1},
                "data": "m:app",
                "message": {"chat": {"id": 1}, "message_id": 10},
            })
        finally:
            api.answer_cb, api.edit, api.send = old_answer, old_edit, old_send
        self.assertEqual("app2", api.current_app("1"))
        self.assertIn("app2", captured["text"])
        flat = [b for row in captured["kb"] for b in row]
        self.assertTrue(any(str(b.get("callback_data", "")).startswith("a:app2:") for b in flat))

    def test_switching_app_shows_that_apps_own_config_not_stale_default(self):
        api.save_config("default", {"title": "Default Title", "description": "Default Desc"})
        api.set_current_app("1", "app2")
        api.save_config("app2", {"title": "App2 Title", "description": "App2 Desc"})
        api.set_current_app("1", "default")
        default_text, _ = api.screen_app("1")
        self.assertIn("Default Title", default_text)
        api.set_current_app("1", "app2")
        app2_text, _ = api.screen_app("1")
        self.assertIn("app2", app2_text)
        self.assertIn("App2 Title", app2_text)
        self.assertNotIn("Default Title", app2_text)
        # Default remains untouched by app2 edits.
        self.assertEqual("Default Title", api.fb_get("codex/apps/default")["title"])

    def test_new_app_is_seeded_with_default_snapshot(self):
        api.save_config("default", {"title": "Template Title"})
        api.ensure_app("newapp", "New App")
        stored = api.fb_get("codex/apps/newapp")
        self.assertEqual("New App", stored["name"])
        self.assertEqual("Template Title", stored["title"])
        # Later default edits must not retroactively change the new app's saved copy.
        api.save_config("default", {"title": "Changed Default"})
        self.assertEqual("Template Title", api.fb_get("codex/apps/newapp")["title"])

    def test_lr_send_menu_uses_uid_for_current_app(self):
        api.set_current_app("1", "app2")
        captured = {}

        def fake_send(chat, text, kb=None):
            captured["chat"] = chat
            captured["text"] = text
            captured["kb"] = kb
            return {"ok": True}

        old_send = api.send
        try:
            api.send = fake_send
            api.lr_send_menu(555, api.lr_load_config(True), uid="1")
        finally:
            api.send = old_send
        self.assertEqual(555, captured["chat"])
        self.assertIn("app2", captured["text"])
        flat = [b for row in captured["kb"] for b in row]
        app_btn = [b for b in flat if "App Control" in b["text"]][0]
        self.assertEqual("m:app", app_btn["callback_data"])


class UnifiedKeyScreenTest(BaseCase):
    def test_new_licence_keys_use_short_unified_format(self):
        key, rec = api.create_key()
        self.assertRegex(key, r"^CDX-[A-Z0-9]{4}-[A-Z0-9]{4}$")
        self.assertEqual("licence", api.get_key_record(key).get("kind"))

    def test_legacy_long_licence_key_still_valid_and_binds(self):
        now = api.now_ms()
        long_key = "CDX-MV8RRE6N-WE5UWVL2NEFC"
        self.fb._set("codex/licenses/" + long_key, {
            "enabled": True,
            "createdAt": now - 1000,
            "updatedAt": now - 1000,
            "expiresAt": now + 86400000,
            "maxDevices": 1,
            "devices": {},
        })
        d = api.access_decision(long_key, "CDX-AB12-CD34", 48)
        self.assertTrue(d.get("ok"))
        self.assertEqual("valid", d.get("state"))
        bound = api.access_decision(long_key, "CDX-9999-9999", 48)
        self.assertEqual("device_mismatch", bound.get("state"))

    def test_unified_keys_screen_shows_licence_and_login_keys_together(self):
        now = api.now_ms()
        self.seed_login()
        self.fb._set("codex/licenses/CDX-AAAA-BBBB", {
            "enabled": True, "createdAt": now, "updatedAt": now,
            "expiresAt": now + 86400000, "maxDevices": 1, "devices": {},
        })
        api.lr_bind_login_device("CDX-CCCC-DDDD", "CDX-AB12-CD34")
        # create login key for filter test
        cfg = api.fb_get(api.LR_PATH)
        keys = dict(cfg.get("keys") or {})
        keys["CDX-CCCC-DDDD"] = {"device": "CDX-AB12-CD34", "expiry": now + 86400000, "banned": False, "created": now}
        cfg["keys"] = keys
        api.fb_put(api.LR_PATH, cfg)
        text, kb = api.screen_keys("1")
        self.assertIn("CDX-AAAA-BBBB", text)
        self.assertIn("CDX-CCCC-DDDD", text)
        self.assertIn("LICENCE", text)
        self.assertIn("LOGIN", text)
        self.assertIn("CDX-AB12-CD34", text)
        licence_text, _ = api.screen_keys("1", "licence")
        self.assertIn("CDX-AAAA-BBBB", licence_text)
        self.assertNotIn("CDX-CCCC-DDDD", licence_text)
        login_text, _ = api.screen_keys("1", "login")
        self.assertIn("CDX-CCCC-DDDD", login_text)
        self.assertNotIn("CDX-AAAA-BBBB", login_text)
        bound_text, _ = api.screen_keys("1", "bound")
        self.assertIn("CDX-CCCC-DDDD", bound_text)
        self.assertNotIn("CDX-AAAA-BBBB", bound_text)

    def test_key_info_shows_bound_device(self):
        self.seed_login()
        info = api.key_info_text("CDX-CCCC-DDDD")
        self.assertIn("Key not found", info)
        now = api.now_ms()
        cfg = api.fb_get(api.LR_PATH)
        keys = dict(cfg.get("keys") or {})
        keys["CDX-CCCC-DDDD"] = {"device": "CDX-AB12-CD34", "expiry": now + 86400000, "banned": False, "created": now}
        cfg["keys"] = keys
        api.fb_put(api.LR_PATH, cfg)
        info = api.key_info_text("CDX-CCCC-DDDD")
        self.assertIn("LOGIN", info)
        self.assertIn("CDX-AB12-CD34", info)

    def test_login_key_ban_callback(self):
        self.seed_login()
        now = api.now_ms()
        cfg = api.fb_get(api.LR_PATH)
        keys = dict(cfg.get("keys") or {})
        keys["CDX-CCCC-DDDD"] = {"device": "CDX-AB12-CD34", "expiry": now + 86400000, "banned": False, "created": now}
        cfg["keys"] = keys
        api.fb_put(api.LR_PATH, cfg)
        ok, msg = api.toggle_login_ban("CDX-CCCC-DDDD")
        self.assertTrue(ok)
        self.assertEqual("banned", api.get_key_record("CDX-CCCC-DDDD").get("status"))
        ok, msg = api.toggle_login_ban("CDX-CCCC-DDDD")
        self.assertTrue(ok)
        self.assertEqual("active", api.get_key_record("CDX-CCCC-DDDD").get("status"))


class HygieneTest(BaseCase):
    def test_pending_state_ttl_expires(self):
        old = api.now_ms() - api.PENDING_TTL_MS - 1000
        self.fb._set("codex/pending/42", {"action": "lr:_genkey", "data": "", "at": old})
        self.assertEqual({}, api.pending_get("42"))
        self.assertIsNone(api.fb_get("codex/pending/42"))

    def test_webhook_fails_closed_without_secret(self):
        api.WEBHOOK_SECRET = ""
        self.assertFalse(api._webhook_authorized(""))
        self.assertFalse(api._webhook_authorized("anything"))
        self.assertFalse(api._admin_secret_ok({"secret": ["x"]}))

    def test_webhook_requires_matching_secret(self):
        api.WEBHOOK_SECRET = "hook-secret"
        self.assertFalse(api._webhook_authorized(""))
        self.assertFalse(api._webhook_authorized("wrong"))
        self.assertTrue(api._webhook_authorized("hook-secret"))

    def test_setup_requires_configured_admin_secret(self):
        api.WEBHOOK_SECRET = "hook-secret"
        api.KEY_SECRET = "key-secret"
        self.assertFalse(api._admin_secret_ok({"secret": [""]}))
        self.assertFalse(api._admin_secret_ok({"secret": ["wrong"]}))
        self.assertTrue(api._admin_secret_ok({"secret": ["hook-secret"]}))
        self.assertTrue(api._admin_secret_ok({"secret": ["key-secret"]}))

    def test_env_diag_never_leaks_values(self):
        original = (api.BOT_TOKEN, api.FIREBASE_SECRET, api.KEY_SECRET, api.WEBHOOK_SECRET)
        try:
            api.BOT_TOKEN = "bot-token-value"
            api.FIREBASE_SECRET = "fb-secret-value"
            api.KEY_SECRET = "key-secret-value"
            api.WEBHOOK_SECRET = "hook-secret-value"
            diag = api.env_diag()
            dump = str(diag)
            self.assertTrue(diag["env"]["BOT_TOKEN"])
            self.assertTrue(diag["env"]["FIREBASE_SECRET"])
            self.assertNotIn("bot-token-value", dump)
            self.assertNotIn("fb-secret-value", dump)
            self.assertNotIn("key-secret-value", dump)
            self.assertNotIn("hook-secret-value", dump)
        finally:
            api.BOT_TOKEN, api.FIREBASE_SECRET, api.KEY_SECRET, api.WEBHOOK_SECRET = original

    def test_rules_sync_requires_firebase_secret(self):
        original = api.FIREBASE_SECRET
        try:
            api.FIREBASE_SECRET = ""
            res = api.firebase_rules_sync("dryrun")
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "FIREBASE_SECRET_missing")
        finally:
            api.FIREBASE_SECRET = original

    def test_migration_backup_keys_are_firebase_safe(self):
        self.fb._set("codex/licenses/CDX-AAAA-BBBB", {"enabled": True, "maxDevices": 1})
        backup = api.migration_backup()
        self.assertEqual(set(backup["paths"].keys()), {"login", "licenses", "keys"})
        for name in backup["paths"]:
            self.assertFalse(any(ch in name for ch in ".#$[]/"))
        # Real Firebase rejects keys containing "/", so backup must be storable.
        self.fb._set("codex/backups/test", backup)
        res = api.rollback_migration("test")
        self.assertTrue(res["ok"])

    def test_rules_sync_dryrun_loads_repo_rules(self):
        original = api.FIREBASE_SECRET
        try:
            api.FIREBASE_SECRET = "fb-secret"
            res = api.firebase_rules_sync("dryrun")
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["root"][".read"], False)
            self.assertEqual(res["root"][".write"], False)
            self.assertEqual(res["root"]["codex"][".read"], False)
        finally:
            api.FIREBASE_SECRET = original


if __name__ == "__main__":
    unittest.main(verbosity=2)
