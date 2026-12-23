"""Реестр документов и передач между разделами рабочего проекта."""
import io
from pathlib import Path

from flask import abort, jsonify, request, send_file
from project_preview import preview, PreviewError

FORMATS = {".pdf", ".dwg", ".dxf", ".doc", ".docx", ".lir", ".ifc", ".xlsx"}
STAGES = ("Исходные данные и ГП", "Эскиз и модель АР", "Опалубочные планы КЖ",
          "Расчёт и корректировка", "Координация разделов", "Проверка и выпуск")
LIMIT = 20 * 1024 * 1024
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, name TEXT NOT NULL, owner INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS project_files(
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL, series INTEGER, revision INTEGER NOT NULL,
 name TEXT NOT NULL, section TEXT NOT NULL, block TEXT NOT NULL, floor TEXT NOT NULL,
 author INTEGER NOT NULL, created TEXT NOT NULL, data BLOB NOT NULL, preview BLOB, mime TEXT,
 UNIQUE(project,series,revision));
CREATE TABLE IF NOT EXISTS project_reviews(
 id INTEGER PRIMARY KEY, project INTEGER NOT NULL, source INTEGER NOT NULL, reference INTEGER,
 kind TEXT NOT NULL, recipient TEXT NOT NULL, note TEXT NOT NULL, author INTEGER NOT NULL,
 created TEXT NOT NULL, resolution TEXT, resolved_file INTEGER, reviewer INTEGER, resolved_at TEXT);
