#!/usr/bin/env python3
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, send_file, abort
import sqlite3
import random
from datetime import datetime, timezone, date
import os
import requests
import traceback
import re
from functools import wraps
from time import time
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import tempfile
import secrets
from markupsafe import Markup


try:
    from PyPDF2 import PdfReader
except Exception:
    PdfReader = None


app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "super-secret-key")
DB = os.environ.get("MHC_DB", "mhc.db")
ADMIN_MAX_UPLOAD_MB = int(os.environ.get("ADMIN_MAX_UPLOAD_MB", "250"))
USER_MAX_UPLOAD_MB = int(os.environ.get("USER_MAX_UPLOAD_MB", "5"))
ADMIN_MAX_UPLOAD_BYTES = ADMIN_MAX_UPLOAD_MB * 1024 * 1024
USER_MAX_UPLOAD_BYTES = USER_MAX_UPLOAD_MB * 1024 * 1024
UPLOAD_FOLDER = os.path.join(app.root_path, "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = ADMIN_MAX_UPLOAD_BYTES
ALLOWED_EXTENSIONS = {"pdf"}
RATE_LIMIT_WINDOW = 10
RATE_LIMIT_MAX = 6


@app.before_request
def ensure_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
        session.modified = True


@app.context_processor
def inject_csrf_token():
    def csrf_token():
        token = session.get("csrf_token", "")
        return Markup(f'<input type="hidden" name="csrf_token" value="{token}">')
    return {"csrf_token": csrf_token}


def validate_csrf_from_form():
    form_token = request.form.get("csrf_token") or ""
    session_token = session.get("csrf_token") or ""
    try:
        return secrets.compare_digest(form_token, session_token)
    except Exception:
        return False


def require_csrf(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if request.method == "POST":
            if not validate_csrf_from_form():
                flash("Invalid CSRF token.", "danger")
                return redirect(request.referrer or url_for("index"))
        return f(*args, **kwargs)
    return wrapped


def get_db():
    conn = sqlite3.connect(DB, detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_tables_and_migrations():
    conn = get_db()
    cur = conn.cursor()
    # base tables
    cur.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, password TEXT, role TEXT DEFAULT 'user')")
    cur.execute("CREATE TABLE IF NOT EXISTS moods (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, mood_text TEXT, mood_label TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, mood_score INTEGER, mood_text TEXT, entry TEXT)")
    cur.execute("CREATE TABLE IF NOT EXISTS resources (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, description TEXT, url TEXT, kind TEXT, file_path TEXT, exercises TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    cur.execute("CREATE TABLE IF NOT EXISTS thoughts (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, text TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    # chat history: make sure columns exist even on old DB
    cur.execute("CREATE TABLE IF NOT EXISTS chat_history (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, sender TEXT)")
    conn.commit()
    try:
        cur.execute("PRAGMA table_info(chat_history)")
        cols = [c[1] for c in cur.fetchall()]
        if "text" not in cols:
            cur.execute("ALTER TABLE chat_history ADD COLUMN text TEXT")
            conn.commit()
        if "created_at" not in cols:
            cur.execute("ALTER TABLE chat_history ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
            conn.commit()
    except Exception:
        pass
    # migrations for other tables
    try:
        cur.execute("PRAGMA table_info(journal)")
        cols = [c[1] for c in cur.fetchall()]
        if "user_id" not in cols:
            cur.execute("ALTER TABLE journal ADD COLUMN user_id INTEGER")
            conn.commit()
    except Exception:
        pass
    try:
        cur.execute("PRAGMA table_info(moods)")
        cols = [c[1] for c in cur.fetchall()]
        if "user_id" not in cols:
            cur.execute("ALTER TABLE moods ADD COLUMN user_id INTEGER")
            conn.commit()
    except Exception:
        pass
    try:
        cur.execute("PRAGMA table_info(resources)")
        cols = [c[1] for c in cur.fetchall()]
        if "file_path" not in cols:
            cur.execute("ALTER TABLE resources ADD COLUMN file_path TEXT")
            conn.commit()
        if "exercises" not in cols:
            cur.execute("ALTER TABLE resources ADD COLUMN exercises TEXT")
            conn.commit()
    except Exception:
        pass
    try:
        cur.execute("SELECT id FROM users WHERE username='admin'")
        if not cur.fetchone():
            cur.execute("INSERT INTO users (username, password, role) VALUES (?, ?, ?)", ("admin", generate_password_hash("admin123"), "admin"))
            conn.commit()
    except Exception:
        pass
    conn.close()


ensure_tables_and_migrations()


def nl2br(x):
    return "" if not x else x.replace("\n", "<br>")


app.jinja_env.filters["nl2br"] = nl2br


def now_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def shorten(text, max_sentences=8, max_chars=900):
    if not text:
        return ""
    clean = re.sub(r"\s+", " ", text).strip()
    sentences = re.split(r"(?<=[.!?])\s+", clean)
    short = " ".join(sentences[:max_sentences])
    if len(short) > max_chars:
        short = short[:max_chars].rsplit(" ", 1)[0] + "..."
    return short


def current_user_id():
    return session.get("user_id")


EMOTION_KEYWORDS = {
    "sad": "sadness",
    "depressed": "sadness",
    "cry": "sadness",
    "anxious": "anxiety",
    "panic": "anxiety",
    "worried": "anxiety",
    "lonely": "loneliness",
    "alone": "loneliness",
    "angry": "anger",
    "frustrated": "anger",
    "tired": "tiredness",
    "exhausted": "tiredness",
    "happy": "happiness",
    "good": "happiness",
    "joy": "happiness"
}


FALLBACK_THERAPY = {
    "sadness": [
        "It really sounds heavy to carry all of this. What feels most painful right now?",
        "Your sadness makes sense. Tell me one small piece of it."
    ],
    "anxiety": [
        "Your nervous system sounds on high alert. Want to walk through one worry at a time?",
        "Feeling anxious can be exhausting. What's your mind circling the most?"
    ],
    "anger": [
        "That anger is a valid signal. What part of this situation feels wrong?",
        "It makes sense to feel upset when things feel unfair. Share what crossed the line."
    ],
    "loneliness": [
        "Feeling alone can hurt deeply. What have your days been like lately?",
        "Sometimes loneliness is loud even around people. When did you last feel understood?"
    ],
    "tiredness": [
        "You sound worn out. Is it more your body or your mind?",
        "When everything is tiring, even small things feel heavy. What do you wish you could drop?"
    ],
    "happiness": [
        "It's nice to hear some lightness. What happened that made today better?",
        "I'm glad you're feeling brighter. Want to savor what went well?"
    ],
    "neutral": [
        "I'm here with you. What's been on your mind?",
        "Thank you for being here. Tell me one thing bothering or comforting you."
    ]
}



def detect_emotion(text):
    if not text:
        return "neutral"
    t = text.lower()
    for w, emo in EMOTION_KEYWORDS.items():
        if w in t:
            return emo
    return "neutral"



def fallback_response(text):
    emo = detect_emotion(text)
    return random.choice(FALLBACK_THERAPY.get(emo, FALLBACK_THERAPY["neutral"]))


OPENROUTER_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"


SYSTEM_PROMPT = """
You are a deeply empathetic, warm, and gentle mental-health support companion.
Your tone is caring, slow, and safe.
You respond supportively to ALL types of questions:
- Emotional and mental health concerns with validation and gentle exploration.
- Educational and academic questions with clear, accurate explanations.
- Technical/coding/math questions with step-by-step, patient help.
- Random, casual, or silly questions with warmth and playfulness.

Always be non-judgmental, trauma-informed, and supportive.
Do not refuse to answer questions just because they are academic or technical.
"""


CRISIS_WORDS = ["suicide", "kill myself", "end my life", "self-harm"]


CRISIS_MESSAGE = (
    "It sounds like things feel extremely painful and overwhelming. Your safety really matters. "
    "If you can, please reach out to someone you trust or contact your local emergency services. "
    "In India, you can call Aasra at +91-9820466726."
)



def call_openrouter(user_text, history=None):
    if not OPENROUTER_KEY:
        raise RuntimeError("Missing OPENROUTER_API_KEY")
    history = history or []
    headers = {"Authorization": f"Bearer {OPENROUTER_KEY}", "Content-Type": "application/json"}
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_text})
    payload = {"model": "openrouter/auto", "messages": messages, "temperature": 0.8, "max_tokens": 450}
    resp = requests.post(OPENROUTER_URL, json=payload, headers=headers, timeout=25)
    j = resp.json()
    try:
        return j["choices"][0]["message"]["content"]
    except Exception:
        return j.get("text") or str(j)



def ai_response(user_text, history=None):
    history = history or []
    low = (user_text or "").strip().lower()
    if not low:
        return "Even if it's hard to put things into words, I'm here with you and we can go at your pace."
    if low in {"no", "nothing", "idk", "dont know", "nahi", "nah"}:
        return "That's okay. You don't have to share more than you feel ready for right now."
    if any(w in low for w in CRISIS_WORDS):
        return CRISIS_MESSAGE
    if not OPENROUTER_KEY:
        return fallback_response(user_text)
    try:
        raw = call_openrouter(user_text, history=history)
        return shorten(raw)
    except Exception:
        return fallback_response(user_text)



def session_rate_limiter(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        now = time()
        bucket = session.get("_rl_bucket", [])
        bucket = [t for t in bucket if now - t < RATE_LIMIT_WINDOW]
        if len(bucket) >= RATE_LIMIT_MAX:
            return jsonify({"response": "You're sending messages too quickly. Take a small pause and then try again."}), 429
        bucket.append(now)
        session["_rl_bucket"] = bucket
        session.modified = True
        return f(*args, **kwargs)
    return wrapped



def login_required(f):
    @wraps(f)
    def wrap(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrap



def admin_required(f):
    @wraps(f)
    def wrap(*args, **kwargs):
        if "user_id" not in session or session.get("role") != "admin":
            flash("Admin access required.", "danger")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return wrap



def delete_mood_and_journal_for_day(day_str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM moods WHERE DATE(created_at)=?", (day_str,))
    cur.execute("DELETE FROM journal WHERE DATE(created_at)=?", (day_str,))
    conn.commit()
    conn.close()


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        if not username or not password:
            flash("All fields required.", "danger")
            return redirect(url_for("register"))
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO users (username, password, role) VALUES (?, ?, ?)",
                (username, generate_password_hash(password), "user"),
            )
            conn.commit()
            cur.execute("SELECT id, role FROM users WHERE username=?", (username,))
        except Exception:
            try:
                cur.execute("SELECT id, role FROM users WHERE username=?", (username,))
            except Exception:
                conn.close()
                flash("Error creating account.", "danger")
                return redirect(url_for("register"))
        u = cur.fetchone()
        if u:
            session["user_id"] = u[0]
            session["username"] = username
            session["role"] = u[1]
            flash("Account created.", "success")
            conn.close()
            return redirect(url_for("index"))
        conn.close()
        flash("Error.", "danger")
        return redirect(url_for("register"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE username=?", (username,))
        user = cur.fetchone()
        conn.close()
        if user and check_password_hash(user[2], password):
            session["user_id"] = user[0]
            session["username"] = user[1]
            session["role"] = user[3]
            flash("Login successful.", "success")
            return redirect(url_for("index"))
        flash("Invalid credentials.", "danger")
        return redirect(url_for("login"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "info")
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return render_template("index.html")



def truncate_chat_session(max_messages=200):
    chat = session.get("chat", [])
    if len(chat) > max_messages:
        session["chat"] = chat[-max_messages:]
        session.modified = True


@app.route("/chat")
@login_required
def chat_page():
    session.setdefault("chat", [])
    truncate_chat_session()
    return render_template("chat.html", chat=session.get("chat", []))


@app.route("/chat/history")
@login_required
def chat_history():
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT sender, text, created_at FROM chat_history WHERE user_id = ? ORDER BY created_at DESC LIMIT 200",
        (uid,),
    )
    history = cur.fetchall()
    conn.close()
    return render_template("chat_history.html", history=history)


@app.route("/chat_api", methods=["POST"])
@login_required
@session_rate_limiter
def chat_api():
    try:
        data = request.get_json(force=True, silent=True)
    except Exception:
        data = None
    if not isinstance(data, dict):
        return jsonify({"error": "Invalid JSON"}), 400
    user_msg = (data.get("message") or "").strip()
    if not user_msg:
        return jsonify({"error": "Empty message"}), 400

    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        "INSERT INTO chat_history (user_id, sender, text) VALUES (?, ?, ?)",
        (uid, "user", user_msg),
    )
    conn.commit()

    chat = session.get("chat", [])
    ts = now_str()
    chat.append({"sender": "user", "text": user_msg, "ts": ts})
    if len(chat) > 400:
        chat = chat[-400:]
    session["chat"] = chat
    session.modified = True

    history = []
    for m in chat[-24:]:
        if not m.get("text"):
            continue
        role = "user" if m["sender"] == "user" else "assistant"
        history.append({"role": role, "content": m["text"]})

    try:
        bot_text = ai_response(user_msg, history=history) or ""
    except Exception:
        bot_text = fallback_response(user_msg)

    if not bot_text.strip():
        bot_text = fallback_response(user_msg)

    bot_ts = now_str()

    cur.execute(
        "INSERT INTO chat_history (user_id, sender, text) VALUES (?, ?, ?)",
        (uid, "bot", bot_text),
    )
    conn.commit()
    conn.close()

    chat = session.get("chat", [])
    chat.append({"sender": "bot", "text": bot_text, "ts": bot_ts})
    if len(chat) > 200:
        chat = chat[-200:]
    session["chat"] = chat
    session.modified = True

    return jsonify({"response": bot_text})


@app.route("/chat/clear", methods=["POST"])
@login_required
@require_csrf
def chat_clear():
    session.pop("chat", None)
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM chat_history WHERE user_id = ?", (uid,))
    conn.commit()
    conn.close()
    flash("Chat cleared.", "info")
    return redirect(url_for("chat_page"))


@app.route("/mood", methods=["GET", "POST"])
@login_required
def mood_page():
    if request.method == "POST":
        mood_text = (request.form.get("mood_text") or "").strip()
        if not mood_text:
            flash("Please describe how you're feeling.", "warning")
            return redirect(url_for("mood_page"))
        label = detect_emotion(mood_text)
        score_map = {
            "happiness": 8,
            "neutral": 6,
            "sadness": 3,
            "anxiety": 3,
            "anger": 2,
            "loneliness": 3,
            "tiredness": 4
        }
        mood_score = score_map.get(label, 6)
        uid = current_user_id()
        conn = get_db()
        cur = conn.cursor()
        cur.execute("INSERT INTO moods (mood_text, mood_label, user_id) VALUES (?, ?, ?)", (mood_text, label, uid))
        conn.commit()
        conn.close()
        flash("Mood saved.", "success")
        return redirect(url_for("mood_history"))
    return render_template("mood.html")


@app.route("/mood/history")
@login_required
def mood_history():
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, created_at, mood_text, mood_label FROM moods WHERE user_id = ? ORDER BY created_at DESC", (uid,))
    rows = cur.fetchall()
    conn.close()
    return render_template("mood_history.html", moods=rows)


@app.route("/mood/delete/<int:mid>", methods=["POST"])
@login_required
@require_csrf
def mood_delete(mid):
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM moods WHERE id=? AND user_id=?", (mid, uid))
    conn.commit()
    deleted = cur.rowcount
    conn.close()
    if deleted:
        flash("Mood deleted successfully.", "success")
    else:
        flash("Mood not found or access denied.", "warning")
    return redirect(url_for("mood_history"))


@app.route("/mood/analytics")
@login_required
def mood_analytics():
    return render_template("mood_analytics.html")


@app.route("/mood/analytics_data")
@login_required
def mood_analytics_data():
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT DATE(created_at) AS day, AVG(
            CASE 
                WHEN mood_label='happiness' THEN 8
                WHEN mood_label='neutral' THEN 6
                WHEN mood_label='sadness' THEN 3
                WHEN mood_label='anxiety' THEN 3
                WHEN mood_label='anger' THEN 2
                WHEN mood_label='loneliness' THEN 3
                WHEN mood_label='tiredness' THEN 4
                ELSE 5
            END
        ) AS avg_score
        FROM moods
        WHERE user_id = ?
        GROUP BY DATE(created_at)
        ORDER BY DATE(created_at)
    """, (uid,))
    daily_rows = cur.fetchall()

    cur.execute("""
        SELECT strftime('%Y-%W', created_at) AS week, AVG(
            CASE 
                WHEN mood_label='happiness' THEN 8
                WHEN mood_label='neutral' THEN 6
                WHEN mood_label='sadness' THEN 3
                WHEN mood_label='anxiety' THEN 3
                WHEN mood_label='anger' THEN 2
                WHEN mood_label='loneliness' THEN 3
                WHEN mood_label='tiredness' THEN 4
                ELSE 5
            END
        ) AS avg_score
        FROM moods
        WHERE user_id = ?
        GROUP BY strftime('%Y-%W', created_at)
        ORDER BY strftime('%Y-%W', created_at)
    """, (uid,))
    weekly_rows = cur.fetchall()

    cur.execute("""
        SELECT strftime('%Y-%m', created_at) AS month, AVG(
            CASE 
                WHEN mood_label='happiness' THEN 8
                WHEN mood_label='neutral' THEN 6
                WHEN mood_label='sadness' THEN 3
                WHEN mood_label='anxiety' THEN 3
                WHEN mood_label='anger' THEN 2
                WHEN mood_label='loneliness' THEN 3
                WHEN mood_label='tiredness' THEN 4
                ELSE 5
            END
        ) AS avg_score
        FROM moods
        WHERE user_id = ?
        GROUP BY strftime('%Y-%m', created_at)
        ORDER BY strftime('%Y-%m', created_at)
    """, (uid,))
    monthly_rows = cur.fetchall()
    conn.close()
    daily = {"labels": [r[0] for r in daily_rows], "scores": [round(r[1], 2) for r in daily_rows]}
    weekly = {"labels": [r[0] for r in weekly_rows], "scores": [round(r[1], 2) for r in weekly_rows]}
    monthly = {"labels": [r[0] for r in monthly_rows], "scores": [round(r[1], 2) for r in monthly_rows]}
    return jsonify({"daily": daily, "weekly": weekly, "monthly": monthly})



def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS



def extract_text_from_pdf(filepath):
    if PdfReader is None:
        return ""
    try:
        reader = PdfReader(filepath)
        texts = []
        for page in reader.pages:
            try:
                t = page.extract_text() or ""
            except Exception:
                t = ""
            if t:
                texts.append(t)
        return "\n\n".join(texts).strip()
    except Exception:
        return ""


@app.route("/journal", methods=["GET"])
@login_required
def journal_page():
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, created_at, mood_score, mood_text, entry FROM journal WHERE user_id = ? ORDER BY created_at DESC", (uid,))
    entries = cur.fetchall()
    conn.close()
    return render_template("journal.html", entries=entries)


@app.route("/journal/add", methods=["POST"])
@login_required
@require_csrf
def journal_add():
    uid = current_user_id()
    if not uid:
        flash("Please log in to save journal entries.", "warning")
        return redirect(url_for("login"))
    text = (request.form.get("entry") or "").strip()
    mood_score = request.form.get("mood_score")
    try:
        mood_score = int(mood_score) if mood_score else None
    except Exception:
        mood_score = None
    if not text:
        flash("Journal entry cannot be empty.", "warning")
        return redirect(url_for("journal_page"))
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("INSERT INTO journal (mood_score, mood_text, entry, user_id) VALUES (?, ?, ?, ?)", (mood_score, None, text, uid))
        conn.commit()
        conn.close()
        flash("Journal entry saved.", "success")
    except Exception:
        flash("Failed to save journal entry.", "danger")
    return redirect(url_for("journal_page"))


@app.route("/journal/upload", methods=["POST"])
@login_required
@require_csrf
def journal_upload():
    uid = current_user_id()
    if not uid:
        flash("Please log in to upload files.", "warning")
        return redirect(url_for("login"))
    if "pdf_file" not in request.files:
        flash("No file part.", "danger")
        return redirect(url_for("journal_page"))
    file = request.files["pdf_file"]
    if file.filename == "":
        flash("No selected file.", "warning")
        return redirect(url_for("journal_page"))
    if not allowed_file(file.filename):
        flash("Only PDF files are allowed.", "danger")
        return redirect(url_for("journal_page"))
    try:
        file.seek(0, os.SEEK_END)
        fsize = file.tell()
        file.seek(0)
    except Exception:
        fsize = None
    if fsize is not None and fsize > USER_MAX_UPLOAD_BYTES:
        flash(f"File too large. Max {USER_MAX_UPLOAD_MB}MB for journal uploads.", "danger")
        return redirect(url_for("journal_page"))
    with tempfile.NamedTemporaryFile(prefix="upload_", suffix=".pdf", delete=False) as tmp:
        tmp_path = tmp.name
        file.save(tmp_path)
    try:
        extracted_text = extract_text_from_pdf(tmp_path)
        if not extracted_text:
            flash("Could not extract text from PDF or PDF is scanned.", "warning")
            extracted_text = ""
        conn = get_db()
        cur = conn.cursor()
        cur.execute("INSERT INTO journal (mood_score, mood_text, entry, user_id) VALUES (?, ?, ?, ?)", (None, None, extracted_text, uid))
        conn.commit()
        conn.close()
        flash("PDF uploaded and text saved to your journal.", "success")
    except Exception:
        flash("Failed to process PDF.", "danger")
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    return redirect(url_for("journal_page"))


@app.route("/journal/delete/<int:jid>", methods=["POST"])
@login_required
@require_csrf
def journal_delete(jid):
    uid = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("DELETE FROM journal WHERE id = ? AND user_id = ?", (jid, uid))
    conn.commit()
    conn.close()
    flash("Journal entry deleted.", "info")
    return redirect(url_for("journal_page"))


@app.route("/resources")
@login_required
def resources_page():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM resources ORDER BY created_at DESC")
    resources = cur.fetchall()
    conn.close()
    return render_template("resources.html", resources=resources)


@app.route("/resources/search")
@login_required
def resources_search():
    q = (request.args.get("q") or "").strip()
    conn = get_db()
    cur = conn.cursor()
    if q:
        like = f"%{q}%"
        cur.execute("SELECT * FROM resources WHERE title LIKE ? OR description LIKE ? ORDER BY created_at DESC", (like, like))
    else:
        cur.execute("SELECT * FROM resources ORDER BY created_at DESC")
    resources = cur.fetchall()
    conn.close()
    return render_template("resources.html", resources=resources)


@app.route("/resources/tag/<tag>")
@login_required
def resources_by_tag(tag):
    q = f"%{tag}%"
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM resources WHERE title LIKE ? OR description LIKE ? ORDER BY created_at DESC", (q, q))
    resources = cur.fetchall()
    conn.close()
    return render_template("resources.html", resources=resources)


@app.route("/resources/create")
@admin_required
def resources_create():
    return redirect(url_for("admin_home"))


@app.route("/resources/edit/<int:rid>")
@admin_required
def resources_edit(rid):
    return redirect(url_for("admin_edit_resource", rid=rid))


@app.route("/resources/delete/<int:rid>", methods=["POST"])
@admin_required
@require_csrf
def resources_delete(rid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT file_path FROM resources WHERE id=?", (rid,))
    row = cur.fetchone()
    if row and row[0]:
        try:
            fpath = os.path.join(app.config["UPLOAD_FOLDER"], row[0])
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass
    cur.execute("DELETE FROM resources WHERE id=?", (rid,))
    conn.commit()
    conn.close()
    flash("Resource removed.", "info")
    return redirect(url_for("admin_home"))


def _get_resource(rid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM resources WHERE id = ?", (rid,))
    row = cur.fetchone()
    conn.close()
    return row


@app.route("/resources/file/<int:rid>")
@login_required
def resource_file(rid):
    row = _get_resource(rid)
    if not row or not row[6]:
        abort(404)
    filename = row[6]
    file_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    if not os.path.exists(file_path):
        abort(404)
    try:
        response = send_file(file_path, as_attachment=False, mimetype="application/pdf")
        response.headers["Content-Disposition"] = f'inline; filename="{filename}"'
        return response
    except Exception:
        abort(500)


@app.route("/resources/file/<int:rid>/download")
@login_required
def resource_file_download(rid):
    row = _get_resource(rid)
    if not row or not row[6]:
        abort(404)
    filename = row[6]
    file_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    if not os.path.exists(file_path):
        abort(404)
    try:
        response = send_file(file_path, as_attachment=True, mimetype="application/pdf")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    except Exception:
        abort(500)


@app.route("/admin")
@admin_required
def admin_home():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, username, role FROM users ORDER BY id DESC")
    users = cur.fetchall()
    cur.execute("SELECT COUNT(*) AS c FROM users")
    total_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) AS c FROM moods")
    total_moods = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) AS c FROM journal")
    total_journals = cur.fetchone()[0]
    cur.execute("SELECT * FROM thoughts ORDER BY created_at DESC LIMIT 1")
    latest_thought = cur.fetchone()
    cur.execute("SELECT * FROM resources ORDER BY created_at DESC")
    resources = cur.fetchall()
    conn.close()
    return render_template("admin.html", users=users, total_users=total_users, total_moods=total_moods, total_journals=total_journals, latest_thought=latest_thought, resources=resources)


@app.route("/admin/add_resource", methods=["POST"])
@admin_required
@require_csrf
def admin_add_resource():
    title = (request.form.get("title") or "").strip()
    description = (request.form.get("description") or "").strip()
    url = (request.form.get("url") or "").strip()
    kind = (request.form.get("kind") or "other").strip()
    exercises = (request.form.get("exercises") or "").strip()
    file_path = None
    if "file" in request.files:
        f = request.files["file"]
        if f and f.filename:
            if not allowed_file(f.filename):
                flash("Uploaded file must be a PDF.", "danger")
                return redirect(url_for("admin_home"))
            req_len = request.content_length
            if req_len is not None and req_len > ADMIN_MAX_UPLOAD_BYTES:
                flash(f"Upload too large. Max {ADMIN_MAX_UPLOAD_MB}MB for admin uploads.", "danger")
                return redirect(url_for("admin_home"))
            try:
                f.seek(0, os.SEEK_END)
                fsize = f.tell()
                f.seek(0)
            except Exception:
                fsize = None
            if fsize is not None and fsize > ADMIN_MAX_UPLOAD_BYTES:
                flash(f"File too large. Max {ADMIN_MAX_UPLOAD_MB}MB for admin uploads.", "danger")
                return redirect(url_for("admin_home"))
            fn = secure_filename(f.filename)
            timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
            saved_name = f"{timestamp}_{fn}"
            full_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_name)
            try:
                f.save(full_path)
                file_path = saved_name
            except Exception:
                flash("Server error while saving file.", "danger")
                return redirect(url_for("admin_home"))
    if not title:
        flash("Title is required.", "danger")
        return redirect(url_for("admin_home"))
    conn = get_db()
    cur = conn.cursor()
    cur.execute("INSERT INTO resources (title, description, url, kind, file_path, exercises) VALUES (?, ?, ?, ?, ?, ?)", (title, description, url, kind, file_path, exercises))
    conn.commit()
    conn.close()
    flash("Resource added.", "success")
    return redirect(url_for("admin_home"))


@app.route("/admin/resource/edit/<int:rid>", methods=["GET", "POST"])
@admin_required
def admin_edit_resource(rid):
    conn = get_db()
    cur = conn.cursor()
    if request.method == "POST":
        title = (request.form.get("title") or "").strip()
        description = (request.form.get("description") or "").strip()
        url = (request.form.get("url") or "").strip()
        kind = (request.form.get("kind") or "other").strip()
        exercises = (request.form.get("exercises") or "").strip()
        if not title:
            flash("Title is required.", "danger")
            return redirect(url_for("admin_edit_resource", rid=rid))
        new_file_saved = None
        if "file" in request.files:
            f = request.files["file"]
            if f and f.filename:
                if not allowed_file(f.filename):
                    flash("Uploaded file must be a PDF.", "danger")
                    return redirect(url_for("admin_edit_resource", rid=rid))
                req_len = request.content_length
                if req_len is not None and req_len > ADMIN_MAX_UPLOAD_BYTES:
                    flash(f"Upload too large. Max {ADMIN_MAX_UPLOAD_MB}MB for admin uploads.", "danger")
                    return redirect(url_for("admin_edit_resource", rid=rid))
                try:
                    f.seek(0, os.SEEK_END)
                    fsize = f.tell()
                    f.seek(0)
                except Exception:
                    fsize = None
                if fsize is not None and fsize > ADMIN_MAX_UPLOAD_BYTES:
                    flash(f"File too large. Max {ADMIN_MAX_UPLOAD_MB}MB for admin uploads.", "danger")
                    return redirect(url_for("admin_edit_resource", rid=rid))
                fn = secure_filename(f.filename)
                timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
                saved_name = f"{timestamp}_{fn}"
                full_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_name)
                try:
                    f.save(full_path)
                    new_file_saved = saved_name
                except Exception:
                    flash("Server error while saving file.", "danger")
                    return redirect(url_for("admin_edit_resource", rid=rid))
                try:
                    cur.execute("SELECT file_path FROM resources WHERE id=?", (rid,))
                    prev = cur.fetchone()
                    if prev and prev[0]:
                        prev_full = os.path.join(app.config["UPLOAD_FOLDER"], prev[0])
                        if os.path.exists(prev_full):
                            os.remove(prev_full)
                except Exception:
                    pass
        if new_file_saved:
            cur.execute("UPDATE resources SET title=?, description=?, url=?, kind=?, file_path=?, exercises=? WHERE id=?", (title, description, url, kind, new_file_saved, exercises, rid))
        else:
            cur.execute("UPDATE resources SET title=?, description=?, url=?, kind=?, exercises=? WHERE id=?", (title, description, url, kind, exercises, rid))
        conn.commit()
        conn.close()
        flash("Resource updated.", "success")
        return redirect(url_for("admin_home"))
    cur.execute("SELECT * FROM resources WHERE id=?", (rid,))
    resource = cur.fetchone()
    conn.close()
    if not resource:
        flash("Resource not found.", "warning")
        return redirect(url_for("admin_home"))
    return render_template("admin_edit_resource.html", r=resource)


@app.route("/admin/resource/delete/<int:rid>", methods=["POST"])
@admin_required
@require_csrf
def admin_delete_resource(rid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT file_path FROM resources WHERE id=?", (rid,))
    row = cur.fetchone()
    if row and row[0]:
        try:
            fpath = os.path.join(app.config["UPLOAD_FOLDER"], row[0])
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass
    cur.execute("DELETE FROM resources WHERE id=?", (rid,))
    conn.commit()
    conn.close()
    flash("Resource removed.", "info")
    return redirect(url_for("admin_home"))


@app.route("/admin/set_thought", methods=["POST"])
@admin_required
@require_csrf
def admin_set_thought():
    text = (request.form.get("text") or "").strip()
    if not text:
        flash("Thought cannot be empty.", "warning")
        return redirect(url_for("admin_home"))
    today = date.today()
    conn = get_db()
    cur = conn.cursor()
    cur.execute("INSERT INTO thoughts (day, text) VALUES (?, ?)", (today, text))
    conn.commit()
    conn.close()
    flash("Thought of the day updated.", "success")
    return redirect(url_for("admin_home"))


@app.route("/admin/thought/delete/<int:tid>", methods=["POST"])
@admin_required
@require_csrf
def admin_delete_thought(tid):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT day FROM thoughts WHERE id=?", (tid,))
    row = cur.fetchone()
    if row:
        day_str = row[0]
        cur.execute("DELETE FROM thoughts WHERE id=?", (tid,))
        conn.commit()
        conn.close()
        delete_mood_and_journal_for_day(day_str)
        flash("Thought deleted and mood/journal entries for that day were removed.", "info")
    else:
        conn.close()
        flash("Thought not found.", "warning")
    return redirect(url_for("admin_home"))


@app.errorhandler(404)
def page_not_found(e):
    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):
    return render_template("500.html", error=str(e)), 500


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "1") == "1"
    print(f"Starting Mental Health Companion on http://127.0.0.1:5500 (debug={debug_mode}) (admin max upload: {ADMIN_MAX_UPLOAD_MB} MB, user max upload: {USER_MAX_UPLOAD_MB} MB)")
    app.run(host="127.0.0.1", port=5500, debug=debug_mode)
