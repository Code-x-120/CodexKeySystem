# CODEX KEY SYSTEM v2.0

Teen alag kits — **Login**, **Verify** aur **Toast/Dialog** — ko ek hi system me
merge kiya gaya hai. Ek hi Firebase tree, ek hi Telegram bot, ek hi web panel,
aur har injected app par poora control.

```
Android app ──► Vercel API ──► Firebase  ◄──  Telegram bot / panel
```

> Authoritative client: CODEX Android (`com.codex.assistant`, native Kotlin).
> Purane DEX/Smali hook files `_legacy/` me quarantine hain — unhe edit na karo.

- **Ek key = ek device.** Panel, bot aur login DEX teeno `maxDevices = 1`
  enforce karte hain.
- **Force update sirf purane versions par.** Naya version normal chalta hai
  (`force_update_below`), aur poora emergency lock alag button hai.
- **Har app ka apna dialog.** `?config&app=APPID` se per-app title, text,
  announcement, links aur force rule.
- **Bot stateless hai.** Pending input state Firebase me rehta hai, is liye
  Vercel cold start par bhi kaam karta hai.

---

## Files

| File | Kaam |
|---|---|
| `api/index.py` | Unified Telegram bot + app API (stdlib only) |
| `panel/index.html` | Key Studio web panel (single file) |
| `_legacy/dex/*.dex` | LEGACY (quarantined) — purane DEX modules |
| `_legacy/hooks/*.txt` | LEGACY (quarantined) — purane Smali hook lines |
| `assets/codex_firebase_url.txt` | Legacy Firebase base URL reference |
| `assets/codex_verify.json` | Legacy host/logo config placeholder |
| `vercel.json` | Vercel routes + function settings |
| `config.env.example` | Environment variables ka sample |
| `firebase.rules.json` | Firebase rules (codex tree only) |

---

## 1. Firebase

1. Firebase console me Realtime Database kholo (project: `codexassistant-86de8`
   ya apna naya).
2. Database URL copy karo, misal:
   `https://codexassistant-86de8-default-rtdb.firebaseio.com`
3. `assets/codex_firebase_url.txt` me sirf wahi base URL likho.
4. Vercel env me `FIREBASE_SECRET` (Firebase Console → Project settings →
   Service accounts → Database secrets / legacy token) set karo. Backend isi se
   authenticated REST calls karta hai.
5. Rules deploy karo: `firebase.rules.json` deny-by-default hai (sirf
   `codex/apps` public read; baqi sab server-only). Vercel par admin endpoint se
   apply kar sakte ho:
   `GET /api/bot?rules=apply&secret=<KEY_SECRET>` (dry-run: `?rules=dryrun`).
   Ya Firebase Console → Realtime Database → Rules me paste karo.

> `FIREBASE_SECRET` ke bagair deny-by-default rules lagane se bot/panel band ho
> jayenge. Pehle env set karo, phir rules apply karo.

---

## 2. Bot deploy (Vercel)

1. GitHub repo import karo (`Code-x-120/CodexKeySystem`).
2. Project Settings → Environment Variables me `config.env.example` wali values
   dalo. Kam az kam:
   - `BOT_TOKEN`
   - `ADMIN_IDS`
   - `FIREBASE_URL`
   - `FIREBASE_SECRET` (required for private rules)
   - `SUPPORT_URL`
   - `KEY_SECRET` (admin/migrate/rules secret)
   - `WEBHOOK_SECRET` (Telegram webhook secret; unset ho to `KEY_SECRET` fallback)
3. Deploy karo.
4. Webhook ek baar set karo (secret bhi set hota hai):

```
https://<HOST>/api/bot?setup=1&secret=<KEY_SECRET>
```

Ya manually:

```
https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<HOST>/api/index&secret_token=<SECRET>
```

5. Bot ko `/start` bhejo. Pehli baar `/id` se apni numeric ID confirm karo aur
   wahi `ADMIN_IDS` me dalo.

Local polling (Vercel ke bagair test):

```bash
cp config.env.example config.env   # values bharo
python3 api/index.py
```

---

## 3. Key Studio panel

`panel/index.html` static hai. Vercel par deploy hone ke baad:

```
https://<HOST>/
```

Pehli baar Firebase database URL paste karo. URL sirf browser ke
`localStorage` me rehta hai, server par nahi jata.

Panel se:

- device-bound key generate (`CDX-XXXXXXXX-XXXXXXXXXXXX`)
- key copy / disable / enable / unbind / delete
- device block / unblock / info
- per-app mode: Normal, Force old, Force all, Off
- JSON export

---

## 4. DEX inject (APK)

