#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRM «Второй мозг» — веб-прототип v2.
Flask + SQLite. Роли: admin / architect / student (+agent сервис). API для агента.
Доска экспортируется в crm/board.md (формат Obsidian Kanban).
"""
import base64
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import secrets
import time
import urllib.error
import urllib.request
from zipfile import BadZipFile, ZipFile
from datetime import datetime, date, timedelta

import paramiko
import project_space
import review_check
from flask import Flask, request, jsonify, session, send_from_directory, send_file, Response
from werkzeug.security import generate_password_hash, check_password_hash

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("CRM_DATA_DIR") or SERVER_DIR))
os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "crm.db")
SECRET_PATH = os.path.join(DATA_DIR, "secret.key")
BOARD_PATH = (os.path.join(DATA_DIR, "board.md") if os.environ.get("CRM_DATA_DIR")
              else os.path.join(BASE, "crm", "board.md"))
# --- векторный слой (этап 3.6): индекс — отдельный файл agent-brain/index.db ----
KB_ROOT = os.path.join(BASE, "knowledge")
KB_INDEX_DB = os.path.join(BASE, "agent-brain", "index.db")
KB_REINDEX_LOG = os.path.join(BASE, "agent-brain", "reindex.log")
RUNTIME_DIR = os.path.join(BASE, "agent-runtime")
# путь к config.yaml для фонового indexer.py (None — config.yaml рядом с indexer.py;
# тесты подменяют на временный конфиг, чтобы не трогать боевой индекс)
KB_INDEXER_CONFIG = None
# --- чат: вложения пользователя (txt/doc/AutoCAD/картинки) ---------------------
CHAT_UPLOAD_DIR = os.path.join(DATA_DIR, "uploads", "chat")
CHAT_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
CHAT_EXTRACT_MAX_CHARS = 200_000   # полный извлечённый текст (защита от гигантских файлов)
CHAT_PREVIEW_CHARS = 8000          # краткий preview для истории/UI
MAX_ZIP_MEMBER_BYTES = 30 * 1024 * 1024  # защита от zip-бомб (docx/odt/xlsx)
CHAT_ATTACH_KINDS = {
    ".txt": "text", ".md": "text", ".csv": "text", ".tsv": "text", ".log": "text",
    ".json": "text", ".xml": "text", ".yaml": "text", ".yml": "text",
    ".doc": "doc", ".docx": "doc", ".rtf": "doc", ".odt": "doc", ".pdf": "doc",
    ".xlsx": "doc",
    ".lir": "cad", ".dwg": "cad", ".dxf": "cad", ".ifc": "cad",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image",
}

app = Flask(__name__)

if os.path.exists(SECRET_PATH):
    app.secret_key = open(SECRET_PATH, "rb").read()
else:
    key = secrets.token_bytes(32)
    with open(SECRET_PATH, "wb") as f:
        f.write(key)
    app.secret_key = key

_lock = threading.Lock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("""CREATE TABLE IF NOT EXISTS chat_attachments(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL DEFAULT 0,
    session_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    text_preview TEXT NOT NULL DEFAULT '',
    text_content TEXT NOT NULL DEFAULT '',
    extract_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
)""")
_acols = [r[1] for r in db.execute("PRAGMA table_info(chat_attachments)").fetchall()]
if "text_content" not in _acols:
    db.execute("ALTER TABLE chat_attachments ADD COLUMN text_content TEXT NOT NULL DEFAULT ''")
if "extract_note" not in _acols:
    db.execute("ALTER TABLE chat_attachments ADD COLUMN extract_note TEXT NOT NULL DEFAULT ''")
db.commit()


def q(sql, args=()):
    with _lock:
        cur = db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
        return [dict(r) for r in rows]


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def log_event(user_id, body):
    q("INSERT INTO events(user_id, body, created) VALUES(?,?,?)", (user_id, body, now()))


def init_db():
    with _lock:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            display TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','architect','student','agent')),
            password_hash TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tasks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            assignee_id INTEGER REFERENCES users(id),
            creator_id INTEGER REFERENCES users(id),
            status TEXT NOT NULL DEFAULT 'queue'
                CHECK(status IN ('queue','in_progress','review','done')),
            module TEXT DEFAULT '00',
            lesson_num TEXT DEFAULT '',
            due TEXT DEFAULT '',
            created TEXT NOT NULL,
            updated TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS comments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL REFERENCES tasks(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            body TEXT NOT NULL,
            created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS questions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL REFERENCES users(id),
            title TEXT NOT NULL,
            status TEXT DEFAULT 'opened',
            unread_agent INTEGER NOT NULL DEFAULT 1,
            unread_student INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER NOT NULL REFERENCES questions(id),
            user_id INTEGER NOT NULL REFERENCES users(id),
            body TEXT NOT NULL,
            created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            body TEXT NOT NULL,
            created TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_sessions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            role TEXT NOT NULL,
            started_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS chat_messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL REFERENCES chat_sessions(id),
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            tool_calls_json TEXT DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS help_pages(
            slug TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            content_md TEXT NOT NULL,
            updated_by INTEGER REFERENCES users(id),
            updated_at TEXT,
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS llm_providers(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            provider TEXT NOT NULL,
            base_url TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 0,
            models_json TEXT NOT NULL DEFAULT '[]',
            env_key TEXT
        );
        CREATE TABLE IF NOT EXISTS llm_roles(
            role TEXT PRIMARY KEY,
            model TEXT NOT NULL DEFAULT '',
            fallback_model TEXT NOT NULL DEFAULT ''
        );
        """)
        db.executescript(project_space.SCHEMA)
        if "stage" not in {r[1] for r in db.execute("PRAGMA table_info(project_reviews)")}:
            db.execute("ALTER TABLE project_reviews ADD COLUMN stage TEXT NOT NULL DEFAULT 'Координация разделов'")
        if "project_id" not in {r[1] for r in db.execute("PRAGMA table_info(chat_sessions)")}:
            db.execute("ALTER TABLE chat_sessions ADD COLUMN project_id INTEGER REFERENCES projects(id)")
        # миграции для уже существующей базы
        cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
        if "active" not in cols:
            db.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        if "tooltips_enabled" not in cols:
            db.execute("ALTER TABLE users ADD COLUMN tooltips_enabled INTEGER NOT NULL DEFAULT 1")
        tcols = [r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()]
        for column in ("review_spec", "review_report"):
            if column not in tcols:
                db.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "project_file_id" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN project_file_id INTEGER REFERENCES project_files(id)")
        if "operation" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN operation TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE TABLE IF NOT EXISTS engineering_jobs(
            task_id INTEGER PRIMARY KEY REFERENCES tasks(id), filename TEXT NOT NULL,
            source BLOB NOT NULL, layer TEXT NOT NULL, token TEXT, expires REAL,
            error TEXT, result BLOB)""")
        if "lesson_num" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN lesson_num TEXT DEFAULT ''")
        if "reminded" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN reminded INTEGER NOT NULL DEFAULT 0")
        if "overdue_flagged" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN overdue_flagged INTEGER NOT NULL DEFAULT 0")
        if "auto_approved" not in tcols:
            db.execute("ALTER TABLE tasks ADD COLUMN auto_approved INTEGER NOT NULL DEFAULT 0")
        qcols = [r[1] for r in db.execute("PRAGMA table_info(questions)").fetchall()]
        if "unread_agent" not in qcols:
            db.execute("ALTER TABLE questions ADD COLUMN unread_agent INTEGER NOT NULL DEFAULT 1")
        if "unread_student" not in qcols:
            db.execute("ALTER TABLE questions ADD COLUMN unread_student INTEGER NOT NULL DEFAULT 0")
        lcols = [r[1] for r in db.execute("PRAGMA table_info(llm_providers)").fetchall()]
        if lcols and "name" not in lcols:
            db.executescript("""
                ALTER TABLE llm_providers RENAME TO llm_providers_old;
                CREATE TABLE llm_providers(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    provider TEXT NOT NULL,
                    base_url TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    models_json TEXT NOT NULL DEFAULT '[]',
                    env_key TEXT
                );
                INSERT INTO llm_providers(name, provider, base_url, enabled, models_json, env_key)
                SELECT provider, provider, base_url, enabled, models_json,
                       CASE provider WHEN 'openai' THEN 'OPENAI_API_KEY'
                                     WHEN 'anthropic' THEN 'ANTHROPIC_API_KEY'
                                     ELSE NULL END
                FROM llm_providers_old;
                DROP TABLE llm_providers_old;
            """)
        db.commit()


def seed():
    if q1("SELECT COUNT(*) c FROM users")["c"] > 0:
        return
    users = [
        ("admin", "Администратор", "admin", "admin123"),
        ("architect", "Архитектор", "architect", "architect123"),
        ("agent", "Агент", "agent", "agent123"),
        ("student1", "Ученик 1", "student", "student123"),
        ("student2", "Ученик 2", "student", "student123"),
        ("student3", "Ученик 3", "student", "student123"),
    ]
    for u, d, r, p in users:
        q("INSERT INTO users(username,display,role,password_hash,active,created) VALUES(?,?,?,?,1,?)",
          (u, d, r, generate_password_hash(p), now()))
    sid = q1("SELECT id FROM users WHERE username='student1'")["id"]
    aid = q1("SELECT id FROM users WHERE username='agent'")["id"]
    tasks = [
        ("00-01. Зачем архитектору-конструктору ЛИРА", sid, "queue", "00", "01", "2026-12-20"),
        ("00-02. Три машины: что где находится", sid, "in_progress", "00", "02", "2026-12-21"),
        ("00-03. Настроить Obsidian Git и сделать первый push", sid, "review", "00", "03", "2026-12-22"),
        ("01-01. Балка на двух опорах: собрать схему", q1("SELECT id FROM users WHERE username='student2'")["id"], "queue", "01", "01", "2026-12-25"),
        ("00-01. Конспект «Зачем ЛИРА»", q1("SELECT id FROM users WHERE username='student3'")["id"], "done", "00", "01", "2026-12-19"),
    ]
    for t, a, s, m, ln, due in tasks:
        q("INSERT INTO tasks(title,description,assignee_id,creator_id,status,module,lesson_num,due,created,updated) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)",
          (t, "", a, aid, s, m, ln, due, now(), now()))
    log_event(aid, "CRM запущена: созданы стартовые задачи")


# --- markdown export ---------------------------------------------------------
STATUS_COL = {"queue": "Очередь", "in_progress": "В работе",
              "review": "На проверке", "done": "Готово"}


def export_board():
    lines = ["---", "kanban-plugin: basic", "---", ""]
    for st, name in STATUS_COL.items():
        lines.append(f"## {name}")
        lines.append("")
        rows = q("SELECT t.*, u.display disp FROM tasks t JOIN users u ON u.id=t.assignee_id "
                 "WHERE t.status=? ORDER BY t.due", (st,))
        for r in rows:
            due = f" 📅 {r['due']}" if r["due"] else ""
            mark = "x" if st == "done" else " "
            lines.append(f"- [{mark}] {r['title']}{due} — {r['disp']}")
        lines.append("")
    lines.append("%% kanban:settings")
    lines.append("```")
    lines.append('{"kanban-plugin":"basic"}')
    lines.append("```")
    lines.append("%%")
    os.makedirs(os.path.dirname(BOARD_PATH), exist_ok=True)
    with open(BOARD_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# --- helpers ------------------------------------------------------------------
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return q1("SELECT * FROM users WHERE id=?", (uid,))


def require_role(*roles):
    u = current_user()
    if not u:
        return None, jsonify({"error": "требуется вход"}), 401
    if roles and u["role"] not in roles:
        return None, jsonify({"error": "нет прав"}), 403
    return u, None, None


project_access = project_space.register(app, db, _lock, q, q1, require_role, now)


def task_full(task_id):
    t = q1("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        return None
    t["assignee"] = q1("SELECT id,username,display,role FROM users WHERE id=?", (t["assignee_id"],))
    t["creator"] = q1("SELECT id,username,display,role FROM users WHERE id=?", (t["creator_id"],))
    t["comments"] = q("SELECT c.*, u.display author, u.role FROM comments c "
                      "JOIN users u ON u.id=c.user_id WHERE c.task_id=? ORDER BY c.id", (task_id,))
    if t["operation"]:
        t["engineering"] = q1("SELECT filename, layer, error, result IS NOT NULL AS ready "
                              "FROM engineering_jobs WHERE task_id=?", (task_id,))
    return t


# --- auth ---------------------------------------------------------------------
@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    u = q1("SELECT * FROM users WHERE username=?", (data.get("username", ""),))
    if not u or not check_password_hash(u["password_hash"], data.get("password", "")):
        return jsonify({"error": "неверный логин или пароль"}), 401
    if not u["active"]:
        return jsonify({"error": "учётная запись отключена"}), 403
    if u["role"] == "agent" and request.headers.get("X-Client") == "web":
        return jsonify({"error": "сервисная учётка: вход только через API"}), 403
    session["uid"] = u["id"]
    return jsonify({"ok": True, "user": {"id": u["id"], "username": u["username"],
                                         "display": u["display"], "role": u["role"]}})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    u = current_user()
    if not u:
        return jsonify({"user": None})
    return jsonify({"user": {"id": u["id"], "username": u["username"],
                             "display": u["display"], "role": u["role"]}})


# --- tasks --------------------------------------------------------------------
@app.route("/api/tasks", methods=["GET"])
def api_tasks():
    u, err, code = require_role()
    if err:
        return err, code
    sql = ("SELECT t.*, u.display assignee_name, "
           "(j.task_id IS NOT NULL AND j.error IS NULL AND j.result IS NULL AND "
           "(j.token IS NULL OR j.expires < CAST(strftime('%s','now') AS INTEGER))) AS claimable "
           "FROM tasks t JOIN users u ON u.id=t.assignee_id LEFT JOIN engineering_jobs j ON t.id=j.task_id ")
    args = ()
    if u["role"] == "student":
        sql += "WHERE t.assignee_id=? "
        args = (u["id"],)
    rows = q(sql + "ORDER BY t.due, t.id", args)
    return jsonify({"tasks": rows})


@app.get("/api/tasks/assignees")
def task_assignees():
    _, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    return jsonify(users=q("SELECT id, display FROM users WHERE role='student' AND active=1 ORDER BY display"))


@app.route("/api/tasks", methods=["POST"])
def api_create_task():
    u, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    data = request.form if request.mimetype == "multipart/form-data" else request.get_json(silent=True) or {}
    operation = data.get("operation", "")
    if operation and operation not in ENGINEERING_TYPES:
        return jsonify(error="Неизвестная операция"), 400
    spec = data.get("review_spec") or ""
    if spec:
        if u["role"] not in ("architect", "admin") or operation:
            return jsonify(error="Условия сверки задаёт архитектор в обычной задаче"), 400
        try:
            review_check.expected(spec)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    fid = data.get("project_file_id") or None
    if operation:
        if fid:
            meta = q1("SELECT project,name FROM project_files WHERE id=?", (fid,))
            if not meta:
                return jsonify(error="Версия документа не найдена"), 404
            project_access(meta["project"])
            filename = meta["name"]
            source = q1("SELECT data FROM project_files WHERE id=?", (fid,))["data"]
        else:
            upload = request.files.get("source")
            filename = upload.filename if upload else ""
            source = upload.stream.read(CHAT_UPLOAD_MAX_BYTES + 1) if upload else b""
        if os.path.splitext(filename)[1].lower() not in ENGINEERING_TYPES[operation]:
            return jsonify(error="Приложите исходный файл нужного формата"), 400
        if not 0 < len(source) <= CHAT_UPLOAD_MAX_BYTES:
            return jsonify(error="Требуется непустой файл до 20 МиБ"), 400
    elif fid:
        return jsonify(error="Укажите инженерную операцию"), 400
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "нужен заголовок"}), 400
    assignee_id = data.get("assignee_id")
    assignee = q1("SELECT * FROM users WHERE id=?", (assignee_id,)) if assignee_id else None
    if operation or (spec and assignee_id == "agent"):
        assignee = q1("SELECT * FROM users WHERE role='agent' AND active=1 ORDER BY id LIMIT 1")
        assignee_id = assignee["id"] if assignee else None
    if not assignee:
        return jsonify({"error": "выберите исполнителя"}), 400
    status = data.get("status") if data.get("status") in STATUS_COL else "queue"
    if spec and status in ("review", "done"):
        return jsonify(error="Перед согласованием требуется проверка ведомости"), 400
    if operation:
        status = "queue"
    with _lock, db:
        tid = db.execute(
            "INSERT INTO tasks(title,description,assignee_id,creator_id,status,module,lesson_num,due,created,updated,operation,project_file_id,review_spec) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (title, data.get("description", ""), assignee_id, u["id"], status, data.get("module", "00"),
             data.get("lesson_num", ""), data.get("due", ""), now(), now(), operation, fid, spec)).lastrowid
        if operation:
            db.execute("INSERT INTO engineering_jobs(task_id,filename,source,layer) VALUES(?,?,?,?)",
                       (tid, os.path.basename(filename), source, data.get("layer", "").strip()))
    log_event(u["id"], f"создал задачу «{title}» для {assignee['display']}")
    export_board()
    return jsonify({"ok": True, "id": tid}), 201


@app.route("/api/tasks/<int:tid>", methods=["GET"])
def api_task_get(tid):
    u, err, code = require_role()
    if err:
        return err, code
    t = task_full(tid)
    if not t:
        return jsonify({"error": "задача не найдена"}), 404
    if u["role"] == "student" and t["assignee_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    return jsonify({"task": t})


@app.route("/api/tasks/<int:tid>/move", methods=["POST"])
def api_task_move(tid):
    u, err, code = require_role()
    if err:
        return err, code
    t = q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        return jsonify({"error": "задача не найдена"}), 404
    new = (request.get_json(silent=True) or {}).get("to")
    if new not in STATUS_COL:
        return jsonify({"error": "неверный статус"}), 400
    if t["operation"] and (t["status"], new) != ("review", "done"):
        return jsonify(error="Ход инженерной задачи определяет обработчик. Для повторного запуска откройте карточку."), 409
    if u["role"] == "student":
        if t["assignee_id"] != u["id"]:
            return jsonify({"error": "нет прав"}), 403
        if (t["status"], new) not in (("queue", "in_progress"), ("in_progress", "review")):
            return jsonify({"error": "недоступный переход"}), 403
    else:
        if new == "done" and t["status"] != "review":
            return jsonify({"error": "в «Готово» можно только с «На проверке»"}), 400
    if t["review_spec"]:
        report = t["review_report"] if new == "done" else ""
        if new == "review":
            report = (request.get_json(silent=True) or {}).get("review_report")
            try:
                review_check.verify(t["review_spec"], report)
            except ValueError as exc:
                return jsonify(error=str(exc)), 422
        with _lock, db:
            changed = db.execute("UPDATE tasks SET status=?,updated=?,review_report=? WHERE id=? AND status=?",
                                 (new, now(), report, tid, t["status"])).rowcount
            if not changed:
                return jsonify(error="Статус изменился, обновите карточку"), 409
    else:
        q("UPDATE tasks SET status=?, updated=? WHERE id=?", (new, now(), tid))
    log_event(u["id"], f"задача «{t['title']}» → {STATUS_COL[new]}")
    export_board()
    return jsonify({"ok": True, "task": task_full(tid)})


@app.route("/api/tasks/<int:tid>/comments", methods=["POST"])
def api_task_comment(tid):
    u, err, code = require_role()
    if err:
        return err, code
    t = q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        return jsonify({"error": "задача не найдена"}), 404
    if u["role"] == "student" and t["assignee_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    body = (request.get_json(silent=True) or {}).get("body", "").strip()
    if not body:
        return jsonify({"error": "пустой комментарий"}), 400
    q("INSERT INTO comments(task_id,user_id,body,created) VALUES(?,?,?,?)", (tid, u["id"], body, now()))
    log_event(u["id"], f"комментарий к задаче «{t['title']}»")
    return jsonify({"ok": True, "task": task_full(tid)})


ENGINEERING_TYPES = {"remarks": {".zip"}, "revisions": {".zip"}, "lira": {".lir"}, "cad": {".dwg", ".dxf"}}
ENGINEERING_RESULTS = {"remarks": "remarks-check.zip", "revisions": "revision-audit.zip", "lira": "displacements.xlsx", "cad": "objects.csv"}


def valid_engineering_result(operation, data):
    if operation == "cad":
        try:
            header = data.split(b"\n", 1)[0].decode("utf-8-sig").strip()
            return next(csv.reader([header])) == ["handle", "layer", "type", "units", "geometry_json"]
        except (ValueError, csv.Error, StopIteration):
            return False
    try:
        with ZipFile(io.BytesIO(data)) as book:
            if operation in ("remarks", "revisions"):
                required = {"Ведомость редакций.csv", "Первые листы.pdf", "Запрос ГИП.txt", "Сопоставление страниц.csv"}
                pdf = "Первые листы.pdf"
                if operation == "remarks":
                    pdf = "Листы.pdf"
                    required = {"Контроль замечаний.csv", "Вопросы конструктору.txt", pdf}
                return (len(book.infolist()) == len(required) and set(book.namelist()) == required
                        and all(0 < f.file_size <= 32 * 1024**2 for f in book.infolist())
                        and book.testzip() is None and book.read(pdf).startswith(b"%PDF-"))
            sheet = book.getinfo("worksheets/sheet1.xml")
            return 0 < sheet.file_size <= 32 * 1024 * 1024 and bool(book.read(sheet))
    except (BadZipFile, KeyError, OSError, RuntimeError, ValueError):
        return False


@app.get("/api/tasks/<int:tid>/file/<kind>")
def engineering_file(tid, kind):
    user, err, code = require_role()
    if err:
        return err, code
    if kind not in ("source", "result"):
        return jsonify(error="Файл не найден"), 404
    row = q1(f"SELECT j.{kind} AS data,j.filename,t.operation FROM engineering_jobs j "
             "JOIN tasks t ON t.id=j.task_id WHERE t.id=? AND (?<>'student' OR t.assignee_id=?)",
             (tid, user["role"], user["id"]))
    if not row or row["data"] is None:
        return jsonify(error="Файл не найден"), 404
    name = row["filename"] if kind == "source" else ENGINEERING_RESULTS[row["operation"]]
    if request.args.get("preview") == "1":
        return project_space.preview_attachment(name, row["data"])
    return send_file(io.BytesIO(row["data"]), download_name=name, as_attachment=True)


@app.post("/api/tasks/<int:tid>/engineering/claim")
def engineering_claim(tid):
    user, err, code = require_role("agent")
    if err:
        return err, code
    token = secrets.token_hex(24)
    with _lock, db:
        changed = db.execute("UPDATE engineering_jobs SET token=?, expires=? WHERE task_id=? "
                             "AND error IS NULL AND result IS NULL AND (token IS NULL OR expires<?) "
                             "AND EXISTS(SELECT 1 FROM tasks WHERE id=? AND status IN ('queue','in_progress'))",
                             (token, time.time()+600, tid, time.time(), tid)).rowcount
        if not changed:
            return jsonify(error="Задача уже взята или завершена"), 409
        db.execute("UPDATE tasks SET status='in_progress', updated=? WHERE id=?", (now(), tid))
        job = db.execute("SELECT filename,layer FROM engineering_jobs WHERE task_id=?", (tid,)).fetchone()
    export_board()
    return jsonify(token=token, **dict(job))


@app.post("/api/tasks/<int:tid>/engineering/finish")
def engineering_finish(tid):
    user, err, code = require_role("agent")
    if err:
        return err, code
    error = request.form.get("error", "").strip()[:1000]
    summary = request.form.get("summary", "").strip()[:4000]
    upload = request.files.get("result")
    result = upload.stream.read(CHAT_UPLOAD_MAX_BYTES+1) if upload else None
    if not error and (not result or len(result)>CHAT_UPLOAD_MAX_BYTES or not summary):
        return jsonify(error="Требуются результат до 20 МиБ и итог операции"), 400
    task = q1("SELECT operation FROM tasks WHERE id=?", (tid,))
    if not error and (not task or not valid_engineering_result(task["operation"], result)):
        return jsonify(error="Неверный формат результата операции"), 400
    with _lock, db:
        changed = db.execute("UPDATE engineering_jobs SET token=NULL,expires=NULL,error=?,result=? "
                             "WHERE task_id=? AND token=?",
                             (error or None, None if error else result, tid, request.form.get("token"))).rowcount
        if not changed:
            return jsonify(error="Попытка устарела"), 409
        db.execute("UPDATE tasks SET status=?,updated=? WHERE id=?",
                   ("in_progress" if error else "review", now(), tid))
        db.execute("INSERT INTO comments(task_id,user_id,body,created) VALUES(?,?,?,?)",
                   (tid,user["id"],error or summary,now()))
    export_board()
    return jsonify(ok=True)


@app.post("/api/tasks/<int:tid>/engineering/retry")
def engineering_retry(tid):
    _, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    with _lock, db:
        if not db.execute("UPDATE engineering_jobs SET error=NULL WHERE task_id=? AND error IS NOT NULL",
                          (tid,)).rowcount:
            return jsonify(error="Повтор доступен после ошибки"), 409
        db.execute("UPDATE tasks SET status='queue', updated=? WHERE id=?", (now(),tid))
    export_board()
    return jsonify(ok=True)


# --- dashboard -----------------------------------------------------------------
@app.route("/api/dashboard")
def api_dashboard():
    u, err, code = require_role()
    if err:
        return err, code
    if u["role"] == "student":
        student_filter = "AND assignee_id=%d" % u["id"]
        student_ids = [u["id"]]
    else:
        student_filter = ""
        student_ids = [r["id"] for r in q("SELECT id FROM users WHERE role='student'")]
    counts = {}
    for st in STATUS_COL:
        counts[st] = q1(f"SELECT COUNT(*) c FROM tasks WHERE status='{st}' {student_filter}")["c"]
    overdue = q1(f"SELECT COUNT(*) c FROM tasks WHERE due<>'' AND due<date('now') "
                 f"AND status IN ('queue','in_progress','review') {student_filter}")["c"]
    students = []
    for sid in student_ids:
        s = q1("SELECT * FROM users WHERE id=?", (sid,))
        total = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=?", (sid,))["c"]
        done = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=? AND status='done'", (sid,))["c"]
        review = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=? AND status='review'", (sid,))["c"]
        students.append({"id": sid, "display": s["display"], "total": total, "done": done,
                         "review": review,
                         "progress": round(done * 100 / total) if total else 0})
    events = q("SELECT e.*, u.display author FROM events e LEFT JOIN users u ON u.id=e.user_id "
               "ORDER BY e.id DESC LIMIT 10")
    unread_q = q1("SELECT COUNT(*) c FROM questions WHERE unread_agent=1")["c"] if u["role"] != "student" \
        else q1("SELECT COUNT(*) c FROM questions WHERE student_id=? AND unread_student=1", (u["id"],))["c"]
    return jsonify({"counts": counts, "overdue": overdue, "students": students,
                    "events": events, "unread_questions": unread_q})


# --- questions -----------------------------------------------------------------
@app.route("/api/questions", methods=["GET"])
def api_questions():
    u, err, code = require_role()
    if err:
        return err, code
    if u["role"] == "student":
        rows = q("SELECT * FROM questions WHERE student_id=? ORDER BY id DESC", (u["id"],))
        for r in rows:
            r["student_name"] = u["display"]
            r["unread"] = r["unread_student"]
    else:
        rows = q("SELECT q.*, s.display student_name FROM questions q "
                 "JOIN users s ON s.id=q.student_id ORDER BY q.id DESC")
        for r in rows:
            r["unread"] = r["unread_agent"]
    return jsonify({"questions": rows})


@app.route("/api/questions", methods=["POST"])
def api_question_create():
    u, err, code = require_role("student")
    if err:
        return err, code
    title = (request.get_json(silent=True) or {}).get("title", "").strip()
    if not title:
        return jsonify({"error": "нужна тема вопроса"}), 400
    q("INSERT INTO questions(student_id,title,status,unread_agent,unread_student,created) "
      "VALUES(?,?,'opened',1,0,?)", (u["id"], title, now()))
    qid = q1("SELECT last_insert_rowid() id")["id"]
    log_event(u["id"], f"задал вопрос: {title}")
    # Автоответ из FAQ — работает без участия агента
    s = get_settings()
    if s.get("faq_enabled") == "1":
        try:
            faq = json.loads(s.get("faq") or "[]")
        except Exception:
            faq = []
        low = title.lower()
        for item in faq:
            if any(k.lower() in low for k in item.get("keywords", [])):
                bot = bot_user()
                if bot:
                    q("INSERT INTO messages(question_id,user_id,body,created) VALUES(?,?,?,?)",
                      (qid, bot["id"], item["answer"], now()))
                    q("UPDATE questions SET status='answered', unread_agent=0, unread_student=1 WHERE id=?", (qid,))
                    log_event(bot["id"], f"[авто] FAQ-ответ на вопрос «{title}»")
                break
    return jsonify({"ok": True}), 201


@app.route("/api/questions/<int:qid>/messages", methods=["GET"])
def api_question_messages(qid):
    u, err, code = require_role()
    if err:
        return err, code
    qq = q1("SELECT * FROM questions WHERE id=?", (qid,))
    if not qq:
        return jsonify({"error": "вопрос не найден"}), 404
    if u["role"] == "student" and qq["student_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    msgs = q("SELECT m.*, u.display author, u.role FROM messages m JOIN users u ON u.id=m.user_id "
             "WHERE m.question_id=? ORDER BY m.id", (qid,))
    if u["role"] == "student":
        q("UPDATE questions SET unread_student=0 WHERE id=?", (qid,))
    else:
        q("UPDATE questions SET unread_agent=0 WHERE id=?", (qid,))
    return jsonify({"question": qq, "messages": msgs})


@app.route("/api/questions/<int:qid>/messages", methods=["POST"])
def api_question_reply(qid):
    u, err, code = require_role()
    if err:
        return err, code
    qq = q1("SELECT * FROM questions WHERE id=?", (qid,))
    if not qq:
        return jsonify({"error": "вопрос не найден"}), 404
    if u["role"] == "student" and qq["student_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    body = (request.get_json(silent=True) or {}).get("body", "").strip()
    if not body:
        return jsonify({"error": "пустое сообщение"}), 400
    q("INSERT INTO messages(question_id,user_id,body,created) VALUES(?,?,?,?)",
      (qid, u["id"], body, now()))
    if u["role"] == "student":
        q("UPDATE questions SET status='opened', unread_agent=1, unread_student=0 WHERE id=?", (qid,))
    else:
        q("UPDATE questions SET status='answered', unread_agent=0, unread_student=1 WHERE id=?", (qid,))
    log_event(u["id"], f"сообщение в вопросе «{qq['title']}»")
    return jsonify({"ok": True})


@app.route("/api/questions/<int:qid>/close", methods=["POST"])
def api_question_close(qid):
    u, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    qq = q1("SELECT * FROM questions WHERE id=?", (qid,))
    if not qq:
        return jsonify({"error": "вопрос не найден"}), 404
    q("UPDATE questions SET status='closed', unread_agent=0 WHERE id=?", (qid,))
    log_event(u["id"], f"закрыл вопрос «{qq['title']}»")
    return jsonify({"ok": True})


# --- users (админка) ------------------------------------------------------------
@app.route("/api/users", methods=["GET"])
def api_users():
    u, err, code = require_role("admin", "agent")
    if err:
        return err, code
    rows = q("SELECT id, username, display, role, active, created FROM users ORDER BY id")
    for r in rows:
        r["tasks_total"] = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=?", (r["id"],))["c"]
        r["tasks_done"] = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=? AND status='done'", (r["id"],))["c"]
    return jsonify({"users": rows})


@app.route("/api/users", methods=["POST"])
def api_user_create():
    u, err, code = require_role("admin")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    display = (data.get("display") or username).strip()
    role = (data.get("role") or "student").strip()
    if role not in ("architect", "student"):
        return jsonify({"error": "роль должна быть architect или student "
                                 "(admin строго один, agent — сервисный)"}), 400
    password = data.get("password") or ""
    if not username or len(password) < 6:
        return jsonify({"error": "нужны логин и пароль от 6 символов"}), 400
    if q1("SELECT id FROM users WHERE username=?", (username,)):
        return jsonify({"error": "такой логин уже есть"}), 409
    q("INSERT INTO users(username,display,role,password_hash,active,created) VALUES(?,?,?,?,1,?)",
      (username, display, role, generate_password_hash(password), now()))
    log_event(u["id"], f"добавил пользователя {username} ({role})")
    return jsonify({"ok": True}), 201


@app.route("/api/users/<int:uid>", methods=["PUT"])
def api_user_update(uid):
    u, err, code = require_role("admin")
    if err:
        return err, code
    target = q1("SELECT * FROM users WHERE id=?", (uid,))
    if not target:
        return jsonify({"error": "пользователь не найден"}), 404
    data = request.get_json(silent=True) or {}
    new_role = data.get("role", target["role"])
    if new_role not in ("admin", "architect", "student", "agent"):
        return jsonify({"error": "неверная роль"}), 400
    if new_role == "admin" and target["role"] != "admin":
        return jsonify({"error": "admin строго один — нельзя назначить второго"}), 400
    if new_role != "admin" and target["role"] == "admin":
        admins = q1("SELECT COUNT(*) c FROM users WHERE role='admin'")["c"]
        if admins <= 1:
            return jsonify({"error": "нельзя снять роль с единственного администратора"}), 400
    display = (data.get("display") or target["display"]).strip()
    q("UPDATE users SET role=?, display=? WHERE id=?", (new_role, display, uid))
    log_event(u["id"], f"обновил пользователя {target['username']}: роль={new_role}")
    return jsonify({"ok": True})


@app.route("/api/users/<int:uid>/password", methods=["POST"])
def api_user_password(uid):
    u, err, code = require_role("admin")
    if err:
        return err, code
    target = q1("SELECT * FROM users WHERE id=?", (uid,))
    if not target:
        return jsonify({"error": "пользователь не найден"}), 404
    pw = (request.get_json(silent=True) or {}).get("password", "")
    if len(pw) < 6:
        return jsonify({"error": "пароль от 6 символов"}), 400
    q("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pw), uid))
    log_event(u["id"], f"сбросил пароль для {target['username']}")
    return jsonify({"ok": True})


@app.route("/api/users/<int:uid>/active", methods=["POST"])
def api_user_active(uid):
    u, err, code = require_role("admin")
    if err:
        return err, code
    target = q1("SELECT * FROM users WHERE id=?", (uid,))
    if not target:
        return jsonify({"error": "пользователь не найден"}), 404
    if uid == u["id"]:
        return jsonify({"error": "нельзя отключить самого себя"}), 400
    active = 1 if (request.get_json(silent=True) or {}).get("active") else 0
    q("UPDATE users SET active=? WHERE id=?", (active, uid))
    log_event(u["id"], f"{'включил' if active else 'отключил'} пользователя {target['username']}")
    return jsonify({"ok": True})


@app.route("/api/users/<int:uid>", methods=["DELETE"])
def api_user_delete(uid):
    u, err, code = require_role("admin")
    if err:
        return err, code
    target = q1("SELECT * FROM users WHERE id=?", (uid,))
    if not target:
        return jsonify({"error": "пользователь не найден"}), 404
    if uid == u["id"]:
        return jsonify({"error": "нельзя удалить самого себя"}), 400
    tasks_n = q1("SELECT COUNT(*) c FROM tasks WHERE assignee_id=?", (uid,))["c"]
    qs_n = q1("SELECT COUNT(*) c FROM questions WHERE student_id=?", (uid,))["c"]
    if tasks_n or qs_n:
        return jsonify({"error": f"у пользователя {tasks_n} задач и {qs_n} вопросов — переназначьте или закройте их"}), 409
    q("DELETE FROM users WHERE id=?", (uid,))
    log_event(u["id"], f"удалил пользователя {target['username']}")
    return jsonify({"ok": True})


# --- course --------------------------------------------------------------------
CLASSES = [
    {"cls": "1", "title": "Фундамент", "chapters": [
        {"module": "00", "title": "Введение", "lessons": [
            ("01", "Зачем архитектору-конструктору ЛИРА"),
            ("02", "Три машины: что где находится"),
            ("03", "Obsidian и git: конспекты и синхронизация")]},
        {"module": "01", "title": "Основы строительной механики", "lessons": [
            ("01", "Балка на двух опорах"), ("02", "Рама"), ("03", "Ферма"), ("04", "Плита")]},
    ]},
    {"cls": "2", "title": "ЛИРА: моделирование и расчёт", "chapters": [
        {"module": "02", "title": "LIRA-CAD: моделирование", "lessons": [
            ("01", "Оси и этажи"), ("02", "Стены и проёмы"), ("03", "Колонны и балки"),
            ("04", "Перекрытия"), ("05", "Сборка здания")]},
        {"module": "03", "title": "Нагрузки и сочетания (РСУ)", "lessons": [
            ("01", "Виды нагрузок"), ("02", "РСУ")]},
        {"module": "04", "title": "LIRA-FEM: расчёт ЖБК", "lessons": [
            ("01", "Армирование плиты"), ("02", "Армирование колонны"), ("03", "Армирование стены")]},
    ]},
    {"cls": "3", "title": "Проектная практика", "chapters": [
        {"module": "05", "title": "Фундаменты и грунт", "lessons": [
            ("01", "Плитный фундамент")]},
        {"module": "06", "title": "Дипломный проект: комплекс зданий", "lessons": []},
    ]},
]


def lesson_status_for(student_id, module, num):
    t = q1("SELECT * FROM tasks WHERE assignee_id=? AND module=? AND lesson_num=? "
           "ORDER BY id DESC LIMIT 1", (student_id, module, num))
    return t


def course_structure():
    """Структура курса: пользовательская из настроек, иначе встроенная."""
    s = get_settings()
    try:
        custom = json.loads(s.get("course_custom") or "[]")
        if custom:
            return custom
    except Exception:
        pass
    return json.loads(json.dumps(CLASSES))


@app.route("/api/course")
def api_course():
    u, err, code = require_role()
    if err:
        return err, code
    students = q("SELECT id, display FROM users WHERE role='student' ORDER BY id")
    if u["role"] == "student":
        view_id = u["id"]
    else:
        view_id = request.args.get("student_id", type=int) or (students[0]["id"] if students else None)
    out = []
    for c in course_structure():
        chapters = []
        cls_done = cls_total = 0
        for ch in c["chapters"]:
            lessons = []
            ch_done = ch_total = 0
            for num, title in ch["lessons"]:
                t = lesson_status_for(view_id, ch["module"], num) if view_id else None
                if t:
                    ch_total += 1
                    if t["status"] == "done":
                        ch_done += 1
                lessons.append({"num": num, "title": f"{ch['module']}-{num}. {title}",
                                "status": t["status"] if t else None,
                                "task_id": t["id"] if t else None})
            chapters.append({"module": ch["module"], "title": ch["title"], "lessons": lessons,
                             "done": ch_done, "total": ch_total})
            cls_done += ch_done
            cls_total += ch_total
        out.append({"cls": c["cls"], "title": c["title"], "chapters": chapters,
                    "done": cls_done, "total": cls_total})
    return jsonify({"classes": out, "students": students, "view_id": view_id})


@app.route("/api/course/add", methods=["POST"])
def api_course_add():
    u, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    kind = data.get("type")
    struct = course_structure()
    if kind == "class":
        title = (data.get("title") or "").strip()
        if not title:
            return jsonify({"error": "нужно название класса"}), 400
        cls = str(max([int(c.get("cls", 0)) for c in struct] or [0]) + 1)
        struct.append({"cls": cls, "title": title, "chapters": []})
    elif kind == "chapter":
        cls, module, title = data.get("cls", ""), (data.get("module") or "").strip(), (data.get("title") or "").strip()
        c = next((x for x in struct if str(x.get("cls")) == str(cls)), None)
        if not c or not module or not title:
            return jsonify({"error": "нужны класс, номер и название главы"}), 400
        if any(ch["module"] == module for ch in c["chapters"]):
            return jsonify({"error": "глава с таким номером уже есть"}), 409
        c["chapters"].append({"module": module, "title": title, "lessons": []})
    elif kind == "lesson":
        cls, module, num, title = (data.get("cls", ""), data.get("module", ""),
                                   (data.get("num") or "").strip(), (data.get("title") or "").strip())
        c = next((x for x in struct if str(x.get("cls")) == str(cls)), None)
        ch = next((x for x in c["chapters"] if x["module"] == module), None) if c else None
        if not ch or not num or not title:
            return jsonify({"error": "нужны класс, глава, номер и название урока"}), 400
        if any(l[0] == num for l in ch["lessons"]):
            return jsonify({"error": "урок с таким номером уже есть"}), 409
        ch["lessons"].append([num, title])
    else:
        return jsonify({"error": "неизвестный тип"}), 400
    set_settings({"course_custom": json.dumps(struct, ensure_ascii=False)})
    log_event(u["id"], f"[авто] структура курса: добавлен {kind}")
    return jsonify({"ok": True}), 201


@app.route("/api/course/remove", methods=["POST"])
def api_course_remove():
    u, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    kind = data.get("type")
    struct = course_structure()
    if kind == "class":
        struct = [x for x in struct if str(x.get("cls")) != str(data.get("cls"))]
    elif kind == "chapter":
        for c in struct:
            if str(c.get("cls")) == str(data.get("cls")):
                c["chapters"] = [x for x in c["chapters"] if x["module"] != data.get("module")]
    elif kind == "lesson":
        for c in struct:
            if str(c.get("cls")) == str(data.get("cls")):
                for ch in c["chapters"]:
                    if ch["module"] == data.get("module"):
                        ch["lessons"] = [l for l in ch["lessons"] if l[0] != data.get("num")]
    else:
        return jsonify({"error": "неизвестный тип"}), 400
    set_settings({"course_custom": json.dumps(struct, ensure_ascii=False)})
    log_event(u["id"], f"[авто] структура курса: удалён {kind}")
    return jsonify({"ok": True})


@app.route("/api/course/assign", methods=["POST"])
def api_course_assign():
    u, err, code = require_role("admin", "architect", "agent")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    sid = data.get("student_id")
    module = data.get("module")
    num = data.get("lesson_num")
    title = data.get("title")
    student = q1("SELECT * FROM users WHERE id=? AND role='student'", (sid,))
    if not student or not title:
        return jsonify({"error": "нужны ученик и урок"}), 400
    if lesson_status_for(sid, module, num):
        return jsonify({"error": "урок уже назначен этому ученику"}), 409
    q("INSERT INTO tasks(title,description,assignee_id,creator_id,status,module,lesson_num,due,created,updated) "
      "VALUES(?,?,?,?,'queue',?,?,'',?,?)",
      (title, "Урок курса. Изучить материал и выполнить практическое задание.",
       sid, u["id"], module, num, now(), now()))
    log_event(u["id"], f"назначил урок «{title}» → {student['display']}")
    export_board()
    return jsonify({"ok": True}), 201


# --- settings & automation ------------------------------------------------------
DEFAULT_SETTINGS = {
    "gitea_url": "",
    "gitea_token": "",
    "gitea_repo": "",
    "gitea_branch": "main",
    "gitea_auto_push": "1",
    "reminders_enabled": "1",
    "reminder_hours": "24",
    "overdue_flag_enabled": "1",
    "auto_approve_enabled": "0",
    "auto_approve_hours": "48",
    "faq_enabled": "1",
    "faq": json.dumps([
        {"keywords": ["obsidian", "git"], "answer": "Автоответ: в настройках Obsidian Git проверь токен Gitea (вкладка Authentication) и адрес репозитория. После этого нажми Pull, затем Push."},
        {"keywords": ["сетка осей", "оси"], "answer": "Автоответ: в САПФИР раздел «Сетка осей»: задай шаг по X и Y (например, 6000 мм), затем «Создать оси»."},
        {"keywords": ["шарнир"], "answer": "Автоответ: шарнир задаётся в свойствах узла/стержня: назначь связи в узле или концевые шарниры стержня."},
    ], ensure_ascii=False),
    "ws_host": "",
    "ws_ssh_user": "",
    "ws_ssh_port": "22",
    "ws_auth": "password",
    "ws_password": "",
    "ws_key": "",
    "m3_host": "",
    "m3_ssh_user": "",
    "m3_ssh_port": "22",
    "m3_auth": "password",
    "m3_password": "",
    "m3_key": "",
    "vm_profiles": json.dumps([
        {"name": "lira", "label": "ЛИРА: Windows максимум",
         "memory": 40960, "cpus": 10, "desc": "40 ГБ / 10 vCPU — расчёты комплексов, AutoCAD"},
        {"name": "balanced", "label": "Сбалансированный",
         "memory": 32768, "cpus": 8, "desc": "32 ГБ / 8 vCPU — ЛИРА + Mint с запасом"},
        {"name": "agent3d", "label": "Агент/3D: Mint максимум",
         "memory": 16384, "cpus": 4, "desc": "16 ГБ / 4 vCPU в Windows — остальное Mint: Blender/NVIDIA, локальная LLM"},
    ], ensure_ascii=False),
    "vm_current": "lira",
    "course_custom": "[]",
    "show_tooltips_global": "1",
    "chat_runtime_enabled": "0",
    "sync_interval_min": "5",
}


def get_settings():
    rows = q("SELECT key, value FROM settings")
    merged = dict(DEFAULT_SETTINGS)
    for r in rows:
        merged[r["key"]] = r["value"]
    return merged


def set_settings(data):
    for k, v in data.items():
        if k in DEFAULT_SETTINGS:
            q("INSERT INTO settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))


def bot_user():
    return (q1("SELECT id FROM users WHERE role='agent' AND active=1 ORDER BY id LIMIT 1")
            or q1("SELECT id FROM users WHERE role='admin' AND active=1 ORDER BY id LIMIT 1"))


def gitea_api(url, token, method, path, payload=None):
    req = urllib.request.Request(url.rstrip("/") + path,
                                 data=json.dumps(payload).encode() if payload is not None else None,
                                 headers={"Authorization": "token " + token,
                                          "Content-Type": "application/json"},
                                 method=method)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def gitea_push_board(settings=None):
    s = settings or get_settings()
    url, token, repo = s.get("gitea_url", "").strip(), s.get("gitea_token", "").strip(), s.get("gitea_repo", "").strip()
    branch = s.get("gitea_branch", "main").strip() or "main"
    if not (url and token and repo):
        return False, "Gitea не настроен (url/token/repo)"
    with open(BOARD_PATH, encoding="utf-8") as f:
        content = f.read()
    b64 = base64.b64encode(content.encode()).decode()
    path = f"/api/v1/repos/{repo}/contents/crm/board.md"
    sha = None
    try:
        data = gitea_api(url, token, "GET", path)
        sha = data.get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"Gitea GET: {e.code}"
    payload = {"message": "CRM: автосинхронизация доски", "content": b64, "branch": branch}
    if sha:
        payload["sha"] = sha
    try:
        gitea_api(url, token, "PUT", path, payload)
        return True, "ok"
    except urllib.error.HTTPError as e:
        return False, f"Gitea PUT: {e.code} {e.read()[:200]}"


def run_automation():
    """Все правила выполняются раз в 60 секунд, без участия человека."""
    s = get_settings()
    bot = bot_user()
    today = date.today()
    agent_id = bot["id"] if bot else None

    # 1. Напоминания о дедлайнах
    if s.get("reminders_enabled") == "1":
        horizon = (today + timedelta(hours=int(s.get("reminder_hours", "24") or 24))).isoformat()
        rows = q("SELECT * FROM tasks WHERE reminded=0 AND due<>'' AND due<=? "
                 "AND status IN ('queue','in_progress')", (horizon,))
        for t in rows:
            if agent_id:
                q("INSERT INTO comments(task_id,user_id,body,created) VALUES(?,?,?,?)",
                  (t["id"], agent_id,
                   f"🔔 Автонапоминание: срок задачи — {t['due']}. Переведи её в работу и на проверку.",
                   now()))
            q("UPDATE tasks SET reminded=1 WHERE id=?", (t["id"],))
            log_event(agent_id, f"[авто] напоминание по задаче «{t['title']}» (срок {t['due']})")

    # 2. Флаги просрочки
    if s.get("overdue_flag_enabled") == "1":
        rows = q("SELECT * FROM tasks WHERE overdue_flagged=0 AND due<>'' AND due<? "
                 "AND status IN ('queue','in_progress','review')", (today.isoformat(),))
        for t in rows:
            q("UPDATE tasks SET overdue_flagged=1 WHERE id=?", (t["id"],))
            log_event(agent_id, f"[авто] просрочено: «{t['title']}» (дедлайн {t['due']})")

    # 3. Авто-приёмка задач на проверке
    if s.get("auto_approve_enabled") == "1":
        hours = int(s.get("auto_approve_hours", "48") or 48)
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
        rows = q("SELECT * FROM tasks WHERE status='review' AND operation='' AND review_spec='' AND updated<=?", (cutoff,))
        for t in rows:
            q("UPDATE tasks SET status='done', auto_approved=1, updated=? WHERE id=?", (now(), t["id"]))
            log_event(agent_id, f"[авто] задача «{t['title']}» принята автоматически "
                                f"(была на проверке > {hours} ч)")
            export_board()

    # 4. Gitea-синхронизация доски
    if s.get("gitea_auto_push") == "1" and s.get("gitea_url") and s.get("gitea_token"):
        try:
            with open(BOARD_PATH, encoding="utf-8") as f:
                h = hashlib.md5(f.read().encode()).hexdigest()
            hash_file = os.path.join(DATA_DIR, ".board_sync_hash")
            old = open(hash_file).read() if os.path.exists(hash_file) else ""
            if h != old:
                ok, msg = gitea_push_board(s)
                if ok:
                    with open(hash_file, "w") as f:
                        f.write(h)
                    log_event(agent_id, "[авто] доска отправлена в Gitea")
        except Exception as e:
            log_event(agent_id, f"[авто] ошибка синхронизации Gitea: {e}")


def scheduler_loop():
    while True:
        try:
            run_automation()
        except Exception as e:
            print("automation error:", e)
        time.sleep(60)


def ssh_connect(s):
    """Подключение по SSH через paramiko. s — настройки цели (ws_*/m3_*)."""
    host = s.get("host", "").strip()
    port = int(s.get("port", "22") or 22)
    user = s.get("user", "").strip()
    if not (host and user):
        raise ValueError("заполните хост и пользователя")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    if s.get("auth") == "key":
        key_text = s.get("key", "")
        if not key_text:
            raise ValueError("вставьте приватный ключ")
        import io
        key = None
        for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
            try:
                key = cls.from_private_key(io.StringIO(key_text))
                break
            except Exception:
                continue
        if key is None:
            raise ValueError("не удалось разобрать ключ (нужен OpenSSH-формат)")
        client.connect(host, port=port, username=user, pkey=key,
                       look_for_keys=False, allow_agent=False, timeout=10)
    else:
        client.connect(host, port=port, username=user,
                       password=s.get("password", ""),
                       look_for_keys=False, allow_agent=False, timeout=10)
    return client


def ssh_target(target):
    s = get_settings()
    if target == "m3":
        return {"host": s.get("m3_host", ""), "port": s.get("m3_ssh_port", "22"),
                "user": s.get("m3_ssh_user", ""), "auth": s.get("m3_auth", "password"),
                "password": s.get("m3_password", ""), "key": s.get("m3_key", "")}
    return {"host": s.get("ws_host", ""), "port": s.get("ws_ssh_port", "22"),
            "user": s.get("ws_ssh_user", ""), "auth": s.get("ws_auth", "password"),
            "password": s.get("ws_password", ""), "key": s.get("ws_key", "")}


@app.route("/api/settings/ssh/test", methods=["POST"])
def api_ssh_test():
    u, err, code = require_role("admin")
    if err:
        return err, code
    target = (request.get_json(silent=True) or {}).get("target", "ws")
    try:
        client = ssh_connect(ssh_target(target))
        _, out, errout = client.exec_command("hostname && whoami", timeout=15)
        res = (out.read().decode(errors="replace") + errout.read().decode(errors="replace")).strip()
        client.close()
        log_event(u["id"], f"[авто] SSH-проверка ({target}) успешна: {res[:60]}")
        return jsonify({"ok": True, "output": res or "подключение установлено"})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/settings/ssh/exec", methods=["POST"])
def api_ssh_exec():
    u, err, code = require_role("admin")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    target = data.get("target", "ws")
    command = (data.get("command") or "").strip()
    if not command:
        return jsonify({"error": "пустая команда"}), 400
    try:
        client = ssh_connect(ssh_target(target))
        _, out, errout = client.exec_command(command, timeout=30)
        res = (out.read(5000).decode(errors="replace") + errout.read(2000).decode(errors="replace")).strip()
        client.close()
        log_event(u["id"], f"[авто] SSH-команда ({target}): {command[:60]}")
        return jsonify({"ok": True, "output": res})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# --- VM resource profiles -------------------------------------------------------
def vm_remote_run(commands):
    """Выполнить команды на хосте ВМ (машина 2) через SSH из настроек."""
    client = ssh_connect(ssh_target("ws"))
    outputs = []
    for cmd in commands:
        _, out, err = client.exec_command(cmd, timeout=120)
        outputs.append((out.read().decode(errors="replace").strip(),
                        err.read().decode(errors="replace").strip()))
    client.close()
    return outputs


def vm_state():
    try:
        outs = vm_remote_run(['VBoxManage showvminfo windows-lira | grep "^State"'])
        return outs[0][0] or "неизвестно"
    except Exception as e:
        return f"ошибка: {e}"


@app.route("/api/vm", methods=["GET"])
def api_vm_get():
    u, err, code = require_role("admin")
    if err:
        return err, code
    s = get_settings()
    try:
        profiles = json.loads(s.get("vm_profiles") or "[]")
    except Exception:
        profiles = []
    return jsonify({"state": vm_state(), "profiles": profiles,
                    "current": s.get("vm_current", "lira")})


@app.route("/api/vm/apply", methods=["POST"])
def api_vm_apply():
    u, err, code = require_role("admin")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    name = data.get("profile", "")
    s = get_settings()
    try:
        profiles = json.loads(s.get("vm_profiles") or "[]")
    except Exception:
        profiles = []
    profile = next((p for p in profiles if p.get("name") == name), None)
    if not profile:
        return jsonify({"error": "профиль не найден"}), 400
    try:
        # 1. Сохранить состояние, если ВМ работает
        st = vm_state()
        if "running" in st:
            vm_remote_run(["VBoxManage controlvm windows-lira savestate"])
            import time as _t
            for _ in range(12):
                _t.sleep(5)
                if "running" not in vm_state():
                    break
        # 2. Применить ресурсы
        vm_remote_run([
            f"VBoxManage modifyvm windows-lira --memory {int(profile['memory'])} --cpus {int(profile['cpus'])}"
        ])
        # 3. Запустить ВМ (GUI на экране хоста, если доступен)
        vm_remote_run([
            "nohup env DISPLAY=:0 XAUTHORITY=$HOME/.Xauthority "
            "VBoxManage startvm windows-lira --type gui >/dev/null 2>&1 &"
        ])
    except Exception as e:
        return jsonify({"error": f"SSH к хосту ВМ: {e}"}), 400
    set_settings({"vm_current": name})
    log_event(u["id"], f"[авто] профиль ВМ переключён: {name} "
                       f"({profile['memory']} МБ / {profile['cpus']} vCPU)")
    return jsonify({"ok": True, "state": vm_state()})


@app.route("/api/vm/action", methods=["POST"])
def api_vm_action():
    u, err, code = require_role("admin")
    if err:
        return err, code
    action = (request.get_json(silent=True) or {}).get("action", "")
    cmd = {
        "start": "VBoxManage startvm windows-lira --type headless",
        "stop": "VBoxManage controlvm windows-lira acpipowerbutton",
        "save": "VBoxManage controlvm windows-lira savestate",
    }.get(action)
    if not cmd:
        return jsonify({"error": "неизвестное действие"}), 400
    try:
        outs = vm_remote_run([cmd])
        log_event(u["id"], f"[авто] ВМ: {action}")
        return jsonify({"ok": True, "output": outs[0][0] or outs[0][1]})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# --- settings endpoints ---------------------------------------------------------
@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    u, err, code = require_role("admin", "agent")
    if err:
        return err, code
    s = get_settings()
    if u["role"] != "admin":
        for k in ("gitea_token", "ws_password", "ws_key", "m3_password", "m3_key"):
            s[k] = "•••" if s.get(k) else ""
    return jsonify({"settings": s})


@app.route("/api/settings", methods=["PUT"])
def api_settings_put():
    u, err, code = require_role("admin")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    if "faq_lines" in data:
        faq = []
        for line in data.get("faq_lines", []):
            if "=>" in line:
                kws, ans = line.split("=>", 1)
                faq.append({"keywords": [k.strip() for k in kws.split(",") if k.strip()],
                            "answer": ans.strip()})
        data["faq"] = json.dumps(faq, ensure_ascii=False)
        data.pop("faq_lines", None)
    set_settings(data)
    return jsonify({"ok": True, "settings": get_settings()})


@app.route("/api/settings/gitea/test", methods=["POST"])
def api_gitea_test():
    u, err, code = require_role("admin")
    if err:
        return err, code
    s = get_settings()
    url, token = s.get("gitea_url", "").strip(), s.get("gitea_token", "").strip()
    if not (url and token):
        return jsonify({"ok": False, "error": "заполните URL и токен"}), 400
    try:
        data = gitea_api(url, token, "GET", "/api/v1/version")
        return jsonify({"ok": True, "version": data.get("version", "?")})
    except urllib.error.HTTPError as e:
        return jsonify({"ok": False, "error": f"HTTP {e.code}"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/settings/gitea/push", methods=["POST"])
def api_gitea_push():
    u, err, code = require_role("admin")
    if err:
        return err, code
    ok, msg = gitea_push_board()
    if ok:
        log_event(u["id"], "[авто] доска отправлена в Gitea вручную")
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": msg}), 400


@app.route("/api/automation/log")
def api_automation_log():
    u, err, code = require_role("admin", "agent")
    if err:
        return err, code
    rows = q("SELECT e.*, u.display author FROM events e LEFT JOIN users u ON u.id=e.user_id "
             "WHERE e.body LIKE '[авто]%' ORDER BY e.id DESC LIMIT 50")
    return jsonify({"events": rows})


@app.route("/api/automation/run", methods=["POST"])
def api_automation_run():
    u, err, code = require_role("admin")
    if err:
        return err, code
    run_automation()
    return jsonify({"ok": True})


# --- chat (этап 1.2; рантайма пока нет — заглушка/ENV LLM) -----------------------
def chat_mode_for(role: str) -> str:
    return "work" if role in ("admin", "architect") else "learning"


def chat_llm_reply(mode: str, history: list, content: str):
    """Простой вызов OpenAI через ENV-ключ (если задан). Иначе None → заглушка."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        return None
    model = "gpt-4o-mini" if mode == "learning" else "gpt-4o"
    msgs = [{"role": m["role"], "content": m["content"]} for m in history
            if m["role"] in ("user", "assistant")]
    body = json.dumps({"model": model, "messages": msgs}).encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        return data["choices"][0]["message"]["content"]
    except Exception:
        return None


