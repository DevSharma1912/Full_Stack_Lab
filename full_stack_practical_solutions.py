"""
FULL STACK PRACTICAL SOLUTIONS
==============================

This single-file Python project demonstrates the backend logic for:

Q1. Online Quiz Platform
    - Admin/student roles
    - Quiz creation
    - Timed quiz attempts (deadline checked on the server)
    - Automatic grading
    - Leaderboard

Q2. Expense Tracker
    - User registration/login
    - Expense CRUD
    - Monthly totals
    - CSV export
    - Budget-exceeded alert
    - Money stored as integer paise
    - Monthly calculations use an explicit timezone

SETUP
-----
1. Install Python 3.10+
2. Install dependencies:
       pip install Flask
3. Run:
       python full_stack_practical_solutions.py

The database (practical.db) is created automatically.

IMPORTANT
---------
This is an educational demonstration, not a production-ready service.
For production, use HTTPS, secure cookie/token management, CSRF protection,
rate limiting, stronger authorization controls, migrations, and a proper
deployment configuration. The demo uses SQLite and in-memory login tokens.

DEMO ACCOUNTS
-------------
Created automatically on first run:
    Admin:   admin@example.com / Admin123!
    Student: student@example.com / Student123!

API QUICK START
---------------
Register:
    POST /api/register
    JSON: {"name":"Asha","email":"asha@example.com","password":"Pass123!"}

Login:
    POST /api/login
    JSON: {"email":"student@example.com","password":"Student123!"}

Send the returned token in the request header:
    Authorization: Bearer YOUR_TOKEN

Quiz:
    POST /api/quizzes                 (admin)
    GET  /api/quizzes                 (logged-in user)
    POST /api/quizzes/<id>/start      (student)
    POST /api/quizzes/<id>/submit     (student)
    GET  /api/quizzes/<id>/leaderboard

Expenses:
    POST   /api/expenses
    GET    /api/expenses
    PUT    /api/expenses/<id>
    DELETE /api/expenses/<id>
    GET    /api/expenses/monthly?month=2026-12&timezone=Asia/Kolkata
    GET    /api/expenses/export.csv
    PUT    /api/budget
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, g, jsonify, make_response, request

app = Flask(__name__)
DATABASE = "practical.db"

# Demo-only token store. Tokens disappear when the server restarts.
TOKENS: dict[str, int] = {}


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    db = sqlite3.connect(DATABASE)
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'student'))
        );

        CREATE TABLE IF NOT EXISTS quizzes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
            question_text TEXT NOT NULL,
            options_json TEXT NOT NULL,
            correct_index INTEGER NOT NULL,
            marks INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS quiz_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id),
            student_id INTEGER NOT NULL REFERENCES users(id),
            started_at TEXT NOT NULL,
            deadline_at TEXT NOT NULL,
            submitted_at TEXT,
            score INTEGER,
            UNIQUE(quiz_id, student_id, started_at)
        );

        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            title TEXT NOT NULL,
            amount_paise INTEGER NOT NULL CHECK(amount_paise > 0),
            category TEXT NOT NULL,
            occurred_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS budgets (
            user_id INTEGER PRIMARY KEY REFERENCES users(id),
            monthly_budget_paise INTEGER NOT NULL CHECK(monthly_budget_paise >= 0)
        );
        """
    )

    # Seed demo users only when they do not already exist.
    for name, email, password, role in [
        ("Admin", "admin@example.com", "Admin123!", "admin"),
        ("Student", "student@example.com", "Student123!", "student"),
    ]:
        existing = db.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        if not existing:
            db.execute(
                "INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,?)",
                (name, email, hash_password(password), role),
            )

    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, digest_hex = stored_hash.split("$", 1)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex), 200_000
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def current_user():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header.removeprefix("Bearer ").strip()
    user_id = TOKENS.get(token)
    if user_id is None:
        return None
    return get_db().execute(
        "SELECT id, name, email, role FROM users WHERE id = ?", (user_id,)
    ).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify(error="Authentication required"), 401
        g.user = user
        return view(*args, **kwargs)
    return wrapped


def role_required(role):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if user is None:
                return jsonify(error="Authentication required"), 401
            if user["role"] != role:
                return jsonify(error="Permission denied"), 403
            g.user = user
            return view(*args, **kwargs)
        return wrapped
    return decorator


