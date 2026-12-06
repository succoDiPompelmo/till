import http.client
import importlib.util
import json
import sqlite3
import threading
import pytest
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

from conftest import MIGRATIONS, NOW
from till.admin import AdminApp
from till.config import Config
from till.d1_api import D1ApiDatabase, D1Error
from till.repository import Repository

ROW = {"date": "2026-10-15", "amount": "12,50", "description": "Lunch", "account": "bbva"}


def call(run, app, method, path="/api/admin/expenses", body=None, query=None):
    return run(app.handle(method, path, query or {}, json.dumps(body) if body is not None else ""))


def test_worker_does_not_expose_admin_routes(run, app):
    result = run(app.handle("GET", "/api/admin/expenses", {}, {}, ""))
    assert result.status == 404


def test_preview_validation_atomic_import_and_update(run, admin, repo):
    app = admin
    rows = [{**ROW, "tags": [" Electricity ", "home", "electricity"]},
            {"date": "2026-10-16T10:30:00+02:00", "amount": "-2", "currency": "USD"}]
    preview = call(run, app, "POST", body={"expenses": rows, "preview": True})
    assert preview.status == 200
    assert preview.body["expenses"][0]["spent_at"] == "2026-10-14 22:00:00"
    assert preview.body["expenses"][0]["account"] == "BBVA"
    assert preview.body["expenses"][0]["tags"] == ["Electricity", "home"]
    assert run(repo.latest()) == []
    bad = call(run, app, "POST", body={"expenses": [ROW, {**ROW, "date": "wrong"}]})
    assert bad.status == 400 and bad.body["rows"][0]["row"] == 2
    assert run(repo.latest()) == []
    saved = call(run, app, "POST", body={"expenses": rows})
    assert saved.status == 201 and len(saved.body["expenses"]) == 2
    first = saved.body["expenses"][0]
    assert first["source"] == "admin"
    assert first["tags"] == ["Electricity", "home"]
    assert saved.body["expenses"][1]["amount_cents"] == -200
    updated = call(run, app, "PUT", f"/api/admin/expenses/{first['id']}",
                   {**ROW, "date": "2026-10-15T12:00:00+02:00", "amount": "15", "account": ""})
    assert updated.status == 200
    expense = run(repo.get(first["id"]))
    assert (expense.amount_cents, expense.account, expense.spent_at) == (1500, None, "2026-10-15 10:00:00")
    assert expense.tags == []
    assert call(run, app, "PUT", "/api/admin/expenses/99999", ROW).status == 404


def test_invalid_rows_and_period(run, admin, repo):
    app = admin
    for row in [
        {**ROW, "amount": "12.3.4"}, {**ROW, "amount": "10 lunch"},
        {**ROW, "amount": "0"}, {**ROW, "currency": "EU"},
        {**ROW, "account": "unknown"}, {**ROW, "date": ""},
        {**ROW, "date": "2026-03-29T02:30:00"},
        {**ROW, "amount": "99999999999999999999999999999999999999999"},
        {**ROW, "tags": "Electricity"},
        {**ROW, "tags": [1]},
        {**ROW, "tags": ["x" * 41]},
        {**ROW, "tags": ["tag"] * 21},
    ]:
        assert call(run, app, "POST", body={"expenses": [row]}).status == 400
    assert call(run, app, "POST", body={"expenses": []}).status == 400
    assert call(run, app, "POST", body={"expenses": [ROW] * 501}).status == 400
    assert call(run, app, "GET", query={"period": "nonsense"}).status == 400
    assert run(repo.latest()) == []


def test_admin_pagination(run, admin):
    app = admin
    call(run, app, "POST", body={"expenses": [ROW] * 101})
    first = call(run, app, "GET", query={"period": "2026-10"})
    second = call(run, app, "GET", query={"period": "2026-10", "offset": "100"})
    assert len(first.body["expenses"]) == 100 and first.body["has_more"]
    assert len(second.body["expenses"]) == 1 and not second.body["has_more"]
    assert first.body["expenses"][-1]["id"] != second.body["expenses"][0]["id"]


def test_fresh_migrations_accept_new_expense_sources():
    conn = sqlite3.connect(":memory:")
    for path in sorted(MIGRATIONS.glob("*.sql")):
        conn.executescript(path.read_text(encoding="utf-8"))
    conn.execute("INSERT INTO expenses (amount_cents, currency, source, spent_at) VALUES (100, 'EUR', 'csv', '2026-01-01 00:00:00')")
    assert conn.execute("SELECT source FROM expenses").fetchone() == ("csv",)
    assert conn.execute("SELECT tags FROM expenses").fetchone() == ("[]",)


