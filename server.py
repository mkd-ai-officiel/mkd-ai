"""MK-D AI - serveur : comptes, paiements, abonnements, génération vidéo."""
import os, re, shutil, json, time, uuid, hmac, hashlib, sqlite3, subprocess, threading
from pathlib import Path
from typing import Optional, List
import jwt
import requests
from fastapi import FastAPI, Depends, HTTPException, Header, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

ENV = os.environ.get
JWT_SECRET = ENV("JWT_SECRET", "")
assert len(JWT_SECRET) >= 32, "JWT_SECRET manquant ou trop court (32 caractères min.)"
BASE_URL = ENV("BASE_URL", "http://localhost:8000")
OWNERS = {e.strip().lower() for e in ENV("OWNER_EMAILS", "").split(",") if e.strip()}
OWNER_HASH = ENV("OWNER_CODE_HASH", "")
PAY_SECRET = ENV("PAY_WEBHOOK_SECRET", "")
DATA = Path(ENV("DATA_DIR", "data")); DATA.mkdir(exist_ok=True)
DB = ENV("DB_PATH", "mkd.db")

# ---- Tarifs (FCFA). Le serveur décide du prix, jamais l'application. ----
TIERS = [(20, 0), (30, 8000), (40, 12000), (60, 20000)]
SUBS = {1: 40000, 2: 75000, 3: 90000}
FREE_PER_DAY = 3
RATIOS = {"16/9": (1280, 720, "16:9"), "9/16": (720, 1280, "9:16"),
          "4/5": (864, 1080, "9:16"), "1/1": (1080, 1080, "9:16")}
LANGS = {"fr": "French", "en": "English", "es": "Spanish"}
POS = {"top-right": "W-w-20:20", "top-left": "20:20",
       "bottom-right": "W-w-20:H-h-20", "bottom-left": "20:H-h-20"}