def json_body():
    return request.get_json(silent=True) or {}


def parse_iso_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Date/time must include a timezone or UTC offset")
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Authentication routes
# ---------------------------------------------------------------------------

@app.post("/api/register")
def register():
    data = json_body()
    name = str(data.get("name", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    if not name or not email or len(password) < 8:
        return jsonify(error="Name, email and password (minimum 8 characters) required"), 400

    try:
        db = get_db()
        cursor = db.execute(
            "INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,?)",
            (name, email, hash_password(password), "student"),
        )
        db.commit()
        return jsonify(message="Registration successful", user_id=cursor.lastrowid), 201
    except sqlite3.IntegrityError:
        return jsonify(error="Email already registered"), 409


@app.post("/api/login")
def login():
    data = json_body()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))

    user = get_db().execute(
        "SELECT * FROM users WHERE email = ?", (email,)
    ).fetchone()

    if not user or not verify_password(password, user["password_hash"]):
        return jsonify(error="Invalid email or password"), 401

    token = secrets.token_urlsafe(32)
    TOKENS[token] = user["id"]
    return jsonify(
        token=token,
        user={"id": user["id"], "name": user["name"], "role": user["role"]},
    )


# ---------------------------------------------------------------------------
# Q1: Online Quiz Platform
# --------------------------------------------------------------------------------------

@app.post("/api/quizzes")
@role_required("admin")
def create_quiz():
    data = json_body()
    title = str(data.get("title", "")).strip()
    duration = data.get("duration_seconds")
    questions = data.get("questions", [])

    if not title or not isinstance(duration, int) or duration <= 0:
        return jsonify(error="Valid title and positive duration_seconds required"), 400
    if not isinstance(questions, list) or not questions:
        return jsonify(error="At least one question is required"), 400

    db = get_db()
    cursor = db.execute(
        "INSERT INTO quizzes(title,duration_seconds) VALUES(?,?)",
        (title, duration),
    )
    quiz_id = cursor.lastrowid

    import json
    for item in questions:
        options = item.get("options")
        correct = item.get("correct_index")
        marks = item.get("marks", 1)
        if (
            not item.get("question")
            or not isinstance(options, list)
            or len(options) < 2
            or not isinstance(correct, int)
            or correct < 0
            or correct >= len(options)
            or not isinstance(marks, int)
            or marks <= 0
        ):
            db.rollback()
            return jsonify(error="Each question needs text, options, valid correct_index and positive marks"), 400

        db.execute(
            """INSERT INTO questions
               (quiz_id,question_text,options_json,correct_index,marks)
               VALUES(?,?,?,?,?)""",
            (quiz_id, item["question"], json.dumps(options), correct, marks),
        )

    db.commit()
    return jsonify(message="Quiz created", quiz_id=quiz_id), 201


@app.get("/api/quizzes")
@login_required
def list_quizzes():
    rows = get_db().execute(
        "SELECT id,title,duration_seconds FROM quizzes ORDER BY id DESC"
    ).fetchall()
    return jsonify([dict(row) for row in rows])


@app.post("/api/quizzes/<int:quiz_id>/start")
@role_required("student")
def start_quiz(quiz_id):
    db = get_db()
    quiz = db.execute(
        "SELECT * FROM quizzes WHERE id = ?", (quiz_id,)
    ).fetchone()
    if not quiz:
        return jsonify(error="Quiz not found"), 404

    now = datetime.now(timezone.utc)
    deadline = now + timedelta(seconds=quiz["duration_seconds"])

    cursor = db.execute(
        """INSERT INTO quiz_attempts
           (quiz_id,student_id,started_at,deadline_at)
           VALUES(?,?,?,?)""",
        (quiz_id, g.user["id"], now.isoformat(), deadline.isoformat()),
    )
    db.commit()

    import json
    questions = db.execute(
        """SELECT id,question_text,options_json,marks
           FROM questions WHERE quiz_id = ?""",
        (quiz_id,),
    ).fetchall()

    # Correct answers are deliberately not sent to the student.
    return jsonify(
        attempt_id=cursor.lastrowid,
        deadline_at=deadline.isoformat(),
        questions=[
            {
                "id": q["id"],
                "question": q["question_text"],
                "options": json.loads(q["options_json"]),
                "marks": q["marks"],
            }
            for q in questions
        ],
    )


