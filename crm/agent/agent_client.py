#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CRM-клиент для внешнего ИИ-агента (игровой ноутбук).
Только стандартная библиотека — не требует pip.

Использование:
    from agent_client import CrmClient
    crm = CrmClient("http://<KALI_IP>:8090", "agent", "agent123")
    crm.dashboard()
    crm.tasks()
    crm.move(3, "done", "Критерии выполнены, принято")
    crm.reply_question(1, "Ответ ученику...")
"""
import json
import urllib.request
import http.cookiejar


class CrmClient:
    def __init__(self, base_url, username, password):
        self.base = base_url.rstrip("/")
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj))
        self._call("/api/login", method="POST",
                   body={"username": username, "password": password})

    def _call(self, path, method="GET", body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())
                raise RuntimeError(err.get("error", "HTTP %d" % e.code))
            except json.JSONDecodeError:
                raise RuntimeError("HTTP %d" % e.code)

    # --- данные ---------------------------------------------------------------
    def me(self):
        return self._call("/api/me")

    def dashboard(self):
        return self._call("/api/dashboard")

    def tasks(self):
        return self._call("/api/tasks")["tasks"]

    def task(self, task_id):
        return self._call("/api/tasks/%d" % task_id)["task"]

    def users(self):
        return self._call("/api/users")["users"]

    def course(self, student_id=None):
        q = "?student_id=%d" % student_id if student_id else ""
        return self._call("/api/course" + q)

    def questions(self):
        return self._call("/api/questions")["questions"]

    def question_messages(self, qid):
        return self._call("/api/questions/%d/messages" % qid)

    def automation_log(self):
        return self._call("/api/automation/log")

    # --- действия -------------------------------------------------------------
    def create_task(self, title, assignee_id, module="00", due="",
                    description="", lesson_num=""):
        return self._call("/api/tasks", method="POST", body={
            "title": title, "assignee_id": assignee_id, "module": module,
            "due": due, "description": description, "lesson_num": lesson_num})

    def move(self, task_id, status, comment=""):
        if comment:
            self.comment(task_id, comment)
        return self._call("/api/tasks/%d/move" % task_id, method="POST",
                          body={"to": status})

    def comment(self, task_id, text):
        return self._call("/api/tasks/%d/comments" % task_id, method="POST",
                          body={"body": text})

    def reply_question(self, qid, text):
        return self._call("/api/questions/%d/messages" % qid, method="POST",
                          body={"body": text})

    def close_question(self, qid):
        return self._call("/api/questions/%d/close" % qid, method="POST")

    def assign_lesson(self, student_id, module, lesson_num, title):
        return self._call("/api/course/assign", method="POST", body={
            "student_id": student_id, "module": module,
            "lesson_num": lesson_num, "title": title})

    def run_automation(self):
        return self._call("/api/automation/run", method="POST")


if __name__ == "__main__":
    # Быстрая самопроверка: список задач и дашборд
    import sys
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8090"
    crm = CrmClient(base, "agent", "agent123")
    d = crm.dashboard()
    print("Активные:", d["counts"]["queue"] + d["counts"]["in_progress"],
          "| На проверке:", d["counts"]["review"],
          "| Непрочитанных вопросов:", d["unread_questions"])
    for t in crm.tasks():
        print(f"  #{t['id']} [{t['status']}] {t['title']}")