def price(sec):
    for m, p in TIERS:
        if sec <= m: return p
    return TIERS[-1][1]

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, email TEXT UNIQUE, pw TEXT,
      owner INTEGER DEFAULT 0, sub_until REAL DEFAULT 0, fails INTEGER DEFAULT 0, fail_ts REAL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS pays(ref TEXT PRIMARY KEY, uid TEXT, kind TEXT, amount INTEGER,
      meta TEXT, status TEXT, used INTEGER DEFAULT 0, ts REAL);
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, uid TEXT, status TEXT, msg TEXT, out TEXT, ts REAL);
    """)

app = FastAPI(title="MK-D AI")
app.add_middleware(CORSMiddleware, allow_origins=[o for o in ENV("ALLOWED_ORIGINS", "").split(",") if o],
                   allow_headers=["*"], allow_methods=["*"])

# ---- Sécurité de base ----
def hpw(p, salt=None):
    salt = salt or os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(p.encode(), salt=salt, n=2**14, r=8, p=1).hex()

def cpw(p, stored):
    salt, h = stored.split(":")
    return hmac.compare_digest(hpw(p, bytes.fromhex(salt)).split(":")[1], h)

def tok(uid, ttl=7 * 86400, **k):
    return jwt.encode({"sub": uid, "exp": time.time() + ttl, **k}, JWT_SECRET, "HS256")

def me(authorization: str = Header(None)):
    try:
        p = jwt.decode((authorization or "").removeprefix("Bearer "), JWT_SECRET, ["HS256"])
        if "dl" in p: raise ValueError
    except Exception:
        raise HTTPException(401, "Connexion requise")
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE id=?", (p["sub"],)).fetchone()
    if not u: raise HTTPException(401, "Connexion requise")
    return u

def is_owner(u): return bool(u["owner"]) or u["email"] in OWNERS

hits = {}
def limit(key, n, sec):
    now = time.time(); a = [t for t in hits.get(key, []) if now - t < sec]
    if len(a) >= n: raise HTTPException(429, "Trop de tentatives, réessayez plus tard")
    a.append(now); hits[key] = a

def ip(r): return r.client.host if r.client else "?"

# ---- Comptes ----
class Cred(BaseModel):
    email: str
    password: str

@app.post("/auth/register")
def register(b: Cred, r: Request):
    limit("reg" + ip(r), 5, 3600)
    e = b.email.strip().lower()
    if "@" not in e or len(b.password) < 8:
        raise HTTPException(400, "Email invalide ou mot de passe trop court (8 caractères min.)")
    uid = uuid.uuid4().hex
    try:
        with db() as c: c.execute("INSERT INTO users(id,email,pw) VALUES(?,?,?)", (uid, e, hpw(b.password)))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email déjà utilisé")
    return {"token": tok(uid)}

@app.post("/auth/login")
def login(b: Cred, r: Request):
    limit("log" + ip(r), 10, 900)
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE email=?", (b.email.strip().lower(),)).fetchone()
    if not u or not cpw(b.password, u["pw"]): raise HTTPException(401, "Identifiants incorrects")
    return {"token": tok(u["id"])}

@app.get("/me")
def whoami(u=Depends(me)):
    return {"email": u["email"], "owner": is_owner(u), "sub_until": u["sub_until"]}

class Code(BaseModel):
    code: str

@app.post("/owner/unlock")
def unlock(b: Code, u=Depends(me)):
    now = time.time()
    if u["fails"] >= 5 and now - u["fail_ts"] < 3600: raise HTTPException(429, "Trop d'essais")
    ok = bool(OWNER_HASH) and hmac.compare_digest(
        hashlib.sha256(("mkd:" + b.code).encode()).hexdigest(), OWNER_HASH)
    with db() as c:
        if ok: c.execute("UPDATE users SET owner=1, fails=0 WHERE id=?", (u["id"],))
        else: c.execute("UPDATE users SET fails=CASE WHEN ?-fail_ts>3600 THEN 1 ELSE fails+1 END, fail_ts=? WHERE id=?",
                        (now, now, u["id"]))
    if not ok: raise HTTPException(403, "Code incorrect")
    return {"owner": True}

# ---- Paiements ----
class Pay(BaseModel):
    phone: str = ""
    kind: str            # "clip" ou "sub"
    seconds: int = 0
    months: int = 0
    method: str = "mobile_money"

def checkout_url(ref, amount, email, method):
    """À BRANCHER : créez ici la page de paiement chez CinetPay / PayDunya / Flutterwave / Stripe
    (selon leur documentation) et renvoyez son URL. Passez `ref` comme référence de transaction."""
    if ENV("PAYMENT_DEV_MODE") == "1": return f"{BASE_URL}/dev/pay/{ref}"
    raise HTTPException(501, "Fournisseur de paiement non branché")


# ---- MTN MoMo (API Collection) ----
def M(k, d=""): return ENV("MOMO_" + k, d)
MOMO_ENV = M("ENVIRONMENT", "sandbox")
MOMO_URL = M("BASE_URL", "https://sandbox.momodeveloper.mtn.com" if MOMO_ENV == "sandbox" else "https://proxy.momoapi.mtn.com")
MOMO_TARGET = M("TARGET_ENV", "sandbox" if MOMO_ENV == "sandbox" else "")
MOMO_CUR = M("CURRENCY", "EUR" if MOMO_ENV == "sandbox" else "XOF")
_mt = {"v": "", "exp": 0.0}

def momo_headers():
    if _mt["exp"] < time.time() + 60:
        r = requests.post(MOMO_URL + "/collection/token/", auth=(M("API_USER_ID"), M("API_KEY")),
                          headers={"Ocp-Apim-Subscription-Key": M("SUBSCRIPTION_KEY")}, timeout=20)
        r.raise_for_status(); d = r.json()
        _mt["v"], _mt["exp"] = d["access_token"], time.time() + int(d.get("expires_in", 3600))
    return {"Authorization": "Bearer " + _mt["v"], "X-Target-Environment": MOMO_TARGET,
            "Ocp-Apim-Subscription-Key": M("SUBSCRIPTION_KEY")}

def momo_amount(fcfa):   # en sandbox, seule la devise EUR est acceptée : montant converti pour les tests
    return str(max(1, round(fcfa / 656))) if MOMO_CUR == "EUR" else str(fcfa)

def momo_request(ref, amount, phone):
    r = requests.post(MOMO_URL + "/collection/v1_0/requesttopay",
        headers={**momo_headers(), "X-Reference-Id": str(uuid.UUID(ref)), "Content-Type": "application/json"},
        json={"amount": momo_amount(amount), "currency": MOMO_CUR, "externalId": ref[:32],
              "payer": {"partyIdType": "MSISDN", "partyId": phone},
              "payerMessage": "MK-D AI", "payeeNote": "MK-D AI"}, timeout=20)
    if r.status_code != 202: raise HTTPException(502, "Paiement refusé par MTN")

def momo_status(ref):
    r = requests.get(MOMO_URL + "/collection/v1_0/requesttopay/" + str(uuid.UUID(ref)), headers=momo_headers(), timeout=20)
    r.raise_for_status(); return r.json()

@app.post("/pay/start")
def pay_start(b: Pay, u=Depends(me)):
    if b.kind == "sub" and b.months in SUBS: amt, meta = SUBS[b.months], {"months": b.months}
    elif b.kind == "clip" and 20 < b.seconds <= 60: amt, meta = price(b.seconds), {"seconds": b.seconds}
    else: raise HTTPException(400, "Demande invalide")
    ref = uuid.uuid4().hex
    with db() as c:
        c.execute("INSERT INTO pays VALUES(?,?,?,?,?,?,0,?)",
                  (ref, u["id"], b.kind, amt, json.dumps(meta), "pending", time.time()))
    if M("SUBSCRIPTION_KEY"):
        phone = re.sub(r"\D", "", b.phone)
        try:
            if not 8 <= len(phone) <= 15 or (MOMO_ENV == "production" and not phone.startswith("229")):
                raise HTTPException(400, "Numéro MTN invalide (format 229...)")
            momo_request(ref, amt, phone)
        except Exception as e:
            with db() as c: c.execute("UPDATE pays SET status='failed' WHERE ref=?", (ref,))
            raise e if isinstance(e, HTTPException) else HTTPException(502, "Paiement MTN indisponible")
        return {"ref": ref, "amount": amt, "currency": "XOF", "status": "pending"}
    return {"ref": ref, "amount": amt, "currency": "XOF", "url": checkout_url(ref, amt, u["email"], b.method)}

@app.get("/pay/status/{ref}")
def pay_status(ref: str, u=Depends(me)):
    with db() as c: p = c.execute("SELECT * FROM pays WHERE ref=? AND uid=?", (ref, u["id"])).fetchone()
    if not p: raise HTTPException(404)
    if p["status"] == "pending" and M("SUBSCRIPTION_KEY"):
        try: d = momo_status(ref)
        except Exception: return {"status": "pending"}
        st = d.get("status")
        # confirmation de serveur à serveur : statut, devise et montant vérifiés auprès de MTN
        if st == "SUCCESSFUL" and d.get("currency") == MOMO_CUR and float(d.get("amount", 0)) >= float(momo_amount(p["amount"])):
            mark_paid(ref)
        elif st == "FAILED":
            with db() as c: c.execute("UPDATE pays SET status='failed' WHERE ref=?", (ref,))
    with db() as c: return {"status": c.execute("SELECT status FROM pays WHERE ref=?", (ref,)).fetchone()["status"]}

def mark_paid(ref):
    with db() as c:
        p = c.execute("SELECT * FROM pays WHERE ref=?", (ref,)).fetchone()
        if not p or p["status"] != "pending": return
        c.execute("UPDATE pays SET status='paid' WHERE ref=?", (ref,))
        if p["kind"] == "sub":
            m = json.loads(p["meta"])["months"]
            cur = c.execute("SELECT sub_until FROM users WHERE id=?", (p["uid"],)).fetchone()["sub_until"]
            c.execute("UPDATE users SET sub_until=? WHERE id=?", (max(time.time(), cur) + m * 30 * 86400, p["uid"]))

def verify_with_provider(ref) -> bool:
    """OBLIGATOIRE en production : interrogez l'API du fournisseur pour confirmer que la
    transaction `ref` est bien payée ET que le montant correspond. Par sécurité : False."""
    return False

@app.post("/webhooks/payment")
async def webhook(r: Request):
    body = await r.body()
    good = hmac.new(PAY_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not PAY_SECRET or not hmac.compare_digest(r.headers.get("X-Signature", ""), good):
        raise HTTPException(403)
    d = json.loads(body)
    ref = str(d.get("ref", ""))
    if d.get("status") == "paid" and verify_with_provider(ref): mark_paid(ref)
    return {"ok": True}

if ENV("PAYMENT_DEV_MODE") == "1":
    print("!!! PAYMENT_DEV_MODE actif : paiements simulés. NE JAMAIS ACTIVER EN PRODUCTION !!!")
    @app.get("/dev/pay/{ref}")
    def devpay(ref: str):
        mark_paid(ref); return {"paid": ref}

# ---- Génération vidéo ----
class Scene(BaseModel):
    prompt: str
    voice: str = ""
    seconds: int

class Job(BaseModel):
    scenes: List[Scene] = []
    idea: str = ""        # mode simple : une idée, le serveur écrit les scènes
    voice: str = ""
    seconds: int = 0
    format: str = "16/9"
    lang: str = "fr"
    realistic: bool = True
    rights: bool = False
    logo_pos: str = "top-right"

def split_secs(total):   # scènes de 8 s maximum = un clip IA chacune
    n = -(-total // 8); b, r = divmod(total, n)
    return [b + (1 if i < r else 0) for i in range(n)]

def expand(j):
    secs = split_secs(j.seconds); n = len(secs)
    idea, voice = j.idea.strip()[:1000], j.voice.strip()[:600]
    items = None
    if ENV("GEMINI_API_KEY") and ENV("FAKE_VIDEO") != "1":
        try:
            from google import genai
            from google.genai import types
            cl = genai.Client(api_key=ENV("GEMINI_API_KEY"))
            ask = (f"Write a {n}-scene storyboard for ONE continuous video. Idea: {idea}\n"
                   f"Spoken text to use (may be empty; split it across the scenes, in {LANGS[j.lang]}): {voice}\n"
                   f'Return ONLY a JSON list of {n} objects {{"prompt": "...", "voice": "..."}}. '
                   "Each prompt is a detailed visual description in English of 8 seconds of action, "
                   "keeping the same characters, place and style. voice may be empty.")
            r = cl.models.generate_content(model=ENV("TEXT_MODEL", "gemini-2.5-flash"), contents=ask,
                    config=types.GenerateContentConfig(response_mime_type="application/json"))
            items = json.loads(r.text)
            if not isinstance(items, list) or len(items) != n or not all(isinstance(x, dict) for x in items): items = None
        except Exception as e:
            print("expand:", e); items = None
    if items is None:
        items = [{"prompt": f"{idea} (part {i + 1} of {n}, same story, same characters and place)",
                  "voice": voice if i == 0 else ""} for i in range(n)]
    return [Scene(prompt=str(it.get("prompt") or idea)[:800], voice=str(it.get("voice") or "")[:300], seconds=secs[i])
            for i, it in enumerate(items)]

def run(cmd):
    subprocess.run([str(x) for x in cmd], check=True, capture_output=True, timeout=900)

def build_prompt(p, voice, j):
    s = p.strip()[:800]
    if j.realistic: s += ". Photorealistic, natural lighting, natural skin and movement, no on-screen text."
    if voice: s += f' The person says in {LANGS[j.lang]}: "{voice.replace(chr(34), chr(39))[:300]}"'
    return s

def gen_clip(prompt, ratio, img, out):
    if ENV("FAKE_VIDEO") == "1":   # test du montage sans payer l'IA
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=24", "-t", 8,
             "-pix_fmt", "yuv420p", out]); return
    from google import genai
    from google.genai import types
    cl = genai.Client(api_key=ENV("GEMINI_API_KEY"))
    kw = {"model": ENV("VIDEO_MODEL", "veo-3.0-generate-001"), "prompt": prompt,
          "config": types.GenerateVideosConfig(aspect_ratio=ratio)}
    if img: kw["image"] = types.Image.from_file(location=str(img))
    op = cl.models.generate_videos(**kw)
    t0 = time.time()
    while not op.done:
        if time.time() - t0 > 600: raise RuntimeError("délai dépassé")
        time.sleep(10); op = cl.operations.get(op)
    v = op.response.generated_videos[0]
    cl.files.download(file=v.video); v.video.save(str(out))

def has_audio(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                        "stream=codec_type", "-of", "csv=p=0", str(p)], capture_output=True)
    return b"audio" in r.stdout

def norm(src, dst, sec, w, h):
    vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps=30,format=yuv420p"
    if has_audio(src):
        run(["ffmpeg", "-y", "-i", src, "-t", sec, "-vf", vf, "-c:v", "libx264", "-c:a", "aac",
             "-ar", 44100, "-ac", 2, dst])
    else:
        run(["ffmpeg", "-y", "-i", src, "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", sec,
             "-vf", vf, "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac", "-shortest", dst])

def assemble(folder, parts, logo, music, j, w, total):
    lst = folder / "list.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    joined, final = folder / "joined.mp4", folder / "final.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", 0, "-i", lst, "-c", "copy", joined])
    cmd, fc, idx = ["ffmpeg", "-y", "-i", joined], [], 1
    if logo:
        cmd += ["-i", logo]
        fc.append(f"[{idx}:v]scale={int(w * 0.14)}:-1[lg];[0:v][lg]overlay={POS.get(j.logo_pos, POS['top-right'])}[v]"); idx += 1
    if music:
        cmd += ["-stream_loop", -1, "-i", music]
        fc.append(f"[{idx}:a]volume=0.35[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=0[a]")
    if fc: cmd += ["-filter_complex", ";".join(fc)]
    cmd += ["-map", "[v]" if logo else "0:v", "-map", "[a]" if music else "0:a", "-t", total,
            "-c:v", "libx264", "-c:a", "aac", "-movflags", "+faststart", final]
    run(cmd)
    return final

def run_job(jid, j, folder, photos, music, logo, ref):
    def st(s, m=""):
        with db() as c: c.execute("UPDATE jobs SET status=?, msg=? WHERE id=?", (s, m, jid))
    try:
        st("running")
        w, h, base = RATIOS[j.format]
        segs = []
        for k, s in enumerate(j.scenes):          # clips de 8 s max, enchaînés
            rem, first = s.seconds, True
            while rem > 0:
                n = min(8, rem); segs.append((k, s.prompt, s.voice if first else "", n, first)); rem -= n; first = False
        parts, prev = [], None
        for i, (k, prompt, voice, n, first) in enumerate(segs):
            img = photos[k] if first and k < len(photos) else prev   # photo = 1re image de la scène
            raw, seg, last = folder / f"raw{i}.mp4", folder / f"seg{i}.mp4", folder / f"last{i}.png"
            gen_clip(build_prompt(prompt, voice, j), base, img, raw)
            run(["ffmpeg", "-y", "-sseof", "-0.2", "-i", raw, "-frames:v", 1, last]); prev = last
            norm(raw, seg, n, w, h); parts.append(seg)
            st("running", f"{i + 1}/{len(segs)}")
        final = assemble(folder, parts, logo, music, j, w, sum(s.seconds for s in j.scenes))
        with db() as c: c.execute("UPDATE jobs SET status='done', out=? WHERE id=?", (str(final), jid))
    except Exception as e:
        print("ERREUR job", jid, e)
        st("error", "Erreur de génération")
        if ref:
            with db() as c: c.execute("UPDATE pays SET used=0 WHERE ref=?", (ref,))   # clip payé rendu

def access(u, total):
    if is_owner(u): return None
    if u["sub_until"] > time.time(): return None
    p = price(total)
    with db() as c:
        if p == 0:
            n = c.execute("SELECT COUNT(*) FROM jobs WHERE uid=? AND ts>?", (u["id"], time.time() - 86400)).fetchone()[0]
            if n >= FREE_PER_DAY: raise HTTPException(429, "Limite gratuite du jour atteinte")
            return None
        for x in c.execute("SELECT ref, amount FROM pays WHERE uid=? AND kind='clip' AND status='paid' AND used=0 ORDER BY ts",
                           (u["id"],)).fetchall():
            if x["amount"] >= p: return x["ref"]
    raise HTTPException(402, "Paiement requis")

async def save(f, path, maxmb, kinds):
    if (f.content_type or "").split("/")[0] not in kinds: raise HTTPException(400, "Type de fichier refusé")
    data = await f.read(maxmb * 1048576 + 1)
    if len(data) > maxmb * 1048576: raise HTTPException(413, "Fichier trop gros")
    path.write_bytes(data); return path

@app.post("/jobs")
async def new_job(payload: str = Form(...), photos: List[UploadFile] = File(default=[]),
                  music: Optional[UploadFile] = File(None), logo: Optional[UploadFile] = File(None),
                  u=Depends(me)):
    try: j = Job(**json.loads(payload))
    except Exception: raise HTTPException(400, "Données invalides")
    if j.idea.strip():
        if not 10 <= j.seconds <= 60 or j.lang not in LANGS: raise HTTPException(400, "Durée invalide (10 à 60 s)")
        j.scenes = expand(j)
    if not 1 <= len(j.scenes) <= 15 or any(not 4 <= s.seconds <= 10 for s in j.scenes):
        raise HTTPException(400, "Scènes invalides (4 à 10 s chacune)")
    total = sum(s.seconds for s in j.scenes)
    if total > 60 or j.format not in RATIOS or j.lang not in LANGS: raise HTTPException(400, "Paramètres invalides")
    if (photos or music) and not j.rights: raise HTTPException(400, "Confirmez que vous avez les droits sur les photos et la musique")
    with db() as c:
        if c.execute("SELECT COUNT(*) FROM jobs WHERE uid=? AND status IN('queued','running')", (u["id"],)).fetchone()[0] >= 2:
            raise HTTPException(429, "Trop de générations en cours")
    ref = access(u, total)
    jid = uuid.uuid4().hex; folder = DATA / jid; folder.mkdir()
    ph = [await save(f, folder / f"photo{i}.jpg", 8, {"image"}) for i, f in enumerate(photos[:5])]
    mu = await save(music, folder / "music.bin", 25, {"audio"}) if music else None
    lg = await save(logo, folder / "logo.png", 3, {"image"}) if logo else None
    if not lg and Path("assets/logo.png").exists(): lg = Path("assets/logo.png")
    with db() as c:
        c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?)", (jid, u["id"], "queued", "", None, time.time()))
        if ref: c.execute("UPDATE pays SET used=1 WHERE ref=?", (ref,))
    threading.Thread(target=run_job, args=(jid, j, folder, ph, mu, lg, ref), daemon=True).start()
    return {"job": jid}

@app.get("/jobs/{jid}")
def job(jid: str, u=Depends(me)):
    with db() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=? AND uid=?", (jid, u["id"])).fetchone()
    if not r: raise HTTPException(404)
    d = {"status": r["status"], "msg": r["msg"]}
    if r["status"] == "done": d["url"] = f"/download/{jid}?t={tok(u['id'], 600, dl=jid)}"
    return d

@app.get("/download/{jid}")
def download(jid: str, t: str):
    try: p = jwt.decode(t, JWT_SECRET, ["HS256"])
    except Exception: raise HTTPException(403)
    if p.get("dl") != jid: raise HTTPException(403)
    with db() as c:
        r = c.execute("SELECT out FROM jobs WHERE id=? AND uid=? AND status='done'", (jid, p["sub"])).fetchone()
    if not r: raise HTTPException(404)
    return FileResponse(r["out"], media_type="video/mp4", filename="mkd-ai.mp4")


@app.delete("/me")
def delete_me(u=Depends(me)):
    with db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM jobs WHERE uid=?", (u["id"],)).fetchall()]
        c.execute("DELETE FROM jobs WHERE uid=?", (u["id"],)); c.execute("DELETE FROM users WHERE id=?", (u["id"],))
    for i in ids: shutil.rmtree(DATA / i, ignore_errors=True)
    return {"deleted": True}

def cleanup():   # supprime les fichiers après 7 jours (comme annoncé dans la politique de confidentialité)
    while True:
        cut = time.time() - 7 * 86400
        with db() as c:
            for r in c.execute("SELECT id FROM jobs WHERE ts<?", (cut,)).fetchall(): shutil.rmtree(DATA / r["id"], ignore_errors=True)
            c.execute("UPDATE jobs SET status='expired', out=NULL WHERE ts<? AND status='done'", (cut,))
        time.sleep(3600)
threading.Thread(target=cleanup, daemon=True).start()


with db() as c:
    c.execute("CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, uid TEXT, job TEXT, reason TEXT, ts REAL)")

class Report(BaseModel):
    job: str = ""
    reason: str

@app.post("/reports")
def report(b: Report, u=Depends(me)):
    limit("rep" + u["id"], 10, 3600)
    with db() as c:
        c.execute("INSERT INTO reports VALUES(?,?,?,?,?)", (uuid.uuid4().hex, u["id"], b.job[:64], b.reason[:500], time.time()))
    return {"ok": True}

@app.get("/admin/reports")          # réservé au propriétaire
def admin_reports(u=Depends(me)):
    if not is_owner(u): raise HTTPException(403)
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM reports ORDER BY ts DESC LIMIT 100").fetchall()]

@app.delete("/admin/jobs/{jid}")    # retire une vidéo signalée
def admin_remove(jid: str, u=Depends(me)):
    if not is_owner(u): raise HTTPException(403)
    with db() as c: c.execute("UPDATE jobs SET status='removed', out=NULL WHERE id=?", (jid,))
    shutil.rmtree(DATA / jid, ignore_errors=True)
    return {"removed": jid}


# ---- Pages du site (liste blanche : jamais server.py, .env ni la base de données) ----
WEB = {"/": "index.html", "/privacy.html": "privacy.html", "/manifest.webmanifest": "manifest.webmanifest",
       "/sw.js": "sw.js", "/icon-192.png": "icon-192.png", "/icon-512.png": "icon-512.png"}
MIME = {"manifest.webmanifest": "application/manifest+json", "sw.js": "application/javascript"}
def _page(name):
    def handler(): return FileResponse(name, media_type=MIME.get(name))
    return handler
for _p, _n in WEB.items():
    if Path(_n).exists(): app.add_api_route(_p, _page(_n), methods=["GET"], include_in_schema=False)
