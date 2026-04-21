import os
import sys
import json
import time
import sqlite3
import threading
import webbrowser
import smtplib
import secrets
import bcrypt
from urllib.parse import urlparse
from flask import Flask, render_template, request, session, redirect, url_for, Response, stream_with_context
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types

load_dotenv()

# Load bundled config (used when .env not present, e.g. in .exe distribution)
try:
    import bundled_config as _bc
except ImportError:
    _bc = None


def _cfg(env_keys, bundled_attr, default=""):
    """Get value from env vars first, fall back to bundled_config, then default."""
    if isinstance(env_keys, str):
        env_keys = [env_keys]
    for k in env_keys:
        v = os.environ.get(k)
        if v:
            return v
    if _bc is not None:
        v = getattr(_bc, bundled_attr, "")
        if v and not str(v).startswith("AIzaSy_PASTE"):  # ignore placeholder
            return v
    return default


app = Flask(__name__)
app.secret_key = _cfg(["SESSION_SECRET", "SECRET_KEY"], "BUNDLED_SESSION_SECRET", "fallback-secret-change-this")

# Resolve writable base dir (handles PyInstaller .exe case)
def get_base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

BASE_DIR = get_base_dir()
DB_PATH = os.environ.get("DB_PATH") or os.path.join(BASE_DIR, "noobxmod.db")
DATABASE_URL = _cfg("DATABASE_URL", "BUNDLED_DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

if USE_POSTGRES:
    import ssl as _ssl
    from urllib.parse import parse_qs
    import pg8000.dbapi
    pg8000.dbapi.paramstyle = "qmark"
    _pg_url = urlparse(DATABASE_URL)
    _pg_query = parse_qs(_pg_url.query or "")
    _sslmode = (_pg_query.get("sslmode", [""])[0]).lower()
    # Use SSL for cloud DBs (Neon etc.); skip for local Postgres
    if _sslmode in ("disable", ""):
        _pg_ssl_ctx = None
    else:
        _pg_ssl_ctx = _ssl.create_default_context()
        if _sslmode in ("require", "allow", "prefer"):
            _pg_ssl_ctx.check_hostname = False
            _pg_ssl_ctx.verify_mode = _ssl.CERT_NONE
    # Auto-enable SSL for known cloud hosts even if sslmode missing
    _host = (_pg_url.hostname or "").lower()
    if _pg_ssl_ctx is None and any(s in _host for s in ("neon.tech", "supabase", "render.com", "amazonaws.com", "azure")):
        _pg_ssl_ctx = _ssl.create_default_context()
        _pg_ssl_ctx.check_hostname = False
        _pg_ssl_ctx.verify_mode = _ssl.CERT_NONE

EMAIL_ADDRESS = _cfg("EMAIL_ADDRESS", "BUNDLED_EMAIL_ADDRESS", "").strip()
EMAIL_APP_PASSWORD = _cfg("EMAIL_APP_PASSWORD", "BUNDLED_EMAIL_APP_PASSWORD", "").replace(" ", "").strip()
ADMIN_EMAIL = _cfg("ADMIN_EMAIL", "BUNDLED_ADMIN_EMAIL", EMAIL_ADDRESS)

GEMINI_API_KEY = _cfg(["AI_INTEGRATIONS_GEMINI_API_KEY", "GEMINI_API_KEY"], "BUNDLED_GEMINI_API_KEY")
GEMINI_BASE_URL = os.environ.get("AI_INTEGRATIONS_GEMINI_BASE_URL")

# Ollama (LOCAL, FREE, UNLIMITED) — install: https://ollama.com  then: ollama pull llama3.2
OLLAMA_URL = (os.environ.get("OLLAMA_URL") or "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = _cfg("OLLAMA_MODEL", "BUNDLED_OLLAMA_MODEL", "").strip()

PORT = int(os.environ.get("PORT", 5000))


def is_ollama_available():
    """Check if Ollama is running and model env var is set."""
    if not OLLAMA_MODEL:
        return False
    try:
        import urllib.request
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ollama_stream(message, history, system_prompt):
    """Stream response from local Ollama. Yields plain text chunks."""
    import urllib.request
    msgs = [{"role": "system", "content": system_prompt}]
    for h in history[-20:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": message})
    payload = json.dumps({"model": OLLAMA_MODEL, "messages": msgs, "stream": True}).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        for raw in resp:
            line = raw.decode("utf-8", errors="ignore").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            chunk = (obj.get("message") or {}).get("content", "")
            if chunk:
                yield chunk
            if obj.get("done"):
                break


def get_gemini_client():
    if not GEMINI_API_KEY:
        return None
    http_options = None
    if GEMINI_BASE_URL:
        http_options = genai_types.HttpOptions(api_version="", base_url=GEMINI_BASE_URL)
    return genai.Client(api_key=GEMINI_API_KEY, http_options=http_options)


# ─── DATABASE (Auto: Postgres if DATABASE_URL set, else SQLite) ──────────────

class _DictCursor:
    """Wraps pg8000 cursor to return dict rows (matches sqlite3.Row API)."""
    def __init__(self, cur):
        self._cur = cur
    def execute(self, sql, params=()):
        return self._cur.execute(sql, params)
    def _cols(self):
        return [d[0] for d in (self._cur.description or [])]
    def fetchone(self):
        row = self._cur.fetchone()
        return None if row is None else dict(zip(self._cols(), row))
    def fetchall(self):
        return [dict(zip(self._cols(), r)) for r in self._cur.fetchall()]
    @property
    def lastrowid(self):
        return getattr(self._cur, "lastrowid", None)
    def close(self):
        return self._cur.close()


class _DictConn:
    def __init__(self, conn):
        self._conn = conn
    def cursor(self):
        return _DictCursor(self._conn.cursor())
    def commit(self):
        return self._conn.commit()
    def rollback(self):
        return self._conn.rollback()
    def close(self):
        return self._conn.close()
    def execute(self, *a, **k):
        return self._conn.cursor().execute(*a, **k)


def get_db():
    if USE_POSTGRES:
        raw = pg8000.dbapi.connect(
            host=_pg_url.hostname,
            port=_pg_url.port or 5432,
            user=_pg_url.username,
            password=_pg_url.password,
            database=(_pg_url.path or "/").lstrip("/"),
            ssl_context=_pg_ssl_ctx,
        )
        return _DictConn(raw)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    try:
        conn = get_db()
        cur = conn.cursor()
        if USE_POSTGRES:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username VARCHAR(100) UNIQUE NOT NULL,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    status VARCHAR(20) DEFAULT 'pending'
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS approval_tokens (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                    token VARCHAR(255) UNIQUE NOT NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    status TEXT DEFAULT 'pending'
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS approval_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                    token TEXT UNIQUE NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
        conn.commit()
        cur.close()
        conn.close()
        kind = "PostgreSQL (Neon/Replit)" if USE_POSTGRES else f"SQLite ({DB_PATH})"
        print(f"✓ Database ready: {kind}")
    except Exception as e:
        print(f"✗ Database error: {e}")


# ─── EMAIL ───────────────────────────────────────────────────────────────────

def send_email(to, subject, html_body):
    if not EMAIL_ADDRESS or not EMAIL_APP_PASSWORD:
        print(f"⚠  Email not configured. Would have sent to {to}: {subject}")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = EMAIL_ADDRESS
        msg["To"] = to
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(EMAIL_ADDRESS, EMAIL_APP_PASSWORD)
            server.sendmail(EMAIL_ADDRESS, to, msg.as_string())
        return True
    except Exception as e:
        print(f"✗ Email error: {e}")
        return False


def get_base_url():
    return request.host_url.rstrip("/")


def send_approval_request(user_id, username, email, token):
    base = get_base_url()
    approve_url = f"{base}/approve/{token}"
    reject_url = f"{base}/reject/{token}"
    html = f"""
    <div style="font-family:monospace;background:#0a0a0a;color:#e0e0e0;padding:2rem;border-radius:8px;">
      <h2 style="color:#ff0033;letter-spacing:0.15em;">NOOB X MOD — ACCESS REQUEST</h2>
      <p style="margin:1rem 0;">New access request received:</p>
      <table style="border-collapse:collapse;width:100%;max-width:400px;">
        <tr><td style="color:#888;padding:0.4rem 0;">USERNAME:</td><td style="color:#fff;padding:0.4rem 0;">{username}</td></tr>
        <tr><td style="color:#888;padding:0.4rem 0;">EMAIL:</td><td style="color:#fff;padding:0.4rem 0;">{email}</td></tr>
        <tr><td style="color:#888;padding:0.4rem 0;">USER ID:</td><td style="color:#fff;padding:0.4rem 0;">#{user_id}</td></tr>
      </table>
      <div style="margin-top:2rem;">
        <a href="{approve_url}" style="background:#00cc44;color:#fff;text-decoration:none;padding:0.7rem 1.5rem;border-radius:4px;font-size:0.9rem;letter-spacing:0.1em;display:inline-block;">✓ APPROVE ACCESS</a>
        &nbsp;&nbsp;
        <a href="{reject_url}" style="background:#ff0033;color:#fff;text-decoration:none;padding:0.7rem 1.5rem;border-radius:4px;font-size:0.9rem;letter-spacing:0.1em;display:inline-block;">✗ REJECT REQUEST</a>
      </div>
      <p style="margin-top:2rem;color:#555;font-size:0.75rem;">NOOB X MOD Admin Panel</p>
    </div>
    """
    send_email(ADMIN_EMAIL, f"[NOOB X MOD] Access Request from {username}", html)


def send_approved_notification(email, username):
    html = f"""
    <div style="font-family:monospace;background:#0a0a0a;color:#e0e0e0;padding:2rem;border-radius:8px;">
      <h2 style="color:#00ff41;letter-spacing:0.15em;">ACCESS GRANTED</h2>
      <p style="margin:1rem 0;">Hello <strong style="color:#ff0033;">{username}</strong>,</p>
      <p>Your access to <strong>NOOB X MOD</strong> has been approved by the admin.</p>
      <a href="{get_base_url()}/login" style="display:inline-block;margin-top:1.5rem;background:#ff0033;color:#fff;text-decoration:none;padding:0.7rem 1.5rem;border-radius:4px;font-size:0.9rem;letter-spacing:0.1em;">LOGIN NOW →</a>
      <p style="margin-top:2rem;color:#555;font-size:0.75rem;">NOOB X MOD System</p>
    </div>
    """
    send_email(email, "[NOOB X MOD] Your Access Has Been Approved!", html)


def send_rejected_notification(email, username):
    html = f"""
    <div style="font-family:monospace;background:#0a0a0a;color:#e0e0e0;padding:2rem;border-radius:8px;">
      <h2 style="color:#ff0033;letter-spacing:0.15em;">ACCESS DENIED</h2>
      <p style="margin:1rem 0;">Hello <strong>{username}</strong>,</p>
      <p>Your access request to <strong>NOOB X MOD</strong> has been rejected by the admin.</p>
      <p style="margin-top:2rem;color:#555;font-size:0.75rem;">NOOB X MOD System</p>
    </div>
    """
    send_email(email, "[NOOB X MOD] Access Request Update", html)


# ─── ROUTES ──────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    error = None
    info = request.args.get("info")

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not email or not password:
            error = "All fields are required."
        else:
            try:
                conn = get_db()
                cur = conn.cursor()
                cur.execute("SELECT * FROM users WHERE email = ?", (email,))
                user = cur.fetchone()
                cur.close()
                conn.close()

                if not user:
                    error = "Invalid email or password."
                elif user["status"] == "pending":
                    error = "Your account is pending admin approval. Please wait."
                elif user["status"] == "rejected":
                    error = "Your access request was rejected."
                elif not bcrypt.checkpw(password.encode(), user["password_hash"].encode()):
                    error = "Invalid email or password."
                else:
                    session["user_id"] = user["id"]
                    session["username"] = user["username"]
                    session["email"] = user["email"]
                    return redirect(url_for("dashboard"))
            except Exception as e:
                error = f"Database error: {str(e)}"

    return render_template("login.html", error=error, info=info)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    error = None
    submitted = False

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not username or not email or not password:
            error = "All fields are required."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        else:
            conn = None
            try:
                conn = get_db()
                cur = conn.cursor()

                cur.execute("SELECT id FROM users WHERE email = ? OR username = ?", (email, username))
                existing = cur.fetchone()

                if existing:
                    error = "Username or email already taken."
                else:
                    pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
                    cur.execute(
                        "INSERT INTO users (username, email, password_hash, status) VALUES (?, ?, ?, 'pending') RETURNING id",
                        (username, email, pw_hash)
                    )
                    user_id = cur.fetchone()["id"]

                    token = secrets.token_urlsafe(32)
                    cur.execute(
                        "INSERT INTO approval_tokens (user_id, token) VALUES (?, ?)",
                        (user_id, token)
                    )
                    conn.commit()
                    cur.close()
                    conn.close()
                    conn = None

                    send_approval_request(user_id, username, email, token)
                    submitted = True

            except Exception as e:
                error = f"Error: {str(e)}"
                if conn:
                    try:
                        conn.rollback()
                        conn.close()
                    except Exception:
                        pass

    return render_template("signup.html", error=error, submitted=submitted)


@app.route("/approve/<token>")
def approve(token):
    try:
        conn = get_db()
        cur = conn.cursor()

        cur.execute("""
            SELECT u.id, u.username, u.email
            FROM approval_tokens at
            JOIN users u ON u.id = at.user_id
            WHERE at.token = ?
        """, (token,))
        row = cur.fetchone()

        if not row:
            cur.close(); conn.close()
            return _simple_page("INVALID_TOKEN", "This approval link is invalid or already used.", "#ff0033")

        cur.execute("UPDATE users SET status = 'approved' WHERE id = ?", (row["id"],))
        cur.execute("DELETE FROM approval_tokens WHERE token = ?", (token,))
        conn.commit()
        cur.close()
        conn.close()

        send_approved_notification(row["email"], row["username"])
        return _simple_page("ACCESS_GRANTED", f"User <strong>{row['username']}</strong> has been approved. They can now login.", "#00ff41")

    except Exception as e:
        return f"<h2>Error: {e}</h2>", 500


@app.route("/reject/<token>")
def reject(token):
    try:
        conn = get_db()
        cur = conn.cursor()

        cur.execute("""
            SELECT u.id, u.username, u.email
            FROM approval_tokens at
            JOIN users u ON u.id = at.user_id
            WHERE at.token = ?
        """, (token,))
        row = cur.fetchone()

        if not row:
            cur.close(); conn.close()
            return _simple_page("INVALID_TOKEN", "This link is invalid or already used.", "#ff0033")

        cur.execute("UPDATE users SET status = 'rejected' WHERE id = ?", (row["id"],))
        cur.execute("DELETE FROM approval_tokens WHERE token = ?", (token,))
        conn.commit()
        cur.close()
        conn.close()

        send_rejected_notification(row["email"], row["username"])
        return _simple_page("REQUEST_REJECTED", f"User <strong>{row['username']}</strong> has been rejected.", "#ff0033")

    except Exception as e:
        return f"<h2>Error: {e}</h2>", 500


@app.route("/dashboard")
def dashboard():
    if "user_id" not in session:
        return redirect(url_for("login"))
    return render_template("dashboard.html",
        user_id=session["user_id"],
        username=session["username"],
        email=session["email"]
    )


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/chat", methods=["POST"])
def chat():
    if "user_id" not in session:
        return {"error": "Unauthorized"}, 401

    data = request.get_json()
    message = data.get("message", "").strip()
    history = data.get("history", [])

    if not message:
        return {"error": "Message is required"}, 400

    system_prompt = (
        "You are NOOB X MOD, an AI assistant. Be helpful, clear, and concise. "
        "Answer questions directly and simply. Do not use dramatic language, roleplay, or cyberpunk-style speech. "
        "Just give straightforward, useful answers."
    )

    # ─── PROVIDER 1: OLLAMA (local, free, unlimited) ────────────────────
    use_ollama = is_ollama_available()
    if use_ollama:
        def generate_ollama():
            try:
                for chunk in ollama_stream(message, history, system_prompt):
                    yield f"data: {json.dumps({'content': chunk})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
            except Exception as e:
                err = str(e)[:200]
                print(f"Ollama error: {err}")
                yield f"data: {json.dumps({'error': f'Ollama error: {err}. Is ollama running? Try: ollama serve'})}\n\n"
        return Response(stream_with_context(generate_ollama()), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    # ─── PROVIDER 2: GEMINI (cloud, free tier) ──────────────────────────
    gemini_client = get_gemini_client()
    if not gemini_client:
        return {"error": "No AI configured. Set OLLAMA_MODEL (local) or GEMINI_API_KEY (cloud) in .env"}, 500

    contents = []
    for h in history[-20:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            role = "model" if h["role"] == "assistant" else "user"
            contents.append(genai_types.Content(role=role, parts=[genai_types.Part(text=h["content"])]))
    contents.append(genai_types.Content(role="user", parts=[genai_types.Part(text=message)]))

    def generate():
        # Lite models first — much higher free-tier rate limits
        models_to_try = ["gemini-2.5-flash-lite", "gemini-2.0-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash"]
        last_err = None
        for attempt, model_name in enumerate(models_to_try):
            try:
                stream = gemini_client.models.generate_content_stream(
                    model=model_name,
                    contents=contents,
                    config=genai_types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        max_output_tokens=8192,
                    ),
                )
                has_content = False
                for chunk in stream:
                    if chunk.text:
                        has_content = True
                        yield f"data: {json.dumps({'content': chunk.text})}\n\n"
                if not has_content:
                    yield f"data: {json.dumps({'content': 'No response. Please try again.'})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
                return
            except Exception as e:
                err = str(e)
                last_err = err
                print(f"Chat error (model={model_name}): {err[:200]}")
                is_rate_limit = "429" in err or "RESOURCE_EXHAUSTED" in err or "quota" in err.lower()
                is_not_found = "404" in err or "not found" in err.lower() or "not supported" in err.lower()
                # Switch to next model immediately (each model has its own quota bucket)
                if (is_rate_limit or is_not_found) and attempt < len(models_to_try) - 1:
                    continue
                # All models exhausted — show friendly error
                if is_rate_limit:
                    friendly = "All models rate-limited. Please wait 30-60 seconds and try again."
                elif "API_KEY" in err or "api key" in err.lower() or "invalid" in err.lower():
                    friendly = "Invalid Gemini API key. Please check your .env file."
                else:
                    friendly = "AI error: " + err[:150]
                yield f"data: {json.dumps({'error': friendly})}\n\n"
                return

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


# ─── HELPERS ─────────────────────────────────────────────────────────────────

def _simple_page(title, message, color):
    return f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>NOOB X MOD</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body><div class="container"><div class="logo">
<h1><span class="noob">NOOB</span><span class="x">X</span><span class="mod">MOD</span></h1></div>
<div class="card glow-border">
<h2 style="color:{color};">&gt;_ {title}</h2>
<p style="margin-top:1rem;color:#e0e0e0;">{message}</p>
<div class="link-row" style="margin-top:1.5rem;"><a href="/login">← BACK TO LOGIN</a></div>
</div></div></body></html>"""


# ─── START ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    url = f"http://127.0.0.1:{PORT}"
    print(f"\n{'='*50}")
    print(f"  NOOB X MOD — Python Server")
    print(f"  Local:   {url}")
    print(f"  Network: http://0.0.0.0:{PORT}")
    print(f"  DB:      {DB_PATH}")
    print(f"{'='*50}\n")
    is_frozen = getattr(sys, 'frozen', False)
    if is_frozen:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)
