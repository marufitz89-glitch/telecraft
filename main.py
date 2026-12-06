import os, re, json, time, html, hashlib
from functools import wraps
import requests
import firebase_admin
from firebase_admin import auth, credentials, firestore
from flask import Flask, request, jsonify, g
from flask_cors import CORS

app = Flask(__name__)
CORS(app, origins=os.getenv("ALLOWED_ORIGIN", "*"))

PUBLIC_URL = os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")
OR_KEY = os.getenv("OPENROUTER_API_KEY", "")
OR_MODELS = [m.strip() for m in (
    os.getenv("OPENROUTER_MODEL", "") + ",openrouter/free,meta-llama/llama-3.3-70b-instruct:free,"
    "google/gemma-3-27b-it:free,mistralai/mistral-small-3.1-24b-instruct:free"
).split(",") if m.strip()]
SYSTEM = (
    "You design Telegram bot commands. Reply with ONLY a JSON object that maps "
    "command names (starting with /) to the reply text the bot sends. "
    "Max 10 commands, always include /start. No markdown fences, no extra text."
)

# Service account JSON goes in the FIREBASE_SERVICE_ACCOUNT environment variable
firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])))
BOTS = firestore.client().collection("bots")


def bid(token, salt=""):
    return hashlib.sha256((token + salt).encode()).hexdigest()[:24]


def tg(token, method, **data):
    return requests.post(f"https://api.telegram.org/bot{token}/{method}", json=data, timeout=15).json()


def send(token, chat_id, text, frm, link=None):
    vals = {"first_name": frm.get("first_name", ""), "username": frm.get("username", ""), "id": str(frm.get("id", ""))}

    def fill(t, esc):
        for k, v in vals.items():
            t = t.replace("{" + k + "}", html.escape(v) if esc else v)
        return t

    extra = {"reply_markup": {"inline_keyboard": [[{"text": link["t"], "url": link["u"]}]]}} if link else {}
    r = tg(token, "sendMessage", chat_id=chat_id, text=fill(text, True), parse_mode="HTML", **extra)
    if not r.get("ok"):  # invalid HTML in the reply: send it as plain text
        r = tg(token, "sendMessage", chat_id=chat_id, text=fill(text, False), **extra)
    return bool(r.get("ok"))


def clean_links(links, cmds):
    out = {}
    for k, v in (links or {}).items():
        if k in cmds and isinstance(v, dict):
            t, u = str(v.get("t", "")).strip()[:60], str(v.get("u", "")).strip()[:500]
            if t and re.match(r"https?://", u, re.I):
                out[k] = {"t": t, "u": u}
    return out


def payload():
    d = request.get_json(silent=True) or {}
    cmds = clean(d.get("commands"))
    return cmds, clean_links(d.get("links"), cmds), str(d.get("fallback") or "")[:1000]


def err(text, code=400):
    return jsonify(ok=False, error=text), code


def clean(cmds):
    out = {}
    for k, v in (cmds or {}).items():
        k = str(k).strip().lower()
        if k and not k.startswith("/"):
            k = "/" + k
        if re.fullmatch(r"/[a-z0-9_]{1,32}", k) and str(v).strip():
            out[k] = str(v)[:4000]
        if len(out) >= 50:
            break
    return out


def authed(f):
    @wraps(f)
    def wrap(*a, **k):
        try:
            g.uid = auth.verify_id_token(request.headers.get("Authorization", "").split(" ", 1)[1])["uid"]
        except Exception:
            return err("Please sign in again", 401)
        return f(*a, **k)
    return wrap


def own():
    """Return (ref, data) for the bot in the request, only if it belongs to the signed-in user."""
    ref = BOTS.document(str((request.get_json(silent=True) or {}).get("id", "x")))
    snap = ref.get()
    if not snap.exists or snap.to_dict().get("uid") != g.uid:
        return None, None
    return ref, snap.to_dict()


@app.get("/")
@app.get("/health")
def health():
    return jsonify(ok=True)


@app.post("/api/bots")
@authed
def bots():
    rows = BOTS.where("uid", "==", g.uid).stream()
    return jsonify(ok=True, bots=[{"id": d.id, "name": d.to_dict().get("name", "")} for d in rows])


@app.post("/api/connect")
@authed
def connect():
    token = ((request.get_json(silent=True) or {}).get("token") or "").strip()
    if not re.fullmatch(r"\d{6,12}:[\w-]{30,50}", token):
        return err("Invalid token format")
    me = tg(token, "getMe")
    if not me.get("ok"):
        return err("Telegram rejected this token")
    i = bid(token)
    ref = BOTS.document(i)
    snap = ref.get()
    if snap.exists and snap.to_dict().get("uid") != g.uid:
        return err("This bot is already connected to another account")
    name = me["result"]["username"]
    if snap.exists:
        ref.update({"name": name})
        cmds = snap.to_dict().get("commands", {})
    else:
        cmds = {"/start": "Hello! I am your new bot."}
        ref.set({"uid": g.uid, "token": token, "name": name, "commands": cmds, "cmds": 0, "users": {}, "hours": {}})
    return jsonify(ok=True, id=i, name=name, commands=cmds)


