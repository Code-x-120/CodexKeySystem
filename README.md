# CODEX KEY SYSTEM v2.0

Teen alag kits — **Login**, **Verify** aur **Toast/Dialog** — ko ek hi system me
merge kiya gaya hai. Ek hi Firebase tree, ek hi Telegram bot, ek hi web panel,
aur har injected app par poora control.

```
App  ──►  DEX modules  ──►  Firebase  ◄──  Telegram bot
                              ▲
                              └──────────  Key Studio panel
```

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
| `dex/classes_login.dex` | Login module — Firebase licence + one-device binding |
| `dex/classes_verify.dex` | Verify module — device approval / block / expiry |
| `dex/classes_toast.dex` | Toast module — dialog, announcement, force update |
| `assets/codex_firebase_url.txt` | Login DEX ka Firebase base URL |
| `assets/codex_verify.json` | Verify DEX ka host, secret, logo, hours |
| `hooks/*.txt` | Smali hook lines (login / verify / toast) |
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
4. Rules ke liye `firebase.rules.json` paste karo. Ye `codex` tree ko open
   rakhta hai (DEX bina login ke REST use karta hai) aur baqi tree block karta
   hai.

> DEX modules Firebase Auth nahi karte, is liye `codex` tree public rehna
> zaroori hai. Panel URL ko private rakho aur `WEBHOOK_SECRET` zaroor lagao.

---

## 2. Bot deploy (Vercel)

1. GitHub repo import karo (`Code-x-120/CodexKeySystem`).
2. Project Settings → Environment Variables me `config.env.example` wali values
   dalo. Kam az kam:
   - `BOT_TOKEN`
   - `ADMIN_IDS`
   - `FIREBASE_URL`
   - `SUPPORT_URL`
   - `KEY_SECRET` (wahi jo `codex_verify.json` me hai)
3. Deploy karo.
4. Webhook ek baar set karo:

```
https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<HOST>/api/index
```

Agar `WEBHOOK_SECRET` set kiya hai to:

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

Key format: `CDX-XXXXXXXX-XXXXXXXXXXXX` (3 parts: `CDX`, 8 chars, 12 chars).

---

## 7. Security

- `config.env` kabhi GitHub par commit na karo — `.gitignore` me hai.
- `WEBHOOK_SECRET` set karo, warna koi bhi fake update POST kar sakta hai.
- Firebase `codex` tree open hai (DEX requirement). Is liye:
  - panel URL ko public mat karo,
  - `ADMIN_IDS` sirf apni ID rakho,
  - keys aur device IDs kisi ke sath share na karo.
- Bot token leak ho jaye to BotFather se revoke karke naya lagao.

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