@app.post("/api/quizzes/<int:quiz_id>/submit")
@role_required("student")
def submit_quiz(quiz_id):
    data = json_body()
    attempt_id = data.get("attempt_id")
    answers = data.get("answers", {})

    if not isinstance(attempt_id, int) or not isinstance(answers, dict):
        return jsonify(error="attempt_id and answers object required"), 400

    db = get_db()
    attempt = db.execute(
        """SELECT * FROM quiz_attempts
           WHERE id=? AND quiz_id=? AND student_id=?""",
        (attempt_id, quiz_id, g.user["id"]),
    ).fetchone()

    if not attempt:
        return jsonify(error="Attempt not found"), 404
    if attempt["submitted_at"] is not None:
        return jsonify(error="Quiz already submitted"), 409

    # Server time is authoritative. Do not trust a client-supplied start time.
    now = datetime.now(timezone.utc)
    deadline = datetime.fromisoformat(attempt["deadline_at"])
    if now > deadline:
        return jsonify(error="Time expired; submission rejected"), 400

    questions = db.execute(
        "SELECT id,correct_index,marks FROM questions WHERE quiz_id=?",
        (quiz_id,),
    ).fetchall()

    score = 0
    for question in questions:
        submitted_answer = answers.get(str(question["id"]))
        if submitted_answer == question["correct_index"]:
            score += question["marks"]

    db.execute(
        """UPDATE quiz_attempts
           SET submitted_at=?, score=?
           WHERE id=?""",
        (now.isoformat(), score, attempt_id),
    )
    db.commit()

    return jsonify(message="Quiz submitted successfully", score=score)


@app.get("/api/quizzes/<int:quiz_id>/leaderboard")
@login_required
def quiz_leaderboard(quiz_id):
    rows = get_db().execute(
        """SELECT users.name, quiz_attempts.score
           FROM quiz_attempts
           JOIN users ON users.id = quiz_attempts.student_id
           WHERE quiz_attempts.quiz_id=? AND quiz_attempts.submitted_at IS NOT NULL
           ORDER BY quiz_attempts.score DESC, quiz_attempts.submitted_at ASC
           LIMIT 10""",
        (quiz_id,),
    ).fetchall()
    return jsonify([dict(row) for row in rows])


# ---------------------------------------------------------------------------
# Q2: Expense Tracker
# ---------------------------------------------------------------------------

def validate_amount_paise(value):
    # Accept integer paise only to avoid floating-point money calculations.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("amount_paise must be a positive integer")
    return value


@app.post("/api/expenses")
@login_required
def add_expense():
    data = json_body()
    title = str(data.get("title", "")).strip()
    category = str(data.get("category", "Other")).strip()
    try:
        amount = validate_amount_paise(data.get("amount_paise"))
        occurred_at = parse_iso_datetime(data.get("occurred_at")).isoformat()
    except (ValueError, TypeError):
        return jsonify(error="Provide positive integer amount_paise and valid timezone-aware occurred_at"), 400

    if not title:
        return jsonify(error="Title is required"), 400

    db = get_db()
    cursor = db.execute(
        """INSERT INTO expenses(user_id,title,amount_paise,category,occurred_at)
           VALUES(?,?,?,?,?)""",
        (g.user["id"], title, amount, category, occurred_at),
    )
    db.commit()

    return jsonify(
        id=cursor.lastrowid,
        title=title,
        amount_paise=amount,
        category=category,
        occurred_at=occurred_at,
    ), 201


@app.get("/api/expenses")
@login_required
def list_expenses():
    rows = get_db().execute(
        """SELECT id,title,amount_paise,category,occurred_at
           FROM expenses WHERE user_id=? ORDER BY occurred_at DESC""",
        (g.user["id"],),
    ).fetchall()
    return jsonify([dict(row) for row in rows])


