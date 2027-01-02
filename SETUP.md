# CODEX KEY SYSTEM — SETUP (APK + Vercel)

Ye guide sirf setup steps ke liye hai. Features aur commands `README.md` me hain.

---

## A. Bot + panel (5 minute)

1. Repo Vercel par import karo.
2. Environment variables:

```
BOT_TOKEN=...
ADMIN_IDS=...
FIREBASE_URL=https://...firebaseio.com
FIREBASE_SECRET=...       # Firebase legacy database secret (private rules ke liye)
SUPPORT_URL=https://t.me/...
KEY_SECRET=...            # admin/migrate/rules secret
WEBHOOK_SECRET=...        # optional; unset ho to KEY_SECRET fallback
```

3. Deploy hone ke baad webhook (secret ke sath):

```
https://<HOST>/api/bot?setup=1&secret=<KEY_SECRET>
```

Ya manually:

```
https://api.telegram.org/bot<TOKEN>/setWebhook?url=https://<HOST>/api/index&secret_token=<SECRET>
```

4. Bot me `/id` bhejo, apni ID `ADMIN_IDS` me add karo, redeploy karo.
5. Panel: `https://<HOST>/` — Firebase URL paste karo.

---

## B. LEGACY: APK me DEX + assets (quarantined)

> CODEX Android app ab native Kotlin auth gate use karta hai. Ye steps sirf
> purane DEX integration ke liye hain (`_legacy/` folder).

### B1. Files

```
_legacy/dex/classes_login.dex    -> classes2.dex
_legacy/dex/classes_verify.dex   -> classes3.dex
_legacy/dex/classes_toast.dex    -> classes4.dex
assets/codex_firebase_url.txt
assets/codex_verify.json
```

Agar APK me pehle se `classes2.dex` hai to next free number use karo. Number
ki koi limit nahi, bas duplicate na ho.

### B2. apktool se decode

```bash
apktool d app.apk -o work
```

### B3. DEX copy

```bash
cp _legacy/dex/classes_login.dex  work/classes2.dex
cp _legacy/dex/classes_verify.dex work/classes3.dex
cp _legacy/dex/classes_toast.dex  work/classes4.dex
```

### B4. Assets copy

```bash
mkdir -p work/assets
cp assets/codex_firebase_url.txt work/assets/
cp assets/codex_verify.json     work/assets/
```

`codex_firebase_url.txt` me sirf base URL:

```
https://your-project-default-rtdb.firebaseio.com
```

`codex_verify.json`:

```json
{
  "admin_url": "https://t.me/YourUsername",
  "host_url": "https://your-host.vercel.app",
  "key_secret": "REPLACE_WITH_KEY_SECRET",
  "logo_url": "https://files.catbox.moe/g7su2i.png",
  "valid_hours": 48
}
```

### B5. Hook — launcher Activity

`work/smali/.../MainActivity.smali` (ya jo launcher ho) me `onCreate` ke
`invoke-super` ke baad:

```smali
invoke-static {p0}, Lcom/codex/key/CodexLogin;->start(Landroid/app/Activity;)V
invoke-static {p0}, Lcom/codex/key/CodexVerify;->init(Landroid/app/Activity;)V
invoke-static {p0}, Lcom/codex/key/CodexToast;->init(Landroid/content/Context;)V
```

Teen hooks ek hi Activity me lag sakte hain. Agar sirf dialog chahiye to sirf
toast hook lagao.

Apna host DEX ke andar:

```smali
const-string v0, "https://your-host.vercel.app"
invoke-static {p0, v0}, Lcom/codex/key/CodexVerify;->init(Landroid/app/Activity;Ljava/lang/String;)V

const-string v0, "https://your-host.vercel.app/api/index?config&app=myapp"
invoke-static {p0, v0}, Lcom/codex/key/CodexToast;->init(Landroid/content/Context;Ljava/lang/String;)V
```

### B6. Build + sign

```bash
apktool b work -o patched.apk
apksigner sign --ks mykey.jks --out final.apk patched.apk
```

`apksigner` na ho to `uber-apk-signer` ya Android Studio ka signing use karo.
Install se pehle purana app uninstall karna better hai (signature mismatch).

---

## C. Pehla test

1. App kholo → login screen + device ID show hoga.
2. Device ID copy karo.
3. Panel → Generate key → device ID paste → 30 days → Generate.
4. Key app me paste karo → Verify.
5. Bot `/devices` me device `ACTIVE` dikhna chahiye.
6. Bot `/force 48` chalao → purana version force update, naya normal.
7. Bot `/announce Test` chalao → 20 second me app me announcement.

---

## D. Common errors

| Error | Wajah / hal |
|---|---|
| `Firebase URL file missing or invalid` | `assets/codex_firebase_url.txt` APK me nahi hai |
| `Device limit reached` | key already bound; panel se Unbind |
| `License expired` | `/extend KEY 30` |
| `Device unbound. Verify again.` | panel/bot se device unbind hua; dobara key lagao |
| Dialog nahi aata | host URL galat / `?config` reachable nahi |
| Verify atka | `codex_verify.json` missing ya `host_url` galat |
| `Unsupported update` / crash | DEX number duplicate; `classesN.dex` check karo |
| Bot webhook 401 | `WEBHOOK_SECRET` set hai lekin `secret_token` webhook me nahi |

---

## E. Firebase rules

`firebase.rules.json` deny-by-default hai: sirf `codex/apps` public read hai,
baqi sab paths server-only (Vercel backend `FIREBASE_SECRET` se access karta
hai).

Apply karne se PEHLE Vercel env me `FIREBASE_SECRET` set karke redeploy karo.
Phir:

```
https://<HOST>/api/bot?rules=dryrun&secret=<KEY_SECRET>   # check
https://<HOST>/api/bot?rules=apply&secret=<KEY_SECRET>    # live apply
https://<HOST>/api/bot?envcheck=1&secret=<KEY_SECRET>     # env presence
```

Ya Firebase Console → Realtime Database → Rules me `firebase.rules.json` paste
karo.

> `WEBHOOK_SECRET` is required for Telegram webhook auth. If it is not set, the backend uses `KEY_SECRET` as the webhook secret; if neither is set, webhook POSTs are rejected (403).