Har module alag DEX hai. APK me next free number par rakho:

```
classes2.dex  -> classes_login.dex
classes3.dex  -> classes_verify.dex
classes4.dex  -> classes_toast.dex
```

`assets/` ka content APK ke `assets/` folder me copy karo:

```
assets/codex_firebase_url.txt
assets/codex_verify.json
```

Phir launcher Activity ke `onCreate()` me hooks lagao — detail ke liye
`hooks/01_login.txt`, `hooks/02_verify.txt`, `hooks/03_toast.txt` dekho.

Short version:

```smali
invoke-static {p0}, Lcom/codex/key/CodexLogin;->start(Landroid/app/Activity;)V
invoke-static {p0}, Lcom/codex/key/CodexVerify;->init(Landroid/app/Activity;)V
invoke-static {p0}, Lcom/codex/key/CodexToast;->init(Landroid/content/Context;)V
```

Apna host:

```smali
const-string v0, "https://your-host.vercel.app"
invoke-static {p0, v0}, Lcom/codex/key/CodexVerify;->init(Landroid/app/Activity;Ljava/lang/String;)V

const-string v0, "https://your-host.vercel.app/api/index?config&app=myapp"
invoke-static {p0, v0}, Lcom/codex/key/CodexToast;->init(Landroid/content/Context;Ljava/lang/String;)V
```

APK sign karke install karo. Pehli baar app khulne par device ID show hoga —
wahi ID panel me paste karke key generate karo.

---

## 5. Force update — purana vs naya

| Bot / panel action | Firebase | Asar |
|---|---|---|
| **Force old** (`/force 48`) | `force_update=false`, `force_update_below=48` | v47 aur neeche sirf Update Now; v48+ normal |
| **Force all** (`/forceall`) | `force_update=true` | har version force |
| **Normal** (`/normal`) | `force_update=false`, `force_update_below=0` | koi force nahi |
| **Off** (`/off`) | `enabled=false` | dialog band |

App har 20 second me config leta hai, is liye button dabane ke baad
20–30 second ruko. `latest_version` sirf display/reference ke liye hai.

---

## 6. Bot commands

```
/apps  /app ID  /addapp ID [name]  /delapp ID
/normal  /force VERSION  /forceall  /off  /on
/announce TEXT|off  /title TEXT  /text TEXT
/tglink URL  /applink URL  /expire YYYY-MM-DD|off  /minver VERSION

/devices  /pending  /approve DID [days|date]  /block DID  /unblock DID  /id
/keys  /genkey DID [days|date]  /genlist [count] [days]
/keyinfo KEY  /revoke KEY  /unbind KEY  /extend KEY days
/enable KEY  /disable KEY

/stats  /health  /webhook  /setwebhook URL  /delwebhook
/logs  /broadcast TEXT  /menu  /help
```

Key format: naya `CDX-XXXX-XXXX`; purana `CDX-XXXXXXXX-XXXXXXXXXXXX` bhi valid hai.

---

## 7. Security

- `config.env` kabhi GitHub par commit na karo — `.gitignore` me hai.
- `WEBHOOK_SECRET` set karo (unset ho to backend `KEY_SECRET` fallback use karta
  hai; dono khali hon to webhook POST 403 reject hota hai).
- `FIREBASE_SECRET` set karke `firebase.rules.json` apply karo. Deny-by-default
  rules ke baad sirf Vercel backend (secret ke sath) DB access kar sakta hai.
- Admin endpoints (`?setup=1`, `?migrate=`, `?rules=`, `?envcheck=1`,
  `?rollback=`) sab `secret=<KEY_SECRET>` mangte hain.
- Panel URL ko public mat karo, `ADMIN_IDS` sirf apni ID rakho, keys/device IDs
  share na karo. Bot token leak ho to BotFather se revoke karo.

---

## 8. Troubleshooting

| Masla | Hal |
|---|---|
| App dialog nahi dikha | `?config` URL check karo; host reachable hona chahiye; 20s wait |
| "Device limit reached" | Key pehle se kisi device se bound hai — panel se Unbind karo |
| "License expired" | `/extend KEY 30` ya panel se naya key |
| Verify screen atka | `codex_verify.json` ka `host_url` aur `key_secret` check karo |
| Bot reply nahi karta | webhook URL, `BOT_TOKEN`, `ADMIN_IDS` check karo; `/webhook` chalao |
| Panel connect nahi hota | Firebase URL base hona chahiye, `.json` ya path nahi |
| Force update sab par | `force_update=true` ho gaya hoga — `/force 48` se version-gated karo |

---

CODEX KEY SYSTEM · one key, one device, full control.