@app.put("/api/expenses/<int:expense_id>")
@login_required
def update_expense(expense_id):
    data = json_body()
    try:
        amount = validate_amount_paise(data.get("amount_paise"))
    except (ValueError, TypeError):
        return jsonify(error="amount_paise must be a positive integer"), 400

    title = str(data.get("title", "")).strip()
    category = str(data.get("category", "Other")).strip()
    if not title:
        return jsonify(error="Title is required"), 400

    db = get_db()
    cursor = db.execute(
        """UPDATE expenses
           SET title=?, amount_paise=?, category=?
           WHERE id=? AND user_id=?""",
        (title, amount, category, expense_id, g.user["id"]),
    )
    db.commit()

    if cursor.rowcount == 0:
        return jsonify(error="Expense not found"), 404
    return jsonify(message="Expense updated")


@app.delete("/api/expenses/<int:expense_id>")
@login_required
def delete_expense(expense_id):
    db = get_db()
    cursor = db.execute(
        "DELETE FROM expenses WHERE id=? AND user_id=?",
        (expense_id, g.user["id"]),
    )
    db.commit()

    if cursor.rowcount == 0:
        return jsonify(error="Expense not found"), 404
    return jsonify(message="Expense deleted")


@app.put("/api/budget")
@login_required
def set_budget():
    data = json_body()
    budget = data.get("monthly_budget_paise")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        return jsonify(error="monthly_budget_paise must be a non-negative integer"), 400

    get_db().execute(
        """INSERT INTO budgets(user_id,monthly_budget_paise) VALUES(?,?)
           ON CONFLICT(user_id) DO UPDATE
           SET monthly_budget_paise=excluded.monthly_budget_paise""",
        (g.user["id"], budget),
    )
    get_db().commit()
    return jsonify(message="Budget saved", monthly_budget_paise=budget)


@app.get("/api/expenses/monthly")
@login_required
def monthly_expenses():
    month_text = request.args.get("month")  # Example: 2026-12
    timezone_name = request.args.get("timezone", "Asia/Kolkata")

    try:
        year, month = map(int, month_text.split("-"))
        local_tz = ZoneInfo(timezone_name)
        local_start = datetime(year, month, 1, tzinfo=local_tz)
        if month == 12:
            local_end = datetime(year + 1, 1, 1, tzinfo=local_tz)
        else:
            local_end = datetime(year, month + 1, 1, tzinfo=local_tz)
    except (AttributeError, ValueError, ZoneInfoNotFoundError):
        return jsonify(error="Use month=YYYY-MM and a valid timezone"), 400

    # Convert local month boundaries to UTC before querying UTC timestamps.
    start_utc = local_start.astimezone(timezone.utc).isoformat()
    end_utc = local_end.astimezone(timezone.utc).isoformat()

    db = get_db()
    row = db.execute(
        """SELECT COALESCE(SUM(amount_paise),0) AS total_paise
           FROM expenses
           WHERE user_id=? AND occurred_at>=? AND occurred_at<?""",
        (g.user["id"], start_utc, end_utc),
    ).fetchone()

    total = row["total_paise"]
    budget_row = db.execute(
        "SELECT monthly_budget_paise FROM budgets WHERE user_id=?",
        (g.user["id"],),
    ).fetchone()
    budget = budget_row["monthly_budget_paise"] if budget_row else 0

    return jsonify(
        month=month_text,
        timezone=timezone_name,
        total_paise=total,
        total_rupees=total / 100,
        budget_paise=budget,
        budget_exceeded=(total > budget if budget > 0 else False),
    )


@app.get("/api/expenses/export.csv")
@login_required
def export_expenses_csv():
    rows = get_db().execute(
        """SELECT title,amount_paise,category,occurred_at
           FROM expenses WHERE user_id=? ORDER BY occurred_at DESC""",
        (g.user["id"],),
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Title", "Amount (paise)", "Amount (rupees)", "Category", "Date (UTC)"])
    for row in rows:
        writer.writerow([
            row["title"],
            row["amount_paise"],
            f'{row["amount_paise"] / 100:.2f}',
            row["category"],
            row["occurred_at"],
        ])

    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = "attachment; filename=expenses.csv"
    return response


@app.get("/")
def home():
    return jsonify(
        message="Full Stack Practical Solutions API is running",
        projects=["Online Quiz Platform", "Expense Tracker"],
        documentation="See comments at the top of this Python file for API usage.",
    )


if __name__ == "__main__":
    init_db()
    app.run(host="127.0.0.1", port=5000, debug=True)
