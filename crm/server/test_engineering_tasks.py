"""Тестовая CRM с отдельной SQLite и настоящим stdio MCP для DXF."""
import importlib.util
import io
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "agent-runtime"))
import ezdxf
import main as runtime


class Session:
    """Адаптация Flask test_client к интерфейсу HTTP-сессии рантайма."""
    def __init__(self, client):
        self.client = client

    def _request(self, method, url, data=None, files=None, **kwargs):
        form = dict(data or {})
        for key, (name, content) in (files or {}).items():
            form[key] = (io.BytesIO(content), name)
        response = self.client.open(url, method=method, data=form)
        return LocalResponse(response)

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)


class LocalResponse:
    def __init__(self, response):
        self.status_code = response.status_code
        self.content = response.data
        self.json = response.get_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.content)


class EngineeringQueue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        server = self.root / "crm/server"
        server.mkdir(parents=True)
        path = server / "app.py"
        shutil.copyfile(HERE / "app.py", path)
        spec = importlib.util.spec_from_file_location("isolated_crm", path)
        crm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(crm)
        self.addCleanup(crm.db.close)
        crm.init_db()
        crm.seed()
        self.app = crm
        self.web = crm.app.test_client()
        self.worker = runtime.CrmClient("")
        self.agent = crm.app.test_client()
        self.worker.s = Session(self.agent)
        for client, role in [(self.web, "architect"), (self.agent, "agent")]:
            with client.session_transaction() as session:
                session["uid"] = crm.q1("SELECT id FROM users WHERE role=?", (role,))["id"]

    def submit(self, name, data, op, layer=""):
        response = self.web.post("/api/tasks", data=dict(title="Тест", operation=op,
                                 source=(io.BytesIO(data), name), layer=layer))
        self.assertEqual(response.status_code, 201, response.data)
        return response.json["id"]

    def run_queue(self):
        self.assertTrue(runtime.execute_task({"limits": {}}, self.worker, None, None))

    def test_dxf_end_to_end(self):
        path = self.root / "drawing.dxf"
        doc = ezdxf.new()
        doc.layers.new("walls")
        doc.modelspace().add_line((0, 0), (1, 2), dxfattribs={"layer": "walls"})
        doc.modelspace().add_line((0, 0), (3, 4))
        doc.saveas(path)
        tid = self.submit(path.name, path.read_bytes(), "cad", "walls")
        url = f"/api/tasks/{tid}"
        self.assertEqual(self.web.post(url + "/move", json={"to": "review"}).status_code, 409)
        self.run_queue()
        self.assertEqual(self.web.get(url).json["task"]["status"], "review")
        csv = self.web.get(url + "/file/result").data.decode("utf-8-sig")
        self.assertIn("walls,LINE", csv)
        self.assertEqual(len(csv.splitlines()), 2)
        self.assertEqual(self.web.post(url + "/move", json={"to": "done"}).status_code, 200)

    def test_claim_failure_retry(self):
        tid = self.submit("broken.dxf", b"invalid", "cad")
        url = f"/api/tasks/{tid}"
        self.assertEqual(self.web.post(url + "/engineering/claim").status_code, 403)
        claim = self.agent.post(url + "/engineering/claim")
        self.assertEqual(self.agent.post(url + "/engineering/claim").status_code, 409)
        self.app.q("UPDATE engineering_jobs SET expires=0 WHERE task_id=?", (tid,))
        self.run_queue()
        task = self.web.get(url).json["task"]
        self.assertEqual(task["status"], "in_progress")
        self.assertTrue(task["engineering"]["error"])
        self.assertEqual(self.web.get(url+"/file/result").status_code, 404)
        self.assertEqual(self.agent.post(url+"/engineering/finish",
                         data={"token":claim.json["token"], "error":"stale"}).status_code, 409)
        self.assertEqual(self.web.post(url+"/engineering/retry").status_code, 200)
        self.assertEqual(self.web.get(url).json["task"]["status"], "queue")