def chat_stub_reply(mode: str, content: str):
    """Заглушка ответа + демо-черновик, если пользователь попросил /draft или «запиши»."""
    label = "Работа" if mode == "work" else "Обучение"
    text = f"Заглушка (режим {label}): получено «{content[:200]}». Рантайм ещё не подключён."
    tool_calls = []
    low = content.lower()
    if "/draft" in low or "запиши" in low or "черновик" in low:
        tool_calls = [{
            "type": "draft",
            "id": "draft-" + now().replace(":", "").replace(" ", "-"),
            "title": "Черновик знания",
            "content": "## Описание\n" + content[:400],
        }]
        text += " Подготовлен черновик — проверьте панель справа."
    return text, tool_calls


# --- чат: вложения (txt / doc / AutoCAD / картинки) --------------------------------
def _local_tag(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _normalize_extracted(text: str) -> str:
    """Убрать управляющие символы и лишние пробелы/пустые строки."""
    text = (text or "").replace("\x00", "")
    text = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable() or ch == " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _decode_text_bytes(data: bytes) -> str:
    """Декодировать текстовые байты (UTF-8/UTF-16/cp1251), выбирая лучший вариант."""
    if not data:
        return ""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    sample = data[:4096]
    if len(sample) >= 16:
        even_zero = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
        odd_zero = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
        half = max(1, len(sample) // 2)
        if odd_zero / half > 0.3 and even_zero / half < 0.05:
            return data.decode("utf-16le", errors="replace")
        if even_zero / half > 0.3 and odd_zero / half < 0.05:
            return data.decode("utf-16be", errors="replace")
    candidates: list[tuple[int, str]] = []
    for enc in ("utf-8", "cp1251"):
        try:
            t = data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
        bad = t.count("\ufffd") * 10
        ctrl = sum(1 for ch in t[:4000] if ord(ch) < 32 and ch not in "\n\r\t")
        candidates.append((bad + ctrl, t))
    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1]
    return data.decode("utf-8", errors="replace")


def _zip_member_text(data: bytes, member: str) -> str:
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        try:
            info = z.getinfo(member)
        except KeyError:
            return ""
        if info.file_size > MAX_ZIP_MEMBER_BYTES:
            raise ValueError(f"элемент архива слишком большой ({info.file_size} байт)")
        raw = z.read(member)
    return raw.decode("utf-8", errors="ignore")


# --- DOCX ---------------------------------------------------------------------------
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_paragraph_text(p) -> str:
    parts: list[str] = []
    for el in p.iter():
        if el.tag == _W_NS + "t" and el.text:
            parts.append(el.text)
        elif el.tag == _W_NS + "tab":
            parts.append("\t")
        elif el.tag in (_W_NS + "br", _W_NS + "cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _docx_table_lines(tbl) -> list[str]:
    rows: list[str] = []
    for tr in tbl.findall(_W_NS + "tr"):
        cells: list[str] = []
        for tc in tr.findall(_W_NS + "tc"):
            paras = [_docx_paragraph_text(p) for p in tc.iter(_W_NS + "p")]
            cells.append(" ".join(x for x in paras if x))
        if any(cells):
            rows.append(" | ".join(cells))
    return rows


def _extract_docx(data: bytes) -> str:
    import xml.etree.ElementTree as ET
    xml_text = _zip_member_text(data, "word/document.xml")
    if not xml_text:
        return ""
    root = ET.fromstring(xml_text)
    body = root.find(_W_NS + "body")
    lines: list[str] = []
    if body is not None:
        for child in list(body):
            if child.tag == _W_NS + "p":
                t = _docx_paragraph_text(child)
                if t:
                    lines.append(t)
            elif child.tag == _W_NS + "tbl":
                lines.extend(_docx_table_lines(child))
    return "\n".join(lines)


# --- ODT ----------------------------------------------------------------------------
def _extract_odt(data: bytes) -> str:
    import xml.etree.ElementTree as ET
    xml_text = _zip_member_text(data, "content.xml")
    if not xml_text:
        return ""
    root = ET.fromstring(xml_text)
    lines: list[str] = []

    def block_text(el) -> str:
        return "".join(el.itertext()).strip()

    def table_lines(tbl) -> list[str]:
        rows: list[str] = []
        for tr in list(tbl):
            if _local_tag(tr.tag) != "table-row":
                continue
            cells: list[str] = []
            for tc in list(tr):
                if _local_tag(tc.tag) != "table-cell":
                    continue
                texts = [block_text(x) for x in tc.iter()
                         if _local_tag(x.tag) in ("p", "h")]
                texts = [x for x in texts if x]
                cells.append(" ".join(texts))
            if any(cells):
                rows.append(" | ".join(cells))
        return rows

    def walk(node) -> None:
        for child in list(node):
            name = _local_tag(child.tag)
            if name in ("p", "h"):
                t = block_text(child)
                if t:
                    lines.append(t)
            elif name == "table":
                lines.extend(table_lines(child))
            else:
                walk(child)

    walk(root)
    return "\n".join(lines)


# --- RTF ----------------------------------------------------------------------------
def _extract_rtf(data: bytes) -> str:
    text = data.decode("latin-1", errors="ignore")
    cp = "cp1251"
    m = re.search(r"\\ansicpg(\d+)", text)
    if m:
        cp = {"1251": "cp1251", "1252": "cp1252", "1250": "cp1250",
              "866": "cp866", "65001": "utf-8"}.get(m.group(1), "cp1251")
    skip_dest = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object",
                 "header", "footer", "footnote", "xmlnstbl", "listtable",
                 "listoverridetable", "rsidtbl", "generator", "themedata",
                 "colorschememapping", "latentstyles", "datastore", "fldinst"}
    out: list[str] = []
    skip_stack = [False]
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            skip_stack.append(skip_stack[-1])
            i += 1
            continue
        if ch == "}":
            if len(skip_stack) > 1:
                skip_stack.pop()
            i += 1
            continue
        if ch != "\\":
            if not skip_stack[-1]:
                out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        c = text[i]
        if c == "*":
            skip_stack[-1] = True
            i += 1
            continue
        if c in "\\{}":
            if not skip_stack[-1]:
                out.append(c)
            i += 1
            continue
        if c == "'":
            hx = text[i + 1:i + 3]
            i += 3
            if not skip_stack[-1] and re.fullmatch(r"[0-9a-fA-F]{2}", hx or ""):
                out.append(bytes([int(hx, 16)]).decode(cp, errors="ignore"))
            continue
        if c == "~":
            if not skip_stack[-1]:
                out.append(" ")
            i += 1
            continue
        if c in "\r\n-":
            i += 1
            continue
        m2 = re.match(r"([a-zA-Z]+)(-?\d+)? ?", text[i:])
        if not m2:
            i += 1
            continue
        word, arg = m2.group(1), m2.group(2)
        i += m2.end()
        if word in skip_dest:
            skip_stack[-1] = True
            continue
        if skip_stack[-1]:
            continue
        if word in ("par", "line"):
            out.append("\n")
        elif word == "tab":
            out.append("\t")
        elif word == "u" and arg:
            try:
                code = int(arg)
                if code < 0:
                    code += 65536
                out.append(chr(code))
                if i < n and text[i] in "? ":
                    i += 1  # заменитель символа после \uNNNN
            except ValueError:
                pass
    return "".join(out)


# --- DOC (старый бинарный Word) ------------------------------------------------------
def _run_tool(args: list[str], *, path: str | None = None, timeout: int = 25) -> str:
    import subprocess
    try:
        p = subprocess.run(args + ([path] if path else []), capture_output=True,
                           timeout=timeout)
        if p.returncode == 0 and p.stdout:
            return _decode_text_bytes(p.stdout)
    except Exception:
        pass
    return ""


def _extract_doc(data: bytes, path: str | None = None) -> str:
    import shutil
    if path:
        for tool in ("antiword", "catdoc"):
            if shutil.which(tool):
                out = _run_tool([tool], path=path)
                if out.strip():
                    return out
    # эвристика для бинарного .doc: cp1251 или utf-16le
    out: list[str] = []
    seen: set[str] = set()
    for enc in ("cp1251", "utf-16le"):
        t = data.decode(enc, errors="ignore")
        for m in re.finditer(
                r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 .,;:!?()«»\"'\-]{5,}", t):
            s = m.group(0).strip()
            if len(s) >= 6 and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        if out:
            break
    return "\n".join(out)


# --- PDF ----------------------------------------------------------------------------
def _pdf_hex_bytes(h: str) -> bytes:
    h = re.sub(r"\s+", "", h or "")
    if len(h) % 2:
        h += "0"
    try:
        return bytes.fromhex(h)
    except ValueError:
        return b""


def _pdf_utf16_value(h: str) -> str:
    b = _pdf_hex_bytes(h)
    if not b:
        return ""
    if len(b) % 2 == 0:
        try:
            return b.decode("utf-16-be", errors="ignore")
        except UnicodeError:
            pass
    return b.decode("latin-1", errors="ignore")


def _pdf_parse_cmap(raw: bytes) -> dict[bytes, str]:
    """Разобрать ToUnicode CMap (bfchar/bfrange) → {код_в_байтах: юникод-строка}."""
    text = raw.decode("latin-1", errors="ignore")
    mapping: dict[bytes, str] = {}
    for m in re.finditer(r"beginbfchar(.*?)endbfchar", text, re.S):
        for pair in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", m.group(1)):
            src = _pdf_hex_bytes(pair.group(1))
            dst = _pdf_utf16_value(pair.group(2))
            if src and dst:
                mapping[src] = dst
    for m in re.finditer(r"beginbfrange(.*?)endbfrange", text, re.S):
        for rm in re.finditer(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
                m.group(1), re.S):
            start, end, dst, arr = rm.groups()
            sb, eb = _pdf_hex_bytes(start), _pdf_hex_bytes(end)
            if not sb or not eb or len(sb) != len(eb):
                continue
            s_int = int.from_bytes(sb, "big")
            e_int = int.from_bytes(eb, "big")
            if e_int < s_int or e_int - s_int > 4096:
                continue
            width = len(sb)
            if dst:
                db = _pdf_hex_bytes(dst)
                if not db:
                    continue
                base = int.from_bytes(db, "big")
                for off in range(e_int - s_int + 1):
                    code_b = (s_int + off).to_bytes(width, "big")
                    val = _pdf_utf16_value((base + off).to_bytes(len(db), "big").hex())
                    if val:
                        mapping[code_b] = val
            elif arr:
                vals = re.findall(r"<([0-9A-Fa-f]+)>", arr)
                for off, hv in enumerate(vals[: e_int - s_int + 1]):
                    val = _pdf_utf16_value(hv)
                    if val:
                        mapping[(s_int + off).to_bytes(width, "big")] = val
    return mapping


def _pdf_decode_string(b: bytes, cmap: dict[bytes, str]) -> str:
    if not b:
        return ""
    if cmap:
        widths = sorted({len(k) for k in cmap}, reverse=True)
        for width in widths:
            if width <= 0 or len(b) % width:
                continue
            parts: list[str] = []
            ok = 0
            for j in range(0, len(b), width):
                code = b[j:j + width]
                val = cmap.get(code)
                if val is not None:
                    parts.append(val)
                    ok += 1
            if ok > 0:
                return "".join(parts)
    if b.startswith(b"\xfe\xff"):
        return b[2:].decode("utf-16-be", errors="ignore")
    if len(b) >= 4 and len(b) % 2 == 0:
        odd_zero = sum(1 for k in range(1, len(b), 2) if b[k] == 0)
        if odd_zero >= len(b) // 4:
            t = b.decode("utf-16-be", errors="ignore")
            if any(ch.isprintable() for ch in t):
                return t
    best, best_score = "", -1
    for enc in ("cp1251", "latin-1"):
        t = b.decode(enc, errors="ignore")
        score = sum(1 for ch in t if ch.isprintable() or ch in "\n\t ")
        score += sum(1 for ch in t if "А" <= ch <= "я" or "A" <= ch <= "z")
        if score > best_score:
            best, best_score = t, score
    return best


def _pdf_scan_content(s: bytes, cmap: dict[bytes, str]) -> list[str]:
    """Вытащить текстовые операторы Tj/TJ/'/" из распакованного content-потока."""
    out: list[str] = []
    pending: list[bytes] = []
    i, n = 0, len(s)
    while i < n:
        b = s[i]
        if b == 0x28:  # '(' — литеральная строка
            i += 1
            buf = bytearray()
            depth = 1
            while i < n and depth > 0:
                ch = s[i]
                if ch == 0x5C:  # backslash
                    i += 1
                    if i >= n:
                        break
                    e = s[i]
                    esc = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12,
                           0x28: 40, 0x29: 41, 0x5C: 92}
                    if e in esc:
                        buf.append(esc[e])
                        i += 1
                    elif 0x30 <= e <= 0x37:  # восьмеричный код
                        oct_s = chr(e)
                        i += 1
                        while i < n and len(oct_s) < 3 and 0x30 <= s[i] <= 0x37:
                            oct_s += chr(s[i])
                            i += 1
                        buf.append(int(oct_s, 8) & 0xFF)
                    elif e in (0x0A, 0x0D):
                        i += 1
                        if e == 0x0D and i < n and s[i] == 0x0A:
                            i += 1
                    else:
                        buf.append(e)
                        i += 1
                elif ch == 0x28:
                    depth += 1
                    buf.append(ch)
                    i += 1
                elif ch == 0x29:
                    depth -= 1
                    i += 1
                    if depth:
                        buf.append(ch)
                else:
                    buf.append(ch)
                    i += 1
            pending.append(bytes(buf))
            continue
        if b == 0x3C:  # '<' — hex-строка или словарь '<<'
            if i + 1 < n and s[i + 1] == 0x3C:
                j = s.find(b">>", i + 2)
                i = j + 2 if j != -1 else i + 2
                continue
            j = s.find(b">", i + 1)
            if 0 < j <= i + 4096:
                hx = re.sub(rb"\s+", b"", s[i + 1:j])
                try:
                    pending.append(bytes.fromhex(hx.decode("ascii")))
                except (ValueError, UnicodeDecodeError):
                    pass
                i = j + 1
                continue
        if b == 0x2F:  # /Name
            i += 1
            while i < n and s[i] not in b" \t\r\n/[]<>(){}%":
                i += 1
            continue
        if b == 0x25 and (i == 0 or s[i - 1] in b"\r\n"):  # комментарий %
            j = s.find(b"\n", i)
            i = n if j == -1 else j + 1
            continue
        if b in (0x54, 0x27, 0x22):  # Tj / TJ / ' / "
            if s.startswith(b"TJ", i):
                if pending:
                    out.append(_pdf_decode_string(b"".join(pending), cmap))
                    pending = []
                i += 2
                continue
            m = re.match(rb"Tj|T\*|Td|TD|Tm", s[i:])
            if m:
                tok = m.group(0)
                if tok == b"Tj":
                    if pending:
                        out.append(_pdf_decode_string(b"".join(pending), cmap))
                        pending = []
                else:
                    out.append("\n")
                i += len(tok)
                continue
            if b == 0x27:  # ' — новая строка + показать строку
                if pending:
                    out.append("\n" + _pdf_decode_string(b"".join(pending), cmap))
                    pending = []
                i += 1
                continue
            if b == 0x22:  # " — показать строку
                if pending:
                    out.append("\n" + _pdf_decode_string(b"".join(pending), cmap))
                    pending = []
                i += 1
                continue
        i += 1
    return out


