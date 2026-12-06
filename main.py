import os, re, json, hashlib, threading
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

app = Flask(__name__)
CORS(app, origins=os.getenv("ALLOWED_ORIGIN", "*"))

DB = os.getenv("DB_PATH", "bots.json")
LOCK = threading.Lock()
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


def load():
    try:
        with open(DB) as f:
            return json.load(f)
    except Exception:
        return {}


def save(data):
    with open(DB, "w") as f:
        json.dump(data, f)


def bid(token, salt=""):
    return hashlib.sha256((token + salt).encode()).hexdigest()[:24]


def tg(token, method, **data):
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=data, timeout=15)
    return r.json()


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


def get_token():
    token = ((request.get_json(silent=True) or {}).get("token") or "").strip()
    return token if re.fullmatch(r"\d{6,12}:[\w-]{30,50}", token) else ""


@app.get("/")
@app.get("/health")
def health():
    return jsonify(ok=True)


@app.post("/api/connect")
def connect():
    token = get_token()
    if not token:
        return err("Invalid token format")
    me = tg(token, "getMe")
    if not me.get("ok"):
        return err("Telegram rejected this token")
    with LOCK:
        db = load()
        bot = db.setdefault(bid(token), {"token": token, "commands": {"/start": "Hello! I am your new bot."}})
        save(db)
    return jsonify(ok=True, bot=me["result"]["username"], commands=bot["commands"])


@app.post("/api/ai")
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
def start():
    token = get_token()
    if not token:
        return err("Invalid token format")
    cmds = clean((request.get_json(silent=True) or {}).get("commands"))
    if not cmds:
        return err("Add at least one command")
    i = bid(token)
    if not PUBLIC_URL:
        return err("PUBLIC_URL is not set on the server", 500)
    res = tg(token, "setWebhook", url=f"{PUBLIC_URL}/hook/{i}", secret_token=bid(token, "s"))
    if not res.get("ok"):
        return err("Could not start the bot")
    with LOCK:
        db = load()
        db[i] = {"token": token, "commands": cmds}
        save(db)
    return jsonify(ok=True)


@app.post("/api/stop")
def stop():
    token = get_token()
    if not token:
        return err("Invalid token format")
    tg(token, "deleteWebhook")
    return jsonify(ok=True)


@app.post("/hook/<i>")
def hook(i):
    bot = load().get(i)
    if not bot or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != bid(bot["token"], "s"):
        return "", 403
    msg = (request.get_json(silent=True) or {}).get("message") or {}
    text = (msg.get("text") or "").strip()
    if text and msg.get("chat"):
        cmd = text.split()[0].split("@")[0].lower()
        reply = bot["commands"].get(cmd)
        if reply:
            tg(bot["token"], "sendMessage", chat_id=msg["chat"]["id"], text=reply)
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
