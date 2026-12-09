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


def build_markup(link):
    if not link:
        return {}
    items = link if isinstance(link, list) else ([link] if isinstance(link, dict) else [])
    btns = []
    for b in items[:4]:
        if not isinstance(b, dict):
            continue
        t, u = str(b.get("t", "")).strip(), str(b.get("u", "")).strip()
        if not t or not u:
            continue
        if u.startswith("/"):
            btns.append({"text": t, "callback_data": u[:64]})
        elif re.match(r"https?://", u, re.I):
            btns.append({"text": t, "url": u})
    if not btns:
        return {}
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    return {"reply_markup": {"inline_keyboard": rows}}


def send(token, chat_id, text, frm, link=None, media=None, bot_name=""):
    vals = {
        "first_name": frm.get("first_name", ""),
        "username": frm.get("username", ""),
        "id": str(frm.get("id", "")),
        "bot_name": bot_name or "",
        "date": time.strftime("%Y-%m-%d"),
    }

    def fill(t, esc):
        for k, v in vals.items():
            t = t.replace("{" + k + "}", html.escape(v) if esc else v)
        return t

    extra = build_markup(link)
    txt_html = fill(text, True)
    txt_plain = fill(text, False)

    if media and re.match(r"https?://", str(media), re.I):
        if len(txt_html) <= 1024:
            r = tg(token, "sendPhoto", chat_id=chat_id, photo=media, caption=txt_html, parse_mode="HTML", **extra)
            if not r.get("ok") and len(txt_plain) <= 1024:
                r = tg(token, "sendPhoto", chat_id=chat_id, photo=media, caption=txt_plain, **extra)
            if r.get("ok"):
                return True
        else:
            tg(token, "sendPhoto", chat_id=chat_id, photo=media)

    r = tg(token, "sendMessage", chat_id=chat_id, text=txt_html, parse_mode="HTML", **extra)
    if not r.get("ok"):  # invalid HTML in the reply: send it as plain text
        r = tg(token, "sendMessage", chat_id=chat_id, text=txt_plain, **extra)
    return bool(r.get("ok"))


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


def _clean_btn(v):
    if not isinstance(v, dict):
        return None
    t = str(v.get("t", "")).strip()[:60]
    u = str(v.get("u", "")).strip()[:500]
    if not t:
        return None
    if u.startswith("/"):
        u = u.lower()
        if re.fullmatch(r"/[a-z0-9_]{1,32}", u):
            return {"t": t, "u": u}
    elif re.match(r"https?://", u, re.I):
        return {"t": t, "u": u}
    return None


def clean_links(links, cmds):
    out = {}
    for k, v in (links or {}).items():
        if k not in cmds:
            continue
        if isinstance(v, list):
            arr = [b for b in (_clean_btn(x) for x in v[:4]) if b]
            if arr:
                out[k] = arr
        else:
            b = _clean_btn(v)
            if b:
                out[k] = [b]
    return out


def clean_media(media, cmds):
    out = {}
    for k, v in (media or {}).items():
        if k in cmds:
            u = str(v or "").strip()[:500]
            if re.match(r"https?://", u, re.I):
                out[k] = u
    return out


def clean_keywords(kws):
    out = []
    for item in (kws or [])[:30]:
        if not isinstance(item, dict):
            continue
        k = str(item.get("k", "")).strip()[:80]
        r = str(item.get("r", "")).strip()[:4000]
        m = "exact" if item.get("m") == "exact" else "contains"
        if k and r:
            out.append({"k": k, "r": r, "m": m})
    return out


def clean_cmd_desc(desc, cmds):
    out = {}
    for k, v in (desc or {}).items():
        if k in cmds:
            s = re.sub(r"[\r\n]+", " ", str(v or "")).strip()[:120]
            if s:
                out[k] = s
    return out


def clean_settings(s):
    s = s if isinstance(s, dict) else {}
    return {
        "fallback_all": bool(s.get("fallback_all")),
        "auto_menu": bool(s.get("auto_menu")),
    }


def payload():
    d = request.get_json(silent=True) or {}
    cmds = clean(d.get("commands"))
    return (
        cmds,
        clean_links(d.get("links"), cmds),
        str(d.get("fallback") or "")[:1000],
        clean_keywords(d.get("keywords")),
        clean_media(d.get("media"), cmds),
        clean_cmd_desc(d.get("cmd_desc"), cmds),
        clean_settings(d.get("settings")),
    )


def sync_tg_menu(token, cmds, desc=None):
    menu = []
    for k, v in list(cmds.items())[:100]:
        c = k.lstrip("/")
        d = (desc or {}).get(k) or re.sub(r"<[^>]+>", "", v).replace("\n", " ").strip()[:60]
        if len(d) < 3:
            d = f"Run {k}"
        menu.append({"command": c, "description": d[:256]})
    return tg(token, "setMyCommands", commands=menu)


def err(text, code=400):
    return jsonify(ok=False, error=text), code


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


def bot_view(bid_str, b):
    return {
        "ok": True,
        "id": bid_str,
        "name": b.get("name", ""),
        "commands": b.get("commands", {}),
        "links": b.get("links", {}),
        "fallback": b.get("fallback", ""),
        "keywords": b.get("keywords", []),
        "media": b.get("media", {}),
        "cmd_desc": b.get("cmd_desc", {}),
        "settings": b.get("settings", {"fallback_all": False, "auto_menu": False}),
    }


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
        b = snap.to_dict()
        b["name"] = name
    else:
        b = {
            "uid": g.uid,
            "token": token,
            "name": name,
            "commands": {"/start": "Hello {first_name}! I am your new bot."},
            "links": {},
            "fallback": "",
            "keywords": [],
            "media": {},
            "cmd_desc": {},
            "settings": {"fallback_all": False, "auto_menu": False},
            "cmds": 0,
            "users": {},
            "hours": {},
        }
        ref.set(b)
    return jsonify(bot_view(i, b))