def _extract_pdf(data: bytes, path: str | None = None) -> str:
    import shutil
    import zlib
    if path and shutil.which("pdftotext"):
        out = _run_tool(["pdftotext", "-layout"], path=path, timeout=30)
        if out.strip():
            return out
    streams: list[bytes] = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except Exception:
            pass
        streams.append(raw)
    cmap: dict[bytes, str] = {}
    for s in streams:
        if b"beginbfchar" in s or b"beginbfrange" in s:
            cmap.update(_pdf_parse_cmap(s))
    text_parts: list[str] = []
    for s in streams:
        if b"beginbf" in s:
            continue
        if not any(k in s for k in (b"BT", b"Tj", b"TJ", b"Td", b"Tm")):
            continue
        frags = [x for x in _pdf_scan_content(s, cmap) if x and x.strip()]
        if frags:
            text_parts.append("\n".join(frags))
    return "\n\n".join(text_parts)


# --- DXF (AutoCAD ASCII) ------------------------------------------------------------
_DXF_CONTROL0 = {"SECTION", "ENDSEC", "EOF", "TABLE", "ENDTAB", "BLOCK", "ENDBLK",
                 "LAYER", "STYLE", "LTYPE", "VPORT", "VIEW", "UCS", "APPID",
                 "DIMSTYLE", "CLASS", "OBJECTS", "DICTIONARY", "MLINESTYLE"}