def test_local_server_csv_and_origin():
    spec = importlib.util.spec_from_file_location("admin_server", Path(__file__).parent.parent / "scripts" / "admin_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(None))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        host = f"127.0.0.1:{server.server_port}"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
        body = json.dumps({"text": 'Date;Memo\n2026-01-01;"hello; world"\n', "delimiter": ";"})
        conn.request("POST", "/csv", body, {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["rows"] == [["2026-01-01", "hello; world"]]
        conn.request("POST", "/csv", body, {"Host": host, "Origin": "https://evil.example", "Content-Type": "application/json"})
        response = conn.getresponse()
        assert response.status == 403
        response.read()
        conn.request("GET", "/", headers={"Host": "evil.example"})
        response = conn.getresponse()
        assert response.status == 403
        response.read()
        conn.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_admin_server_uses_d1_rest_for_all_operations(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    for path in sorted(MIGRATIONS.glob("*.sql")):
        conn.executescript(path.read_text(encoding="utf-8"))
    requests = []

    class Response(BytesIO):
        pass

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == (
                "https://api.cloudflare.com/client/v4/accounts/"
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/d1/database/"
                "12345678-1234-1234-1234-123456789abc/query"
            )
            assert request.get_header("Authorization") == "Bearer test-token"
            query = json.loads(request.data)
            requests.append(query)
            cursor = conn.execute(query["sql"], query["params"])
            rows = [dict(row) for row in cursor.fetchall()]
            conn.commit()
            return Response(json.dumps({"success": True, "result": [{"success": True, "results": rows}]}).encode())

    monkeypatch.setattr("till.d1_api.build_opener", lambda *args: Opener())
    spec = importlib.util.spec_from_file_location("admin_server", Path(__file__).parent.parent / "scripts" / "admin_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = D1ApiDatabase("a" * 32, "12345678-1234-1234-1234-123456789abc", "test-token")
    admin = AdminApp(Repository(db), Config(timezone="Europe/Rome"), now=NOW)
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.make_handler(admin))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        host = f"127.0.0.1:{server.server_port}"
        client = http.client.HTTPConnection("127.0.0.1", server.server_port)
        headers = {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json"}
        client.request("GET", "/api/admin/accounts", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and "BBVA" in json.loads(response.read())["accounts"]
        client.request("POST", "/api/admin/expenses", json.dumps({"expenses": [ROW] * 500, "preview": True}), headers)
        response = client.getresponse()
        assert response.status == 200 and len(json.loads(response.read())["expenses"]) == 500
        assert len(requests) == 2  # one accounts query, regardless of batch size
        client.request("POST", "/api/admin/expenses", json.dumps({"expenses": [ROW]}), headers)
        response = client.getresponse()
        assert response.status == 201
        expense = json.loads(response.read())["expenses"][0]
        client.request("PUT", f"/api/admin/expenses/{expense['id']}", json.dumps({**ROW, "amount": "7"}), headers)
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())["expense"]["amount_cents"] == 700
        client.request("GET", "/api/admin/expenses?period=2026-10", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())["expenses"][0]["amount_cents"] == 700
        assert all("api.cloudflare.com" not in request["sql"] for request in requests)
        client.close()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        conn.close()


def test_d1_transport_surfaces_errors_and_does_not_leak_token(monkeypatch, run):
    db = D1ApiDatabase("a" * 32, "12345678-1234-1234-1234-123456789abc", "test-token")

    class Opener:
        def open(self, request, timeout):
            return BytesIO(json.dumps({"success": False, "errors": [{"message": "failed test-token"}]}).encode())

    monkeypatch.setattr("till.d1_api.build_opener", lambda *args: Opener())
    with pytest.raises(D1Error, match=r"failed \[redacted\]"):
        run(db.all("SELECT 1"))

    class FailedOpener:
        def open(self, request, timeout):
            body = json.dumps({"errors": [{"message": "invalid token test-token"}]}).encode()
            raise HTTPError(request.full_url, 403, "Forbidden", {}, BytesIO(body))

    monkeypatch.setattr("till.d1_api.build_opener", lambda *args: FailedOpener())
    with pytest.raises(D1Error, match=r"HTTP 403.*invalid token \[redacted\]"):
        run(db.all("SELECT 1"))

    class OfflineOpener:
        def open(self, request, timeout):
            raise URLError("unavailable")

    monkeypatch.setattr("till.d1_api.build_opener", lambda *args: OfflineOpener())
    with pytest.raises(D1Error, match="before retrying a save"):
        run(db.all("SELECT 1"))