"""


def inline_preview(data, mime):
    response = send_file(io.BytesIO(data), mimetype=mime)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return response


def preview_attachment(name, original):
    try:
        data, mime = preview(name, original)
    except PreviewError as exc:
        return jsonify(error=str(exc)), 422
    return inline_preview(data, mime)


def register(app, db, lock, q, q1, require_role, now):
    prefix = "/api/projects"

    def user():
        u, _, code = require_role("admin", "architect", "student", "agent")
        if not u:
            abort(code)
        return u

    def access(pid):
        u = user()
        project = q1("SELECT * FROM projects WHERE id=?", (pid,))
        if not project or (u["role"] == "student" and project["owner"] != u["id"]):
            abort(404)
        return u

    def file_in(pid, fid):
        if not q1("SELECT id FROM project_files WHERE project=? AND id=?", (pid, fid)):
            abort(404)

    @app.get(prefix)
    def list_projects():
        u = user()
        return jsonify(projects=q("SELECT id,name FROM projects WHERE owner=? OR ?!='student' ORDER BY id DESC",
                                  (u["id"], u["role"])))

    @app.post(prefix)
    def create_project():
        u = user()
        name = (request.json.get("name") or "").strip()
        if not name or len(name) > 160:
            return jsonify(error="Введите название до 160 символов"), 400
        with lock, db:
            pid = db.execute("INSERT INTO projects(name,owner) VALUES(?,?)", (name, u["id"])).lastrowid
        return jsonify(id=pid), 201

    @app.get(prefix + "/<int:pid>")
    def project_register(pid):
        u = access(pid)
        files = q("SELECT f.id,series,revision,name,section,block,floor,display AS author,f.created "
                  "FROM project_files f JOIN users u ON u.id=f.author WHERE project=? ORDER BY f.id DESC", (pid,))
        reviews = q("SELECT r.*,u.display AS initiator,v.display AS checked_by FROM project_reviews r "
                    "JOIN users u ON r.author=u.id LEFT JOIN users v ON r.reviewer=v.id "
                    "WHERE project=? ORDER BY r.id DESC", (pid,))
        tasks = q("SELECT t.id,t.title,t.status,t.project_file_id FROM tasks t JOIN project_files f "
                  "ON t.project_file_id=f.id WHERE f.project=? AND (?!='student' OR t.assignee_id=?) "
                  "ORDER BY t.id DESC", (pid,u["role"],u["id"]))
        return jsonify(files=files, reviews=reviews, tasks=tasks, stages=STAGES)

    @app.post(prefix + "/<int:pid>/files")
    def add_file(pid):
        u = access(pid)
        form = request.form
        upload = request.files.get("file")
        name = Path((upload.filename or "").replace("\\", "/")).name if upload else ""
        if Path(name).suffix.lower() not in FORMATS:
            return jsonify(error="Поддерживаются PDF, DOC, DOCX, DWG, DXF, LIR, IFC и XLSX"), 400
        data = upload.stream.read(LIMIT + 1)
        if not 0 < len(data) <= LIMIT:
            return jsonify(error="Приложите непустой файл до 20 МиБ"), 400
        series = form.get("series", type=int)
        section, block, floor = [form.get(key, "").strip()[:100] for key in ("section","block","floor")]
        with lock, db:
            db.execute("BEGIN IMMEDIATE")
            revision = 1
            if series:
                last = db.execute("SELECT revision,section,block,floor,name FROM project_files "
                                  "WHERE project=? AND series=? ORDER BY revision DESC LIMIT 1", (pid,series)).fetchone()
                if not last:
                    abort(404)
                if Path(last["name"]).suffix.lower() != Path(name).suffix.lower():
                    return jsonify(error="Для новой версии нужен тот же формат"), 400
                section, block, floor = last["section"], last["block"], last["floor"]
                revision = last["revision"] + 1
            if not section:
                return jsonify(error="Укажите раздел проекта"), 400
            fid = db.execute("INSERT INTO project_files(project,series,revision,name,section,block,floor,author,created,data) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (pid,series,revision,name,section,block,floor,u["id"],now(),data)).lastrowid
            if not series:
                db.execute("UPDATE project_files SET series=? WHERE id=?", (fid,fid))
        return jsonify(id=fid), 201

    @app.get(prefix + "/<int:pid>/files/<int:fid>/<action>")
    def get_project_file(pid, fid, action):
        access(pid)
        if action not in ("original", "preview"):
            abort(404)
        meta = q1("SELECT name,mime FROM project_files WHERE project=? AND id=?", (pid,fid))
        if not meta:
            abort(404)
        if action == "original":
            data = q1("SELECT data FROM project_files WHERE id=?", (fid,))["data"]
            return send_file(io.BytesIO(data), download_name=meta["name"], as_attachment=True)
        if meta["mime"]:
            data = q1("SELECT preview FROM project_files WHERE id=?", (fid,))["preview"]
            mime = meta["mime"]
        else:
            original = q1("SELECT data FROM project_files WHERE id=?", (fid,))["data"]
            try:
                data, mime = preview(meta["name"], original)
            except PreviewError as exc:
                return jsonify(error=str(exc)), 422
            if Path(meta["name"]).suffix.lower() != ".pdf":
                q("UPDATE project_files SET preview=?,mime=? WHERE id=?", (data,mime,fid))
        return inline_preview(data, mime)

    @app.post(prefix + "/<int:pid>/reviews")
    def add_review(pid):
        u = access(pid)
        body = request.json
        source, reference = body.get("source"), body.get("reference")
        file_in(pid, source)
        if reference:
            file_in(pid, reference)
        stage = body.get("stage", "Координация разделов")
        if stage not in STAGES:
            return jsonify(error="Неизвестный этап"), 400
        kind = body.get("kind")
        note, recipient = [str(body.get(k) or "").strip() for k in ("note","recipient")]
        if kind not in ("Замечание","Передача на согласование","Запрос исходных данных") or not recipient or not note:
            return jsonify(error="Укажите вид записи, адресата и содержание"), 400
        q("INSERT INTO project_reviews(project,source,reference,kind,recipient,note,author,created,stage) "
          "VALUES(?,?,?,?,?,?,?,?,?)", (pid,source,reference,kind,recipient[:100],note[:4000],u["id"],now(),stage))
        return jsonify(ok=True), 201

    @app.post(prefix + "/<int:pid>/reviews/<int:rid>/resolve")
    def resolve_review(pid,rid):
        u = access(pid)
        if u["role"] not in ("admin","architect"):
            abort(403)
        body = request.json
        file_in(pid,body.get("file"))
        note = (body.get("resolution") or "").strip()
        if not note:
            return jsonify(error="Запишите результат проверки"), 400
        with lock, db:
            if not db.execute("UPDATE project_reviews SET resolution=?,resolved_file=?,reviewer=?,resolved_at=? "
                              "WHERE project=? AND id=? AND resolution IS NULL",
                              (note[:4000],body["file"],u["id"],now(),pid,rid)).rowcount:
                return jsonify(error="Запись уже закрыта или отсутствует"), 409
        return jsonify(ok=True)

    return access