@app.post("/api/open")
@authed
def open_bot():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    return jsonify(ok=True, id=ref.id, name=b.get("name", ""), commands=b.get("commands", {}),
                   links=b.get("links", {}), fallback=b.get("fallback", ""))


@app.post("/api/ai")
@authed
def ai():
    prompt = ((request.get_json(silent=True) or {}).get("prompt") or "").strip()[:1000]
    if not prompt:
        return err("Describe your bot first")
    if not OR_KEY:
        return err("AI is not configured on the server", 503)
    last = "unknown error"
    for model in OR_MODELS:
        try:
            r = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {OR_KEY}"},
                json={"model": model, "messages": [
                    {"role": "system", "content": SYSTEM},
                    {"role": "user", "content": prompt}]},
                timeout=45,
            )
            data = r.json()
            if "choices" not in data:
                e = data.get("error", {})
                last = f"{model}: {e.get('message', r.status_code) if isinstance(e, dict) else e}"
                print("OpenRouter error:", last, flush=True)
                if r.status_code == 401:
                    return err("OpenRouter rejected the API key (401). Check OPENROUTER_API_KEY.", 502)
                continue
            text = data["choices"][0]["message"]["content"] or ""
            cmds = clean(json.loads(re.search(r"\{.*\}", text, re.S).group(0)))
            if cmds:
                return jsonify(ok=True, commands=cmds)
            last = f"{model}: empty answer"
        except Exception as ex:
            last = f"{model}: {type(ex).__name__}"
            print("AI exception:", last, flush=True)
    return err("AI failed. Last error: " + last[:200], 502)


@app.post("/api/start")
@authed
def start():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    cmds, links, fb = payload()
    if not cmds:
        return err("Add at least one command")
    if not PUBLIC_URL:
        return err("PUBLIC_URL is not set on the server", 500)
    res = tg(b["token"], "setWebhook", url=f"{PUBLIC_URL}/hook/{ref.id}", secret_token=bid(b["token"], "s"))
    if not res.get("ok"):
        return err("Could not start the bot")
    ref.update({"commands": cmds, "links": links, "fallback": fb})
    return jsonify(ok=True)


@app.post("/api/save")
@authed
def save():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    cmds, links, fb = payload()
    if not cmds:
        return err("Add at least one command")
    ref.update({"commands": cmds, "links": links, "fallback": fb})
    return jsonify(ok=True)


@app.post("/api/delete")
@authed
def delete():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    tg(b["token"], "deleteWebhook")
    ref.delete()
    return jsonify(ok=True)


@app.post("/api/broadcast")
@authed
def broadcast():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()[:3000]
    if not text:
        return err("Write a message first")
    ids = [k[1:] for k in b.get("users", {})][:200]
    sent = 0
    for u in ids:
        if send(b["token"], int(u), text, {"id": u}):
            sent += 1
        time.sleep(0.05)
    return jsonify(ok=True, sent=sent, total=len(ids))


@app.post("/api/stop")
@authed
def stop():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    tg(b["token"], "deleteWebhook")
    return jsonify(ok=True)


@app.post("/api/stats")
@authed
def stats():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    now = int(time.time())
    cur = now // 3600
    hrs, users = b.get("hours", {}), b.get("users", {})
    info = tg(b["token"], "getWebhookInfo").get("result", {})
    return jsonify(
        ok=True,
        commands=b.get("cmds", 0),
        users=len(users),
        active=sum(1 for t in users.values() if now - t < 86400),
        series=[hrs.get(f"h{cur - 23 + k}", 0) for k in range(24)],
        live=bool(info.get("url")),
        days=[b.get("days", {}).get(f"d{now // 86400 - 6 + k}", 0) for k in range(7)],
        top=[{"c": "/" + k[2:], "n": v} for k, v in sorted(b.get("cmdn", {}).items(), key=lambda x: -x[1])[:5]],
    )


@app.post("/hook/<i>")
def hook(i):
    snap = BOTS.document(i).get()
    b = snap.to_dict() if snap.exists else None
    if not b or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != bid(b["token"], "s"):
        return "", 403
    msg = (request.get_json(silent=True) or {}).get("message") or {}
    text = (msg.get("text") or "").strip()
    if text and msg.get("chat"):
        frm = msg.get("from") or {}
        cmd = text.split()[0].split("@")[0].lower()
        cmds = b.get("commands") or {}
        reply = cmds.get(cmd)
        if reply is None and text.startswith("/"):
            reply = b.get("fallback") or None
        if reply:
            send(b["token"], msg["chat"]["id"], reply, frm, (b.get("links") or {}).get(cmd))
        uid = abs(int(frm.get("id") or msg["chat"]["id"]))
        now, n = int(time.time()), (1 if reply else 0)
        upd = {
            "cmds": firestore.Increment(n),
            f"users.u{uid}": now,
            f"hours.h{now // 3600}": firestore.Increment(n),
            f"days.d{now // 86400}": firestore.Increment(n),
        }
        if cmd in cmds:
            upd[f"cmdn.c_{cmd[1:]}"] = firestore.Increment(1)
        snap.reference.update(upd)
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