def _clean_dxf_text(s: str) -> str:
    s = re.sub(r"\\U\+([0-9A-Fa-f]{4})", lambda m: chr(int(m.group(1), 16)), s)
    s = s.replace("\\P", "\n").replace("\\~", " ").replace("\\\\", "\\")
    s = re.sub(r"\\[AaCcFfHhQqTtWw][^;]*;", "", s)  # форматирование MTEXT
    s = re.sub(r"\\[LlOoKk]", "", s)
    s = s.replace("{", "").replace("}", "")
    return s.strip()


def _extract_dxf(data: bytes) -> str:
    if data.startswith(b"AutoCAD Binary DXF"):
        return ""
    lines = _decode_text_bytes(data).splitlines()
    pairs: list[tuple[int, str]] = []
    i = 0
    while i + 1 < len(lines):
        try:
            code = int(lines[i].strip())
        except ValueError:
            i += 1
            continue
        pairs.append((code, lines[i + 1].rstrip("\r")))
        i += 2
    if not pairs:
        return ""
    section = ""
    expect_section = False
    cur_entity: str | None = None
    cur_mtext: list[str] = []
    expect_layer = False
    expect_block = False
    layers: set[str] = set()
    blocks: list[str] = []
    inserts: dict[str, int] = {}
    entity_counts: dict[str, int] = {}
    texts: list[str] = []

    def close_entity() -> None:
        nonlocal cur_entity, cur_mtext
        if cur_entity:
            entity_counts[cur_entity] = entity_counts.get(cur_entity, 0) + 1
            if cur_entity == "MTEXT" and cur_mtext:
                t = _clean_dxf_text("".join(cur_mtext))
                if t:
                    texts.append(t)
        cur_entity = None
        cur_mtext = []

    for code, val in pairs:
        v = val.strip()
        if code == 0:
            close_entity()
            up = v.upper()
            if up == "SECTION":
                expect_section = True
            elif up == "ENDSEC":
                section = ""
            elif up == "LAYER":
                expect_layer = True
            elif up == "BLOCK":
                expect_block = True
            elif up == "ENDBLK":
                expect_block = False
            elif up == "ATTRIB":
                cur_entity = "ATTRIB"
            elif up not in _DXF_CONTROL0 and section in ("ENTITIES", "BLOCKS"):
                cur_entity = up
            continue
        if expect_section and code == 2:
            section = v.upper()
            expect_section = False
            continue
        if expect_layer and code == 2 and v:
            layers.add(v)
            expect_layer = False
            continue
        if expect_block and code == 2 and v:
            blocks.append(v)
            expect_block = False
            continue
        if cur_entity:
            if code == 8 and v:
                layers.add(v)
            if cur_entity == "TEXT" and code == 1 and v:
                texts.append(_clean_dxf_text(v))
            elif cur_entity == "MTEXT" and code in (1, 3):
                cur_mtext.append(val)
            elif cur_entity == "INSERT" and code == 2 and v:
                inserts[v] = inserts.get(v, 0) + 1
            elif cur_entity == "DIMENSION" and code == 1 and v:
                texts.append(_clean_dxf_text(v))
    close_entity()

    total = sum(entity_counts.values())
    parts = [f"DXF-чертёж (ASCII): сущностей {total}"]
    if layers:
        parts.append("Слои: " + ", ".join(sorted(layers))[:2000])
    if blocks:
        parts.append("Блоки: " + ", ".join(dict.fromkeys(blocks))[:1500])
    if inserts:
        parts.append("Вставки блоков: " +
                     ", ".join(f"{k}×{v}" for k, v in sorted(inserts.items()))[:1500])
    if entity_counts:
        parts.append("Состав: " +
                     ", ".join(f"{k}={v}" for k, v in sorted(entity_counts.items())))
    uniq_texts = list(dict.fromkeys(t for t in texts if t))
    if uniq_texts:
        parts.append(f"Текстовые надписи ({len(uniq_texts)}):")
        parts.extend("  - " + t.replace("\n", " / ")[:500] for t in uniq_texts[:200])
    else:
        parts.append("Текстовых надписей нет")
    return "\n".join(parts)