@app.post("/api/open")
@authed
def open_bot():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    return jsonify(bot_view(ref.id, b))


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
    cmds, links, fb, kws, media, desc, settings = payload()
    if not cmds:
        return err("Add at least one command")
    if not PUBLIC_URL:
        return err("PUBLIC_URL is not set on the server", 500)
    res = tg(b["token"], "setWebhook", url=f"{PUBLIC_URL}/hook/{ref.id}", secret_token=bid(b["token"], "s"))
    if not res.get("ok"):
        return err("Could not start the bot")
    if settings.get("auto_menu"):
        sync_tg_menu(b["token"], cmds, desc)
    ref.update({
        "commands": cmds,
        "links": links,
        "fallback": fb,
        "keywords": kws,
        "media": media,
        "cmd_desc": desc,
        "settings": settings,
    })
    return jsonify(ok=True)


@app.post("/api/save")
@authed
def save():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    cmds, links, fb, kws, media, desc, settings = payload()
    if not cmds:
        return err("Add at least one command")
    ref.update({
        "commands": cmds,
        "links": links,
        "fallback": fb,
        "keywords": kws,
        "media": media,
        "cmd_desc": desc,
        "settings": settings,
    })
    if settings.get("auto_menu"):
        sync_tg_menu(b["token"], cmds, desc)
    return jsonify(ok=True)


@app.post("/api/setmenu")
@authed
def set_menu():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    d = request.get_json(silent=True) or {}
    cmds = clean(d.get("commands")) or b.get("commands", {})
    if not cmds:
        return err("Add at least one command")
    desc = clean_cmd_desc(d.get("cmd_desc"), cmds) or b.get("cmd_desc", {})
    res = sync_tg_menu(b["token"], cmds, desc)
    if not res.get("ok"):
        return err(res.get("description") or "Telegram could not update the menu")
    ref.update({"cmd_desc": desc})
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
    d = request.get_json(silent=True) or {}
    text = str(d.get("text", "")).strip()[:3000]
    if not text:
        return err("Write a message first")
    btn = _clean_btn(d.get("button"))
    media = str(d.get("media") or "").strip()[:500]
    if media and not re.match(r"https?://", media, re.I):
        media = ""
    ids = [k[1:] for k in b.get("users", {})][:200]
    sent = 0
    for u in ids:
        if send(b["token"], int(u), text, {"id": u}, btn, media, b.get("name", "")):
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


@app.post("/api/reset_stats")
@authed
def reset_stats():
    ref, b = own()
    if not b:
        return err("Bot not found", 404)
    d = request.get_json(silent=True) or {}
    upd = {"cmds": 0, "hours": {}, "days": {}, "cmdn": {}}
    if d.get("clear_users"):
        upd["users"] = {}
    ref.update(upd)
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
        webhook_error=info.get("last_error_message", ""),
        pending=info.get("pending_update_count", 0),
    )


def record_hit(ref, uid, cmd=None, answered=False):
    now = int(time.time())
    n = 1 if answered else 0
    upd = {
        "cmds": firestore.Increment(n),
        f"users.u{uid}": now,
        f"hours.h{now // 3600}": firestore.Increment(n),
        f"days.d{now // 86400}": firestore.Increment(n),
    }
    if cmd:
        upd[f"cmdn.c_{cmd[1:]}"] = firestore.Increment(1)
    ref.update(upd)


@app.post("/hook/<i>")
def hook(i):
    snap = BOTS.document(i).get()
    b = snap.to_dict() if snap.exists else None
    if not b or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != bid(b["token"], "s"):
        return "", 403
    upd = request.get_json(silent=True) or {}
    cmds = b.get("commands") or {}
    links = b.get("links") or {}
    media = b.get("media") or {}
    bot_name = b.get("name", "")

    cq = upd.get("callback_query")
    if cq and cq.get("message"):
        tg(b["token"], "answerCallbackQuery", callback_query_id=cq["id"])
        frm = cq.get("from") or {}
        cmd = (cq.get("data") or "").strip().split()[0].lower()
        reply = cmds.get(cmd)
        if reply:
            send(b["token"], cq["message"]["chat"]["id"], reply, frm, links.get(cmd), media.get(cmd), bot_name)
        uid = abs(int(frm.get("id") or cq["message"]["chat"]["id"]))
        record_hit(snap.reference, uid, cmd if cmd in cmds else None, bool(reply))
        return "ok"

    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    if text and msg.get("chat"):
        frm = msg.get("from") or {}
        cmd = text.split()[0].split("@")[0].lower()
        reply = cmds.get(cmd)
        matched_cmd = cmd if reply else None

        if reply is None and not text.startswith("/"):
            low = text.lower()
            for kw in (b.get("keywords") or []):
                pat = str(kw.get("k", "")).lower()
                if not pat:
                    continue
                if (kw.get("m") == "exact" and low == pat) or (kw.get("m") != "exact" and pat in low):
                    reply = kw.get("r")
                    break

        if reply is None and (text.startswith("/") or (b.get("settings") or {}).get("fallback_all")):
            reply = b.get("fallback") or None

        if reply:
            send(b["token"], msg["chat"]["id"], reply, frm, links.get(matched_cmd), media.get(matched_cmd), bot_name)
        uid = abs(int(frm.get("id") or msg["chat"]["id"]))
        record_hit(snap.reference, uid, matched_cmd, bool(reply))
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