# --- XLSX ---------------------------------------------------------------------------
def _extract_xlsx(data: bytes) -> str:
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())

        def read_member(name: str) -> str:
            if name not in names:
                return ""
            info = z.getinfo(name)
            if info.file_size > MAX_ZIP_MEMBER_BYTES:
                return ""
            return z.read(name).decode("utf-8", errors="ignore")

        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(read_member("xl/sharedStrings.xml"))
            for si in root:
                if _local_tag(si.tag) == "si":
                    shared.append("".join(t.text or "" for t in si.iter()
                                          if _local_tag(t.tag) == "t"))
        rel_map: dict[str, str] = {}
        rels_raw = read_member("xl/_rels/workbook.xml.rels")
        if rels_raw:
            for rel in ET.fromstring(rels_raw):
                rid = rel.attrib.get("Id")
                target = rel.attrib.get("Target", "")
                if rid:
                    rel_map[rid] = target
        sheets: list[tuple[str, str]] = []
        wb_raw = read_member("xl/workbook.xml")
        if wb_raw:
            for el in ET.fromstring(wb_raw).iter():
                if _local_tag(el.tag) != "sheet":
                    continue
                name = el.attrib.get("name", "Лист")
                rid = ""
                for k, v in el.attrib.items():
                    if k == "r:id" or k.endswith("}id"):
                        rid = v
                        break
                target = rel_map.get(rid, "")
                if target.startswith("/"):
                    target = target.lstrip("/")
                elif target and not target.startswith("xl/"):
                    target = "xl/" + target
                sheets.append((name, target))
        if not sheets:
            sheets = [(n.rsplit("/", 1)[-1], n) for n in sorted(names)
                      if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
        out_lines: list[str] = []
        for name, path in sheets:
            if path not in names:
                continue
            root = ET.fromstring(read_member(path))
            out_lines.append(f"### Лист: {name}")
            for row in root.iter():
                if _local_tag(row.tag) != "row":
                    continue
                cells: list[str] = []
                for c in list(row):
                    if _local_tag(c.tag) != "c":
                        continue
                    t = c.attrib.get("t", "")
                    if t == "inlineStr":
                        val = "".join(x.text or "" for x in c.iter()
                                      if _local_tag(x.tag) == "t")
                    else:
                        v_el = next((x for x in list(c) if _local_tag(x.tag) == "v"), None)
                        raw = (v_el.text or "").strip() if v_el is not None else ""
                        if t == "s":
                            try:
                                val = shared[int(raw)]
                            except (ValueError, IndexError):
                                val = raw
                        elif t == "b":
                            val = "TRUE" if raw == "1" else "FALSE"
                        else:
                            val = raw
                    cells.append(val.strip())
                if any(cells):
                    out_lines.append(" | ".join(cells).rstrip(" |"))
        return "\n".join(out_lines)


# --- изображения --------------------------------------------------------------------
def _extract_image_info(data: bytes, ext: str) -> dict:
    info: dict = {"format": ext.lstrip(".").upper() or "IMG"}
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            info["width"], info["height"] = im.width, im.height
            info["format"] = im.format or info["format"]
    except Exception:
        pass
    return info


def _ocr_image(data: bytes, ext: str, path: str | None = None) -> str:
    import shutil
    import subprocess
    import tempfile
    if not shutil.which("tesseract"):
        return ""
    tmp = None
    try:
        p = path
        if not p:
            fd, tmp = tempfile.mkstemp(suffix=ext)
            os.write(fd, data)
            os.close(fd)
            p = tmp
        r = subprocess.run(["tesseract", p, "-", "-l", "rus+eng"],
                           capture_output=True, timeout=45)
        if r.returncode in (0, 1) and r.stdout:
            return _decode_text_bytes(r.stdout).strip()
    except Exception:
        pass
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return ""


def _extract_file_text(filename: str, kind: str, data: bytes, *,
                       path: str | None = None) -> dict:
    """Извлечь текст из вложения (best-effort, stdlib + опциональные CLI).

    Возвращает {"text": полный текст (до CHAT_EXTRACT_MAX_CHARS), "note": заметка}.
    """
    ext = os.path.splitext(filename)[1].lower()
    text = ""
    note = ""
    try:
        if kind == "image":
            info = _extract_image_info(data, ext)
            dims = (f" {info['width']}×{info['height']}"
                    if info.get("width") and info.get("height") else "")
            text = _ocr_image(data, ext, path)
            if text:
                note = (f"Изображение ({info.get('format', '?')}{dims}): "
                        f"OCR-текст извлечён ({len(text)} симв.)")
            else:
                note = (f"Изображение ({info.get('format', '?')}{dims}): OCR недоступен; "
                        "анализируется как изображение (vision), если модель его поддерживает")
        elif ext == ".docx":
            text = _extract_docx(data)
            note = f"DOCX: извлечено {len(text)} симв." if text else "DOCX: текст не извлечён"
        elif ext == ".odt":
            text = _extract_odt(data)
            note = f"ODT: извлечено {len(text)} симв." if text else "ODT: текст не извлечён"
        elif ext == ".rtf":
            text = _extract_rtf(data)
            note = f"RTF: извлечено {len(text)} симв." if text else "RTF: текст не извлечён"
        elif ext == ".doc":
            text = _extract_doc(data, path)
            note = (f"DOC: извлечено {len(text)} симв. (эвристика)" if text
                    else "DOC: текст не извлечён")
        elif ext == ".pdf":
            text = _extract_pdf(data, path)
            note = (f"PDF: извлечено {len(text)} симв." if text
                    else "PDF: текстовый слой не найден (возможно, скан)")
        elif ext == ".xlsx":
            text = _extract_xlsx(data)
            note = f"XLSX: извлечено {len(text)} симв." if text else "XLSX: данные не извлечены"
        elif ext == ".dxf":
            text = _extract_dxf(data)
            note = ("DXF: структура и надписи извлечены" if text
                    else "DXF: не удалось разобрать (возможно, бинарный DXF)")
        elif ext == ".ifc":
            text, note = "", "IFC: плиты доступны через инженерный MCP в рабочем чате"
        elif ext == ".lir":
            text, note = "", "Модель ВИЗОР-САПР. Полный расчёт копии доступен через инструмент рабочего чата при подключённом Windows-адаптере."
        elif ext == ".dwg":
            text = ""
            note = "DWG: чтение через инженерный MCP требует работающего Windows-адаптера; доступная альтернатива — экспорт DXF"
        else:
            text = _decode_text_bytes(data)
            note = f"Текст: {len(text)} симв." if text else "Текст не распознан"
    except Exception as exc:  # noqa: BLE001 — битый файл не должен ломать загрузку
        text = ""
        note = f"Не удалось извлечь текст: {str(exc)[:200]}"
    text = _normalize_extracted(text)[:CHAT_EXTRACT_MAX_CHARS]
    if not text and not note:
        note = "Текст не извлечён"
    return {"text": text, "note": note}


def _extract_text_preview(filename: str, kind: str, data: bytes, limit: int = 8000) -> str:
    """Совместимая обёртка: только текст (preview) без заметки."""
    return _extract_file_text(filename, kind, data)["text"][:limit]


def _attachments_for_messages(rows: list[dict], with_preview: bool = False,
                              with_full: bool = False) -> list[dict]:
    """Добавить к сообщениям поле attachments (по message_id).

    with_preview — краткий текст (history/UI), with_full — полный извлечённый текст
    (для агента; используется рантаймом при анализе документов).
    """
    if not rows:
        return rows
    ids = [r["id"] for r in rows]
    ph = ",".join("?" * len(ids))
    att = q(f"SELECT * FROM chat_attachments WHERE message_id IN ({ph}) ORDER BY id", ids)
    by_msg: dict[int, list[dict]] = {}
    for a in att:
        text_full = a.get("text_content") or a.get("text_preview") or ""
        d = {"id": a["id"], "filename": a["filename"], "kind": a["kind"],
             "size": a["size"], "mime": a["mime"],
             "chars": len(text_full), "note": a.get("extract_note") or ""}
        if with_preview:
            d["text_preview"] = (a.get("text_preview") or text_full)[:CHAT_PREVIEW_CHARS]
        if with_full:
            d["text_content"] = text_full[:CHAT_EXTRACT_MAX_CHARS]
        by_msg.setdefault(a["message_id"], []).append(d)
    for r in rows:
        r["attachments"] = by_msg.get(r["id"], [])
    return rows


@app.route("/api/chat/upload", methods=["POST"])
def api_chat_upload():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    sid = request.form.get("session_id", type=int)
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    if s["user_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "файл не передан"}), 400
    orig = os.path.basename(str(f.filename).replace("\\", "/")).strip()[:200] or "file"
    ext = os.path.splitext(orig)[1].lower()
    kind = CHAT_ATTACH_KINDS.get(ext)
    if not kind:
        allowed = " ".join(sorted(CHAT_ATTACH_KINDS))
        return jsonify({"error": f"тип файла «{ext or '?'}» не поддерживается. Можно: {allowed}"}), 400
    data = f.read()
    if not data:
        return jsonify({"error": "пустой файл"}), 400
    if len(data) > CHAT_UPLOAD_MAX_BYTES:
        return jsonify({"error": f"файл больше {CHAT_UPLOAD_MAX_BYTES // (1024 * 1024)} МБ"}), 413
    os.makedirs(CHAT_UPLOAD_DIR, exist_ok=True)
    stored = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
    file_path = os.path.join(CHAT_UPLOAD_DIR, stored)
    with open(file_path, "wb") as fh:
        fh.write(data)
    extracted = _extract_file_text(orig, kind, data, path=file_path)
    full_text = (extracted.get("text") or "")[:CHAT_EXTRACT_MAX_CHARS]
    preview = full_text[:CHAT_PREVIEW_CHARS]
    note = (extracted.get("note") or "")[:500]
    q("INSERT INTO chat_attachments(message_id, session_id, user_id, filename, stored_name, "
      "kind, mime, size, text_preview, text_content, extract_note, created_at) "
      "VALUES(0,?,?,?,?,?,?,?,?,?,?,?)",
      (sid, u["id"], orig, stored, kind, f.mimetype or "", len(data),
       preview, full_text, note, now()))
    aid = q1("SELECT last_insert_rowid() id")["id"]
    return jsonify({"ok": True, "attachment": {
        "id": aid, "filename": orig, "kind": kind, "size": len(data),
        "chars": len(full_text), "has_text": bool(full_text), "note": note}}), 201


@app.route("/api/chat/attachment/<int:aid>")
def api_chat_attachment(aid):
    u, err, code = require_role()
    if err:
        return err, code
    a = q1("SELECT * FROM chat_attachments WHERE id=?", (aid,))
    if not a:
        return jsonify({"error": "вложение не найдено"}), 404
    if u["role"] not in ("agent", "admin"):
        s = q1("SELECT * FROM chat_sessions WHERE id=?", (a["session_id"],))
        if not s or s["user_id"] != u["id"]:
            return jsonify({"error": "нет прав"}), 403
    path = os.path.join(CHAT_UPLOAD_DIR, a["stored_name"])
    if not os.path.isfile(path):
        return jsonify({"error": "файл не найден на диске"}), 404
    if request.args.get("preview") == "1":
        with open(path, "rb") as stream:
            return project_space.preview_attachment(a["filename"], stream.read())
    inline = (a["kind"] == "image" and request.args.get("dl") != "1")
    return send_file(path, mimetype=a["mime"] or None, as_attachment=not inline,
                     download_name=a["filename"], max_age=0)


@app.route("/api/chat/session", methods=["POST"])
def api_chat_session():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    pid = data.get("project_id")
    if pid is not None:
        project_access(pid)
    if not data.get("new"):
        row = q1("SELECT * FROM chat_sessions WHERE user_id=? AND status='open' AND project_id IS ? "
                 "ORDER BY id DESC LIMIT 1", (u["id"], pid))
        if row:
            return jsonify({"session": row})
    with _lock, db:
        sid = db.execute("INSERT INTO chat_sessions(user_id,role,started_at,status,project_id) "
                         "VALUES(?,?,?,'open',?)", (u["id"],chat_mode_for(u["role"]),now(),pid)).lastrowid
    row = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    return jsonify({"session": row}), 201


@app.get("/api/chat/sessions")
def api_chat_sessions():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    pid = request.args.get("project_id", type=int)
    if pid is not None:
        project_access(pid)
    rows = q("""SELECT s.id, s.started_at,
                       (SELECT substr(m.content, 1, 64) FROM chat_messages m
                        WHERE m.session_id=s.id AND m.role='user' AND m.content!=''
                        ORDER BY m.id LIMIT 1) AS title
                FROM chat_sessions s WHERE s.user_id=? AND s.status='open' AND s.project_id IS ?
                ORDER BY s.id DESC""", (u["id"], pid))
    return jsonify({"sessions": rows})


@app.route("/api/chat/history/<int:sid>")
def api_chat_history(sid):
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    if s["user_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    rows = q("SELECT * FROM chat_messages WHERE session_id=? ORDER BY id", (sid,))
    _attachments_for_messages(rows)
    return jsonify({"session": s, "messages": rows})


@app.route("/api/chat/message", methods=["POST"])
def api_chat_message():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    content = (data.get("content") or "").strip()
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    if s["user_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    # вложения: id, загруженных ранее через /api/chat/upload (ещё без message_id)
    att_ids: list[int] = []
    for raw in (data.get("attachment_ids") or []):
        try:
            aid = int(raw)
        except (TypeError, ValueError):
            continue
        a = q1("SELECT id FROM chat_attachments WHERE id=? AND session_id=? AND user_id=? "
               "AND message_id=0", (aid, sid, u["id"]))
        if a:
            att_ids.append(a["id"])
    if not content and not att_ids:
        return jsonify({"error": "пустое сообщение"}), 400
    q("INSERT INTO chat_messages(session_id, role, content, tool_calls_json, created_at) "
      "VALUES(?,?,?,?,?)", (sid, "user", content, "[]", now()))
    mid = q1("SELECT last_insert_rowid() id")["id"]
    if att_ids:
        ph = ",".join("?" * len(att_ids))
        q(f"UPDATE chat_attachments SET message_id=? WHERE id IN ({ph})", [mid] + att_ids)
    if get_settings().get("chat_runtime_enabled") == "1":
        log_event(u["id"], f"[agent] чат-сессия {sid}: сообщение передано рантайму" +
                  (f" (вложений: {len(att_ids)})" if att_ids else ""))
        return jsonify({"ok": True, "message_id": mid}), 201
    history = q("SELECT * FROM chat_messages WHERE session_id=? ORDER BY id", (sid,))
    reply = chat_llm_reply(s["role"], history, content)
    tool_calls = []
    if reply is None:
        reply, tool_calls = chat_stub_reply(s["role"], content)
    q("INSERT INTO chat_messages(session_id, role, content, tool_calls_json, created_at) "
      "VALUES(?,?,?,?,?)", (sid, "assistant", reply,
                            json.dumps(tool_calls, ensure_ascii=False), now()))
    log_event(u["id"], f"[agent] чат-сессия {sid}: сообщение ({s['role']})")
    return jsonify({"ok": True, "message_id": mid}), 201


@app.route("/api/chat/confirm", methods=["POST"])
def api_chat_confirm():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    draft_id = data.get("draft_id", "")
    decision = data.get("decision")
    if decision not in ("approve", "edit", "reject"):
        return jsonify({"error": "decision: approve|edit|reject"}), 400
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    if s["user_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    labels = {"approve": "✅ Черновик подтверждён",
              "edit": "✏️ Черновик отправлен на правку",
              "reject": "❌ Черновик отклонён"}
    note = labels[decision]
    if decision == "edit" and data.get("edited_text"):
        note += ": " + str(data["edited_text"])[:300]
    if draft_id:
        note += f" [draft:{draft_id}]"
    if get_settings().get("chat_runtime_enabled") != "1":
        note += " (заглушка рантайма)"
    q("INSERT INTO chat_messages(session_id, role, content, tool_calls_json, created_at) "
      "VALUES(?,?,?,?,?)", (sid, "system", note, "[]", now()))
    log_event(u["id"], f"[agent] draft {draft_id}: {decision} (сессия {sid})")
    return jsonify({"ok": True})


@app.route("/api/chat/stream/<int:sid>")
def api_chat_stream(sid):
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    if s["user_id"] != u["id"]:
        return jsonify({"error": "нет прав"}), 403
    after = request.args.get("after", type=int) or 0

    def gen():
        last = after
        idle = 0
        while True:
            rows = q("SELECT * FROM chat_messages WHERE session_id=? AND id>? "
                     "ORDER BY id", (sid, last))
            _attachments_for_messages(rows)
            for r in rows:
                last = r["id"]
                yield "data: " + json.dumps({"type": "message", "message": r},
                                            ensure_ascii=False) + "\n\n"
                idle = 0
            if not rows:
                idle += 1
                if idle % 15 == 0:
                    yield ": ping\n\n"
                time.sleep(1)
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- help_pages (этап 1.3) -------------------------------------------------------
HELP_SEEDS = {
    "help/work": {
        "title": "Памятка: работа архитектора",
        "content_md": """# Работа архитектора

## Чат «Работа»
- Режим чата определяется ролью: admin/architect — «Работа», student — «Обучение».
- В чате агент предлагает **черновики знаний** — они появляются в панели справа.
- Кнопки: **Подтвердить** (черновик уходит в запись), **Править** (отредактировать перед записью), **Отклонить**.

## Задачи
- Архитектор создаёт и двигает задачи, закрывает вопросы, редактирует структуру курса.
- Статусы задачи: Очередь → В работе → На проверке → Готово.

## Границы
- Настройки, пользователи и управление ВМ — только у администратора.
- Не изменяйте чужие зоны репозитория (knowledge/ — память агента, training/student/ — ученик).
""",
    },
    "help/ingestion": {
        "title": "Памятка: загрузка знаний (обучение)",
        "content_md": """# Загрузка знаний (обучение)

## Чат «Обучение»
- Ваш режим чата — «Обучение». Помощник отвечает на вопросы и помогает загружать материалы.
- Чтобы предложить материал для записи в базу знаний, напишите `/draft <тема>`.
- Черновик появится в панели справа: **Подтвердить** / **Править** / **Отклонить**.

## Вопросы
- Вопросы преподавателю задаются в разделе «Вопросы»; на многие вопросы отвечает FAQ автоматически.

## Уроки
- Курс состоит из классов, глав и уроков. Статусы уроков видны в разделе «Курс».
""",
    },
}


def seed_help():
    for slug, d in HELP_SEEDS.items():
        if not q1("SELECT slug FROM help_pages WHERE slug=?", (slug,)):
            q("INSERT INTO help_pages(slug, title, content_md, updated_by, updated_at, version) "
              "VALUES(?,?,?,NULL,?,1)", (slug, d["title"], d["content_md"], now()))


@app.route("/api/help")
def api_help_list():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    rows = q("SELECT h.slug, h.title, h.version, h.updated_at, u.display updated_by_name "
             "FROM help_pages h LEFT JOIN users u ON u.id=h.updated_by ORDER BY h.slug")
    return jsonify({"pages": rows})


@app.route("/api/help/<path:slug>", methods=["GET"])
def api_help_get(slug):
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    row = q1("SELECT h.*, u.display updated_by_name FROM help_pages h "
             "LEFT JOIN users u ON u.id=h.updated_by WHERE h.slug=?", (slug,))
    if not row:
        return jsonify({"error": "страница не найдена"}), 404
    return jsonify({"page": row})


@app.route("/api/help/<path:slug>", methods=["PUT"])
def api_help_put(slug):
    u, err, code = require_role("admin", "architect")
    if err:
        return err, code
    row = q1("SELECT * FROM help_pages WHERE slug=?", (slug,))
    if not row:
        return jsonify({"error": "страница не найдена"}), 404
    data = request.get_json(silent=True) or {}
    content_md = data.get("content_md")
    if content_md is None:
        return jsonify({"error": "нужен content_md"}), 400
    title = (data.get("title") or row["title"]).strip()
    q("UPDATE help_pages SET content_md=?, title=?, updated_by=?, updated_at=?, "
      "version=version+1 WHERE slug=?",
      (content_md, title, u["id"], now(), slug))
    log_event(u["id"], f"[admin] памятка обновлена: {slug} (версия {row['version'] + 1})")
    row = q1("SELECT h.*, u.display updated_by_name FROM help_pages h "
             "LEFT JOIN users u ON u.id=h.updated_by WHERE h.slug=?", (slug,))
    return jsonify({"ok": True, "page": row})


# --- tooltips (этап 1.4) ----------------------------------------------------------
@app.route("/api/tooltips")
def api_tooltips():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    s = get_settings()
    try:
        with open(os.path.join(BASE, "crm", "help", "tooltips.json"), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {"tooltips": []}
    global_ok = s.get("show_tooltips_global", "1") == "1"
    user_ok = bool(u.get("tooltips_enabled", 1))
    return jsonify({"enabled": global_ok and user_ok,
                    "global": global_ok, "user": user_ok,
                    "tooltips": data.get("tooltips", [])})


@app.route("/api/profile/tooltips", methods=["POST"])
def api_profile_tooltips():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    enabled = 1 if (request.get_json(silent=True) or {}).get("enabled") else 0
    q("UPDATE users SET tooltips_enabled=? WHERE id=?", (enabled, u["id"]))
    return jsonify({"ok": True, "enabled": bool(enabled)})


# --- LLM providers/roles (этап 1.5) -----------------------------------------------
ENV_KEYS = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY"}
# (name, provider_type, base_url, enabled, models, env_key)
LLM_PROVIDER_SEEDS = [
    ("openai", "openai", "https://api.openai.com/v1", 1,
     ["gpt-4o", "gpt-4o-mini", "o1"], "OPENAI_API_KEY"),
    ("anthropic", "anthropic", "https://api.anthropic.com/v1", 0,
     ["claude-sonnet-4-20250514", "claude-3-5-haiku-latest"], "ANTHROPIC_API_KEY"),
    ("deepseek", "openai_compatible", "https://api.deepseek.com/v1", 1,
     ["deepseek-chat", "deepseek-flash", "deepseek-reasoner"], "DEEPSEEK_API_KEY"),
]
LLM_ROLE_SEEDS = [("architect", "gpt-4o", ""), ("student", "gpt-4o-mini", ""),
                  ("escalation", "o1", "")]


def seed_llm():
    if not q1("SELECT id FROM llm_providers"):
        for name, prov, base, en, models, env in LLM_PROVIDER_SEEDS:
            q("INSERT INTO llm_providers(name, provider, base_url, enabled, models_json, env_key) "
              "VALUES(?,?,?,?,?,?)", (name, prov, base, en, json.dumps(models), env))
    else:
        # досид провайдеров, появившихся позже (например, deepseek) на существующей БД
        for name, prov, base, en, models, env in LLM_PROVIDER_SEEDS:
            if not q1("SELECT id FROM llm_providers WHERE name=?", (name,)):
                q("INSERT INTO llm_providers(name, provider, base_url, enabled, models_json, env_key) "
                  "VALUES(?,?,?,?,?,?)", (name, prov, base, en, json.dumps(models), env))
    if not q1("SELECT role FROM llm_roles"):
        for role, model, fb in LLM_ROLE_SEEDS:
            q("INSERT INTO llm_roles(role, model, fallback_model) VALUES(?,?,?)",
              (role, model, fb))


def llm_providers():
    rows = q("SELECT id, name, provider, base_url, enabled, models_json, env_key "
             "FROM llm_providers ORDER BY id")
    for p in rows:
        try:
            p["models"] = json.loads(p["models_json"] or "[]")
        except Exception:
            p["models"] = []
        p.pop("models_json", None)
        p["enabled"] = bool(p["enabled"])
        env_var = (p.get("env_key") or ENV_KEYS.get(p["name"], "") or "").strip()
        p["env_var"] = env_var
        p["key_in_env"] = bool(env_var and os.environ.get(env_var, "").strip())
    return rows


@app.route("/api/llm")
def api_llm_get():
    u, err, code = require_role("admin")
    if err:
        return err, code
    return jsonify({"providers": llm_providers(),
                    "roles": q("SELECT role, model, fallback_model FROM llm_roles ORDER BY rowid")})


@app.route("/api/llm/providers/<name>", methods=["PUT"])
def api_llm_provider_put(name):
    u, err, code = require_role("admin")
    if err:
        return err, code
    row = q1("SELECT * FROM llm_providers WHERE name=?", (name,))
    if not row:
        return jsonify({"error": "провайдер не найден"}), 404
    data = request.get_json(silent=True) or {}
    base_url = (data.get("base_url") or row["base_url"]).strip()
    enabled = 1 if data.get("enabled") else 0
    models = data.get("models")
    if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() for m in models):
        return jsonify({"error": "models должен быть списком непустых строк"}), 400
    models = [m.strip() for m in models]
    env_key = row["env_key"]
    if isinstance(data.get("env_key"), str) and data["env_key"].strip():
        env_key = data["env_key"].strip()
    q("UPDATE llm_providers SET base_url=?, enabled=?, models_json=?, env_key=? WHERE name=?",
      (base_url, enabled, json.dumps(models), env_key, name))
    log_event(u["id"], f"[admin] llm провайдер {name} ({row['provider']}): "
                       f"enabled={enabled}, моделей={len(models)}")
    return jsonify({"ok": True})


@app.route("/api/llm/roles/<role>", methods=["PUT"])
def api_llm_role_put(role):
    u, err, code = require_role("admin")
    if err:
        return err, code
    row = q1("SELECT * FROM llm_roles WHERE role=?", (role,))
    if not row:
        return jsonify({"error": "роль не найдена"}), 404
    data = request.get_json(silent=True) or {}
    model = (data.get("model") or row["model"]).strip()
    fallback = (data.get("fallback_model") or "").strip()
    avail = [m for p in llm_providers() if p["enabled"] for m in p["models"]]
    if model not in avail:
        return jsonify({"error": "модель недоступна у включённых провайдеров"}), 400
    if fallback and fallback not in avail:
        return jsonify({"error": "fallback-модель недоступна у включённых провайдеров"}), 400
    q("UPDATE llm_roles SET model=?, fallback_model=? WHERE role=?", (model, fallback, role))
    log_event(u["id"], f"[admin] llm роль {role}: модель={model}, fallback={fallback or '—'}")
    return jsonify({"ok": True})


@app.route("/api/llm/test/<name>", methods=["POST"])
def api_llm_test(name):
    u, err, code = require_role("admin")
    if err:
        return err, code
    row = q1("SELECT * FROM llm_providers WHERE name=?", (name,))
    if not row:
        return jsonify({"error": "провайдер не найден"}), 404
    env_var = (row["env_key"] or ENV_KEYS.get(name, "") or "").strip()
    if not env_var:
        return jsonify({"ok": False, "error": "не задана ENV-переменная ключа (env_key)"}), 400
    key = os.environ.get(env_var, "").strip()
    if not key:
        return jsonify({"ok": False, "error": f"ключ не задан в ENV ({env_var})"}), 400
    url = row["base_url"].rstrip("/") + "/models"
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"}
               if row["provider"] == "anthropic" else {"Authorization": "Bearer " + key})
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        n = len(data.get("data", [])) if isinstance(data, dict) else 0
        return jsonify({"ok": True, "models": n})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# --- chat runtime service API (этап 2.1; роль agent) ------------------------------
@app.route("/api/chat/pending")
def api_chat_pending():
    u, err, code = require_role("agent", "admin")
    if err:
        return err, code
    _agent_heartbeat_touch()
    mode = request.args.get("mode", "")
    rows = q("""SELECT s.id session_id, s.user_id, s.role mode, us.display,
                       m.id message_id, m.content, m.created_at
                FROM chat_sessions s
                JOIN users us ON us.id = s.user_id
                JOIN chat_messages m ON m.session_id = s.id
                WHERE s.status = 'open'
                  AND (? = '' OR s.role = ?)
                  AND m.id = (SELECT MAX(id) FROM chat_messages WHERE session_id = s.id)
                  AND m.role = 'user'
                ORDER BY m.id""", (mode, mode))
    for r in rows:
        att = q("SELECT id, filename, kind, size, mime, text_preview, text_content, "
                "extract_note FROM chat_attachments WHERE message_id=? ORDER BY id",
                (r["message_id"],))
        out = []
        for a in att:
            d = dict(a)
            d["chars"] = len(a.get("text_content") or a.get("text_preview") or "")
            d["note"] = a.get("extract_note") or ""
            out.append(d)
        r["attachments"] = out
    return jsonify({"pending": rows})


@app.route("/api/chat/session-messages/<int:sid>")
def api_chat_session_messages(sid):
    u, err, code = require_role("agent", "admin")
    if err:
        return err, code
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    after = request.args.get("after", type=int) or 0
    rows = q("SELECT * FROM chat_messages WHERE session_id=? AND id>? ORDER BY id",
             (sid, after))
    _attachments_for_messages(rows, with_preview=True, with_full=True)
    return jsonify({"session": s, "messages": rows})


@app.route("/api/chat/agent-reply", methods=["POST"])
def api_chat_agent_reply():
    u, err, code = require_role("agent", "admin")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    sid = data.get("session_id")
    content = (data.get("content") or "").strip()
    tool_calls = data.get("tool_calls") or []
    if not content:
        return jsonify({"error": "пустой ответ"}), 400
    s = q1("SELECT * FROM chat_sessions WHERE id=?", (sid,))
    if not s:
        return jsonify({"error": "сессия не найдена"}), 404
    q("INSERT INTO chat_messages(session_id, role, content, tool_calls_json, created_at) "
      "VALUES(?,?,?,?,?)",
      (sid, "assistant", content, json.dumps(tool_calls, ensure_ascii=False), now()))
    log_event(u["id"], f"[agent] ответ рантайма в сессию {sid}")
    return jsonify({"ok": True}), 201


# --- agent service: конфиг моделей и события для удалённого рантайма (ноутбук) ----
@app.route("/api/agent/llm-config")
def api_agent_llm_config():
    u, err, code = require_role("agent", "admin")
    if err:
        return err, code
    roles = {r["role"]: r["model"] for r in q("SELECT role, model FROM llm_roles")}
    provs = [{"name": p["name"], "provider": p["provider"], "base_url": p["base_url"],
              "enabled": p["enabled"], "models": p["models"], "env_key": p.get("env_key")}
             for p in llm_providers()]
    return jsonify({"roles": roles, "providers": provs})


@app.route("/api/agent/events", methods=["POST"])
def api_agent_events():
    u, err, code = require_role("agent", "admin")
    if err:
        return err, code
    body = (request.get_json(silent=True) or {}).get("body", "")
    if not isinstance(body, str) or not body.startswith("[agent]"):
        return jsonify({"error": "ожидается строка события с префиксом [agent]"}), 400
    q("INSERT INTO events(user_id, body, created) VALUES(?,?,?)",
      (u["id"], body[:4000], now()))
    return jsonify({"ok": True}), 201


# --- knowledge: поиск, статистика, переиндексация (этап 3.6) -------------------
# Векторы в crm.db НЕ хранятся. Индекс — отдельный файл agent-brain/index.db:
# поиск/статистика читают его read-only (для поиска — через модули agent-runtime),
# переиндексацию выполняет отдельный процесс (indexer.py --reindex).
_KB_JOBS: dict[str, dict] = {}
_KB_LAST_JOB: str | None = None
_KB_JOBS_LOCK = threading.Lock()
KB_STALE_HOURS = 24  # индекс старше N часов считается устаревшим (health/stale)


def _kb_read_stats() -> dict:
    """Статистика индекса из agent-brain/index.db (read-only)."""
    out = {"count": 0, "fts_count": 0, "vec_count": 0, "last_indexed": "",
           "model": "", "dim": 0, "size_mb": 0.0, "stemmer": "", "exists": False}
    if not os.path.exists(KB_INDEX_DB):
        return out
    out["exists"] = True
    size = 0
    for suffix in ("", "-wal", "-shm"):
        p = KB_INDEX_DB + suffix
        if os.path.exists(p):
            size += os.path.getsize(p)
    out["size_mb"] = round(size / (1024 * 1024), 3)
    try:
        con = sqlite3.connect(f"file:{KB_INDEX_DB}?mode=ro", uri=True, timeout=5)
        try:
            # vec_chunks — виртуальная таблица sqlite-vec: грузим расширение,
            # без него считаем vec_count=0 (индекс всё равно читается)
            try:
                import sqlite_vec  # type: ignore
                con.enable_load_extension(True)
                try:
                    sqlite_vec.load(con)
                finally:
                    con.enable_load_extension(False)
            except Exception:  # noqa: BLE001
                pass
            meta = {r[0]: r[1] for r in con.execute("SELECT key, value FROM index_meta")}
            out["count"] = int(con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            try:
                out["fts_count"] = int(con.execute(
                    "SELECT COUNT(*) FROM chunks_fts").fetchone()[0])
            except sqlite3.Error:
                out["fts_count"] = 0
            try:
                out["vec_count"] = int(con.execute(
                    "SELECT COUNT(*) FROM vec_chunks").fetchone()[0])
            except sqlite3.Error:
                out["vec_count"] = 0
        finally:
            con.close()
    except sqlite3.Error as e:
        out["error"] = str(e)
        return out
    out["last_indexed"] = meta.get("last_indexed", "")
    out["model"] = meta.get("model", "")
    try:
        out["dim"] = int(meta.get("dim", 0) or 0)
    except (TypeError, ValueError):
        out["dim"] = 0
    out["stemmer"] = meta.get("stemmer", "")
    return out


def _kb_health() -> dict:
    """Здоровье базы знаний: чанки/FTS/вектор, свежесть индекса и stale-флаг."""
    s = _kb_read_stats()
    chunks = int(s.get("count") or 0)
    fts_count = int(s.get("fts_count") or 0)
    vec_count = int(s.get("vec_count") or 0)
    last_indexed = s.get("last_indexed", "") or ""
    age_hours = None
    if last_indexed:
        try:
            dt = datetime.strptime(last_indexed, "%Y-%m-%d %H:%M:%S")
            age_hours = round(max(0.0, (datetime.now() - dt).total_seconds() / 3600.0), 2)
        except ValueError:
            age_hours = None
    stale = (chunks == 0) or (age_hours is None) or (age_hours > KB_STALE_HOURS)
    fts_ok = bool(s.get("exists")) and chunks > 0 and fts_count == chunks
    vec_ok = vec_count > 0 and vec_count == chunks
    ok = bool(s.get("exists")) and chunks > 0 and fts_ok and not stale
    if ok:
        status = "ok"
    elif chunks == 0:
        status = "empty"
    else:
        status = "degraded"
    return {
        "ok": ok,
        "status": status,
        "chunks": chunks,
        "fts_count": fts_count,
        "vec_count": vec_count,
        "fts_ok": fts_ok,
        "vec_ok": vec_ok,
        "last_indexed": last_indexed,
        "age_hours": age_hours,
        "stale": stale,
        "stale_hours": KB_STALE_HOURS,
        "model": s.get("model", ""),
        "dim": int(s.get("dim") or 0),
        "stemmer": s.get("stemmer", ""),
        "index_exists": bool(s.get("exists")),
        "error": s.get("error", ""),
    }


def _kb_job_public(job: dict) -> dict:
    return {"job_id": job.get("job_id"), "status": job.get("status"),
            "started": job.get("started"), "finished": job.get("finished"),
            "returncode": job.get("returncode"), "summary": job.get("summary"),
            "error": job.get("error", "")}


def _kb_reindex_watcher(job_id: str, proc: "subprocess.Popen", log_path: str) -> None:
    """Дождаться окончания indexer.py, разобрать итог и обновить статус задачи."""
    rc = proc.wait()
    summary = None
    error = ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        for ln in reversed(lines):
            if ln.startswith("Итог:"):
                try:
                    summary = json.loads(ln.split("Итог:", 1)[1].strip())
                except (ValueError, IndexError):
                    summary = None
                break
        if rc != 0 and lines:
            error = lines[-1][:500]
    except OSError as e:
        error = str(e)
    with _KB_JOBS_LOCK:
        job = _KB_JOBS.get(job_id)
        if job is not None:
            job["status"] = "done" if rc == 0 else "error"
            job["returncode"] = rc
            job["finished"] = now()
            job["summary"] = summary
            if rc != 0:
                job["error"] = error or f"indexer вернул код {rc}"


@app.route("/api/health", methods=["GET"])
def api_health():
    """Health-проверка базы знаний (без авторизации, для мониторинга/UI)."""
    return jsonify(_kb_health())


# --- админский мониторинг («Здоровье системы») -------------------------------------
_APP_STARTED_TS = time.time()
_AGENT_HB_KEY = "_agent_last_poll"
_AGENT_ONLINE_SEC = 30
_CHAT_STALL_SEC = 180


def _agent_heartbeat_touch() -> None:
    """Отметить опрос CRM рантаймом (индикатор «агент онлайн» в админке)."""
    try:
        ts = time.time()
        row = q1("SELECT value FROM settings WHERE key=?", (_AGENT_HB_KEY,))
        try:
            last = float(row["value"]) if row else 0.0
        except (TypeError, ValueError):
            last = 0.0
        if ts - last >= 5.0:
            q("INSERT INTO settings(key,value) VALUES(?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (_AGENT_HB_KEY, f"{ts:.3f}"))
    except Exception:  # noqa: BLE001 — heartbeat не должен ломать чат
        pass


def _crm_health_info() -> dict:
    info = {"ok": True, "uptime_sec": int(time.time() - _APP_STARTED_TS),
            "db_size_mb": 0.0, "wal_size_mb": 0.0, "open_sessions": 0,
            "messages": 0, "events": 0}
    for key, suffix in (("db_size_mb", ""), ("wal_size_mb", "-wal")):
        p = DB_PATH + suffix
        if os.path.exists(p):
            info[key] = round(os.path.getsize(p) / (1024 * 1024), 3)
    try:
        info["open_sessions"] = int(q1(
            "SELECT COUNT(*) c FROM chat_sessions WHERE status='open'")["c"])
        info["messages"] = int(q1("SELECT COUNT(*) c FROM chat_messages")["c"])
        info["events"] = int(q1("SELECT COUNT(*) c FROM events")["c"])
    except Exception as exc:  # noqa: BLE001
        info["ok"] = False
        info["error"] = str(exc)
    return info


def _agent_health_info() -> dict:
    out = {"online": False, "last_poll": "", "last_poll_age_sec": None,
           "pending": 0, "stalled_count": 0, "stalled": []}
    try:
        row = q1("SELECT value FROM settings WHERE key=?", (_AGENT_HB_KEY,))
        if row:
            ts = float(row["value"])
            age = max(0.0, time.time() - ts)
            out["last_poll_age_sec"] = round(age, 1)
            out["last_poll"] = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
            out["online"] = age <= _AGENT_ONLINE_SEC
    except (TypeError, ValueError):
        pass
    rows = q("""SELECT s.id session_id, s.role mode, us.display, m.id message_id,
                       m.content, m.created_at
                FROM chat_sessions s
                JOIN users us ON us.id = s.user_id
                JOIN chat_messages m ON m.session_id = s.id
                WHERE s.status = 'open'
                  AND m.id = (SELECT MAX(id) FROM chat_messages WHERE session_id = s.id)
                  AND m.role = 'user'
                ORDER BY m.id""")
    now_dt = datetime.now()
    for r in rows:
        out["pending"] += 1
        wait_sec = None
        created = str(r.get("created_at") or "")
        try:
            dt = datetime.strptime(created, "%Y-%m-%d %H:%M")
            wait_sec = round(max(0.0, (now_dt - dt).total_seconds()))
        except ValueError:
            wait_sec = None
        if wait_sec is not None and wait_sec > _CHAT_STALL_SEC:
            out["stalled"].append({
                "session_id": r["session_id"], "user": r["display"],
                "mode": r["mode"], "waiting_sec": int(wait_sec),
                "message": str(r.get("content") or "")[:160],
                "created_at": created, "message_id": r["message_id"],
            })
    out["stalled_count"] = len(out["stalled"])
    return out


def _recent_problems_info() -> dict:
    """Ошибки/деградации за последние 24 часа: события CRM + ответы агента."""
    cutoff = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    counts = {"llm_errors": 0, "finalize_failed": 0, "limits": 0, "other": 0}
    items: list[dict] = []
    for e in q("SELECT id, body, created FROM events WHERE created >= ? ORDER BY id DESC",
               (cutoff,)):
        body = str(e.get("body") or "")
        low = body.lower()
        kind = None
        if "llm недоступен" in low:
            kind = "llm"
        elif "finalize_failed" in low:
            kind = "finalize_failed"
        elif any(k in low for k in ("limit_exceeded", "tool_limit", "token_limit")):
            kind = "limit"
        elif any(k in body for k in ("ОШИБКА", "Traceback")):
            kind = "other"
        if not kind:
            continue
        if kind == "llm":
            counts["llm_errors"] += 1
        elif kind == "finalize_failed":
            counts["finalize_failed"] += 1
        elif kind == "limit":
            counts["limits"] += 1
        else:
            counts["other"] += 1
        items.append({"source": "event", "id": e["id"], "created": e["created"],
                      "kind": kind, "body": body[:240]})
    for m in q("SELECT id, content, created_at FROM chat_messages "
               "WHERE role='assistant' AND created_at >= ? "
               "AND content LIKE '%LLM недоступен%' ORDER BY id DESC LIMIT 10",
               (cutoff,)):
        counts["llm_errors"] += 1
        items.append({"source": "chat", "id": m["id"], "created": m["created_at"],
                      "kind": "llm_warn", "body": str(m.get("content") or "")[:240]})
    items.sort(key=lambda x: (str(x.get("created") or ""), int(x.get("id") or 0)),
               reverse=True)
    return {"window_hours": 24, "counts": counts,
            "total": sum(counts.values()), "items": items[:12]}


def _admin_health() -> dict:
    idx = _kb_health()
    crm_info = _crm_health_info()
    agent = _agent_health_info()
    problems = _recent_problems_info()
    level = 0
    alerts: list[str] = []

    def add(lvl: int, text: str) -> None:
        nonlocal level
        level = max(level, lvl)
        alerts.append(text)

    if not crm_info.get("ok"):
        add(2, "CRM: ошибка доступа к БД")
    if not idx.get("index_exists"):
        add(2, "Индекс знаний отсутствует")
    elif idx.get("chunks", 0) == 0:
        add(2, "Индекс знаний пуст — поиск не работает")
    else:
        if not idx.get("fts_ok"):
            add(2, "FTS-плечо индекса неисправно")
        if idx.get("stale"):
            add(1, "Индекс знаний устарел")
        if not idx.get("vec_ok"):
            add(1, "Векторное плечо недоступно (vec_ok=false)")
    if not agent["online"]:
        add(1, "Агент не опрашивает CRM (рантайм офлайн или не запущен)")
    if agent["stalled_count"]:
        add(2, f"Зависшие диалоги: {agent['stalled_count']} (без ответа > {_CHAT_STALL_SEC} с)")
    elif agent["pending"]:
        add(1, f"В очереди чата: {agent['pending']} сообщ.")
    if problems["counts"].get("llm_errors"):
        add(1, f"Ошибки LLM за 24 ч: {problems['counts']['llm_errors']}")
    if problems["counts"].get("finalize_failed"):
        add(1, f"Ошибки записи знаний за 24 ч: {problems['counts']['finalize_failed']}")
    if problems["counts"].get("limits"):
        add(1, f"Срабатывали лимиты за 24 ч: {problems['counts']['limits']}")
    queue = {"pending": agent["pending"], "stalled": agent["stalled_count"],
             "items": agent["stalled"]}
    agent_public = {k: v for k, v in agent.items() if k != "stalled"}
    return {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "overall": {0: "ok", 1: "warn", 2: "error"}[level],
        "alerts": alerts,
        "crm": crm_info,
        "index": idx,
        "agent": agent_public,
        "queue": queue,
        "problems": problems,
        "thresholds": {"agent_online_sec": _AGENT_ONLINE_SEC,
                        "chat_stall_sec": _CHAT_STALL_SEC,
                        "kb_stale_hours": KB_STALE_HOURS},
    }


@app.route("/api/admin/health", methods=["GET"])
def api_admin_health():
    """Админский блок «Здоровье системы» (только admin)."""
    u, err, code = require_role("admin")
    if err:
        return err, code
    return jsonify(_admin_health())


@app.route("/api/knowledge/stats", methods=["GET"])
def api_knowledge_stats():
    u, err, code = require_role()
    if err:
        return err, code
    job = None
    with _KB_JOBS_LOCK:
        if _KB_LAST_JOB and _KB_LAST_JOB in _KB_JOBS:
            job = _kb_job_public(_KB_JOBS[_KB_LAST_JOB])
    return jsonify({"stats": _kb_read_stats(), "health": _kb_health(), "reindex": job})


@app.route("/api/knowledge/search", methods=["POST"])
def api_knowledge_search():
    u, err, code = require_role("admin", "architect", "student")
    if err:
        return err, code
    data = request.get_json(silent=True) or {}
    query = str(data.get("query") or "").strip()
    if not query:
        return jsonify({"error": "пустой запрос"}), 400
    try:
        k = max(1, min(int(data.get("k") or 5), 20))
    except (TypeError, ValueError):
        k = 5
    if RUNTIME_DIR not in sys.path:
        sys.path.insert(0, RUNTIME_DIR)
    try:
        import tools as runtime_tools
        results = runtime_tools.search_knowledge(query, k, index_db_path=KB_INDEX_DB)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"поиск недоступен: {exc}"}), 500
    return jsonify({"query": query, "k": k, "count": len(results), "results": results})


@app.route("/api/knowledge/file", methods=["GET"])
def api_knowledge_file():
    u, err, code = require_role()
    if err:
        return err, code
    path = request.args.get("path", "")
    if RUNTIME_DIR not in sys.path:
        sys.path.insert(0, RUNTIME_DIR)
    try:
        import tools as runtime_tools
        content = runtime_tools.read_knowledge(path, knowledge_root=KB_ROOT)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify({"path": path, "content": content})


@app.route("/api/knowledge/reindex", methods=["POST"])
def api_knowledge_reindex():
    global _KB_LAST_JOB
    u, err, code = require_role("admin")
    if err:
        return err, code
    with _KB_JOBS_LOCK:
        running = next((j for j in _KB_JOBS.values() if j["status"] == "running"), None)
        if running:
            return jsonify({"job_id": running["job_id"], "status": "running",
                            "started": running["started"]}), 202

    indexer = os.path.join(RUNTIME_DIR, "indexer.py")
    if not os.path.exists(indexer):
        return jsonify({"error": "indexer.py не найден (agent-runtime)"}), 500
    try:
        os.makedirs(os.path.dirname(KB_REINDEX_LOG), exist_ok=True)
        job_id = ("reindex-" + datetime.now().strftime("%Y%m%d-%H%M%S") +
                  "-" + secrets.token_hex(3))
        started = now()
        with open(KB_REINDEX_LOG, "a", encoding="utf-8") as logf:
            logf.write(f"\n=== {job_id} start ({started}) ===\n")
            logf.flush()
            cmd = [sys.executable, indexer, "--reindex"]
            if KB_INDEXER_CONFIG:
                cmd += ["--config", str(KB_INDEXER_CONFIG)]
            proc = subprocess.Popen(
                cmd,
                cwd=RUNTIME_DIR, stdin=subprocess.DEVNULL,
                stdout=logf, stderr=subprocess.STDOUT)
    except OSError as exc:
        return jsonify({"error": f"не удалось запустить переиндексацию: {exc}"}), 500

    job = {"job_id": job_id, "status": "running", "started": started,
           "finished": "", "returncode": None, "summary": None, "error": "",
           "user": u["username"]}
    with _KB_JOBS_LOCK:
        _KB_JOBS[job_id] = job
        for old in list(_KB_JOBS):
            if len(_KB_JOBS) > 10 and old != job_id and _KB_JOBS[old]["status"] != "running":
                _KB_JOBS.pop(old, None)
        _KB_LAST_JOB = job_id
    threading.Thread(target=_kb_reindex_watcher, args=(job_id, proc, KB_REINDEX_LOG),
                     daemon=True).start()
    return jsonify({"job_id": job_id, "status": "running", "started": started}), 202


# --- static --------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory(SERVER_DIR, "index.html")


def migrate_roles():
    """owner -> admin (первый), остальные owner -> architect; CHECK на новые роли."""
    has_old = q1("SELECT COUNT(*) c FROM users WHERE role='owner'")["c"]
    sql = q1("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")["sql"] or ""
    if not has_old and "admin" in sql:
        return
    rows = q("SELECT * FROM users WHERE role='owner' ORDER BY id")
    mapping = {}
    for i, r in enumerate(rows):
        mapping[r["id"]] = "admin" if i == 0 else "architect"
    q("ALTER TABLE users RENAME TO users_old")
    q("""CREATE TABLE users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            display TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin','architect','student','agent')),
            password_hash TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created TEXT NOT NULL
        )""")
    for r in q("SELECT * FROM users_old ORDER BY id"):
        role = mapping.get(r["id"], r["role"] if r["role"] in
                           ("admin", "architect", "student", "agent") else "student")
        q("INSERT INTO users(id,username,display,role,password_hash,active,created) "
          "VALUES(?,?,?,?,?,?,?)",
          (r["id"], r["username"], r["display"], role,
           r["password_hash"], r["active"], r["created"]))
    q("DROP TABLE users_old")
    if not q1("SELECT id FROM users WHERE role='architect'"):
        q("INSERT INTO users(username,display,role,password_hash,active,created) "
          "VALUES('architect','Архитектор','architect',?,1,?)",
          (generate_password_hash("architect123"), now()))


if __name__ == "__main__":
    init_db()
    migrate_roles()
    seed()
    seed_help()
    seed_llm()
    export_board()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    app.run(host=os.environ.get("CRM_BIND", "0.0.0.0"), port=int(os.environ.get("CRM_PORT", 8090)), threaded=True)
