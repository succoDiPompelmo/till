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
    result = run(app.handle("GET", "/api/admin/balances", {}, {}, ""))
    assert result.status == 404
    result = run(app.handle("GET", "/api/admin/balance-history", {}, {}, ""))
    assert result.status == 404


def test_admin_balances_include_totals_and_missing_openings(run, admin, repo):
    run(repo.set_opening_balance("BBVA", 10000, "EUR", "2026-10-01 00:00:00"))
    run(repo.set_opening_balance("BBVA", 2500, "USD", "2026-10-01 00:00:00"))
    run(repo.add_account("Cash"))
    run(repo.set_opening_balance("Cash", -500, "EUR", "2026-10-01 00:00:00"))
    run(repo.add_expense(amount_cents=-200, currency="EUR", spent_at="2026-10-02 00:00:00",
                         source="telegram", account="BBVA"))
    result = call(run, admin, "GET", "/api/admin/balances")
    assert result.status == 200
    assert result.body["totals"] == {"EUR": 9700}
    assert result.body["non_eur_excluded"] is True
    assert {(row["account"], row["currency"], row["balance_cents"]) for row in result.body["balances"]} == {
        ("BBVA", "EUR", 10200), ("Cash", "EUR", -500),
    }
    assert any(row["account"] == "Prima Welfare" and row["currency"] == "EUR"
               for row in result.body["missing_openings"])

def test_monthly_balances_use_local_month_ends_and_openings(run, admin, repo):
    run(repo.add_account("Cash"))
    run(repo.set_opening_balance("BBVA", 100000, "EUR", "2025-12-01 00:00:00"))
    run(repo.set_opening_balance("Cash", 20000, "EUR", "2026-02-01 00:00:00"))
    run(repo.set_opening_balance("BBVA", 5000, "USD", "2026-03-01 00:00:00"))
    for cents, date, account in [
        (9999, "2025-11-30 12:00:00", "BBVA"),
        (10000, "2026-01-31 22:59:59", "BBVA"),
        (500, "2026-01-31 23:00:00", "BBVA"),
        (-1000, "2026-03-15 12:00:00", "Cash"),
    ]:
        run(repo.add_expense(amount_cents=cents, currency="EUR", spent_at=date, source="telegram", account=account))
    run(repo.add_income("BBVA", 4000, "EUR", "2026-02-10 12:00:00"))
    run(repo.add_transfer("BBVA", "Cash", 3000, "EUR", "2026-02-15 12:00:00"))
    result = call(run, admin, "GET", "/api/admin/balance-history", query={"year": "2026"})
    assert result.status == 200
    history = {(row["month"], row["account"], row["currency"]): row["balance_cents"]
               for row in result.body["history"]}
    assert history[1, "BBVA", "EUR"] == 90000
    assert (1, "Cash", "EUR") not in history
    assert (2, "BBVA", "USD") not in history
    assert history[2, "BBVA", "EUR"] == 90500
    assert history[2, "Cash", "EUR"] == 23000
    assert history[3, "Cash", "EUR"] == 24000
    assert (3, "BBVA", "USD") not in history
    series = {(row["account"], row["currency"]): row for row in result.body["series"]}
    assert series["BBVA", "EUR"]["start_cents"] == 100000
    assert series["BBVA", "EUR"]["changes"] == {
        "2026-01-31": -10000, "2026-02-01": -500,
        "2026-02-10": 4000, "2026-02-15": -3000,
    }
    assert series["Cash", "EUR"]["opened_on"] == "2026-02-01"
    assert series["Cash", "EUR"]["changes"] == {
        "2026-02-01": 20000, "2026-02-15": 3000, "2026-03-15": 1000,
    }
    assert ("BBVA", "USD") not in series
    assert result.body["non_eur_excluded"] is True
    assert {row["account"] for row in result.body["missing_openings"]} >= {"Prima Welfare"}
    for year in ("", "year", "20260", "0000", "9999"):
        assert call(run, admin, "GET", "/api/admin/balance-history", query={"year": year}).status == 400


def test_daily_balance_events_leap_day_dst_and_carry_forward(run, admin, repo):
    run(repo.set_opening_balance("BBVA", 0, "EUR", "2024-02-28 23:00:00"))
    run(repo.add_expense(amount_cents=500, currency="EUR", spent_at="2024-02-29 22:59:59",
                         source="telegram", account="BBVA"))
    run(repo.add_expense(amount_cents=-200, currency="EUR", spent_at="2024-03-31 22:00:00",
                         source="telegram", account="BBVA"))
    result = call(run, admin, "GET", "/api/admin/balance-history", query={"year": "2024"})
    [series] = result.body["series"]
    assert series["opened_on"] == "2024-02-29"
    assert series["changes"] == {"2024-02-29": -500, "2024-04-01": 200}
    next_year = call(run, admin, "GET", "/api/admin/balance-history", query={"year": "2025"})
    assert next_year.body["series"][0]["start_cents"] == -300
    assert next_year.body["series"][0]["changes"] == {}


def test_preview_validation_atomic_import_and_update(run, admin, repo):
    app = admin
    rows = [{**ROW, "tags": [" Electricity ", "home", "electricity"]},
            {"date": "2026-10-16T10:30:00+02:00", "amount": "-2", "currency": "EUR"}]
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


def test_admin_rejects_non_eur_and_preserves_external_records(run, admin, repo):
    for row in [
        {**ROW, "currency": "USD"}, {**ROW, "amount": "$10"},
        {**ROW, "amount": "USD 10", "currency": "EUR"},
        {**ROW, "amount": "EUR 10 USD"},
    ]:
        result = call(run, admin, "POST", body={"expenses": [ROW, row]})
        assert result.status == 400
        assert "Only EUR" in result.body["rows"][0]["error"]
    assert run(repo.latest()) == []
    foreign = run(repo.add_expense(amount_cents=500, currency="USD", spent_at="2026-10-15 12:00:00",
                                   source="telegram", account="BBVA", category="food"))
    result = call(run, admin, "GET", query={"period": "2026-10"})
    assert result.body["expenses"] == [] and result.body["non_eur_excluded"] is True
    result = call(run, admin, "PUT", f"/api/admin/expenses/{foreign.id}", ROW)
    assert result.status == 400 and "Only EUR" in result.body["error"]
    assert run(repo.get(foreign.id)).currency == "USD"


@pytest.mark.parametrize("kind", ["expense", "fund", "transfer"])
def test_non_eur_warning_detects_all_record_types(run, admin, repo, kind):
    assert not call(run, admin, "GET", "/api/admin/accounts").body["non_eur_excluded"]
    if kind == "expense":
        run(repo.add_expense(amount_cents=100, currency="USD", spent_at="2026-01-01 00:00:00", source="telegram"))
    elif kind == "fund":
        run(repo.set_opening_balance("BBVA", 100, "USD", "2026-01-01 00:00:00"))
    else:
        run(repo.add_transfer("BBVA", "Revolut", 100, "USD", "2026-01-01 00:00:00"))
    assert call(run, admin, "GET", "/api/admin/accounts").body["non_eur_excluded"]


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

def test_analysis_covers_all_expenses_refunds_and_local_months(run, admin, repo):
    rows = [
        {**ROW, "date": "2026-10-01", "amount": "10", "merchant": "Shop", "category": "food"},
        {**ROW, "date": "2026-10-31T23:30", "amount": "-2", "merchant": "Shop", "category": "food"},
        {**ROW, "date": "2026-09-30T23:30", "amount": "5"},
    ]
    assert call(run, admin, "POST", body={"expenses": rows + [rows[0]] * 100}).status == 201
    run(repo.add_expense(amount_cents=300, currency="USD", spent_at="2026-11-01 12:00:00",
                         source="telegram", category="food"))
    result = call(run, admin, "GET", "/api/admin/analysis", query={"period": "2026-10"})
    assert result.status == 200
    groups = {(r["dimension"], r["label"], r["currency"]): (r["amount_cents"], r["count"])
              for r in result.body["breakdowns"]}
    assert groups[("category", "food", "EUR")] == (100800, 102)
    assert groups[("merchant", "Shop", "EUR")] == (100800, 102)
    assert groups[("account", "BBVA", "EUR")] == (100800, 102)
    trend = {(r["month"], r["currency"]): (r["amount_cents"], r["count"])
             for r in result.body["trends"]}
    assert trend == {("09", "EUR"): (500, 1), ("10", "EUR"): (100800, 102)}
    assert result.body["non_eur_excluded"] is True
    empty = call(run, admin, "GET", "/api/admin/analysis", query={"period": "2025-01"})
    assert empty.body == {"breakdowns": [], "trends": [], "non_eur_excluded": True}
    for period in ("month", "2026-13", "9999-12"):
        assert call(run, admin, "GET", "/api/admin/analysis", query={"period": period}).status == 400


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


@pytest.mark.parametrize("use_environment", [True, False])
def test_admin_startup_credentials(monkeypatch, use_environment):
    spec = importlib.util.spec_from_file_location("admin_server", Path(__file__).parent.parent / "scripts" / "admin_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    account_id = "a" * 32
    database_id = "12345678-1234-1234-1234-123456789abc"
    captured = {}
    for name in ("ADMIN_CLOUDFLARE_ACCOUNT_ID", "ADMIN_D1_DATABASE_ID", "ADMIN_CLOUDFLARE_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    if use_environment:
        monkeypatch.setenv("ADMIN_CLOUDFLARE_ACCOUNT_ID", account_id)
        monkeypatch.setenv("ADMIN_D1_DATABASE_ID", database_id)
        monkeypatch.setenv("ADMIN_CLOUDFLARE_API_TOKEN", "environment-token")
        monkeypatch.setattr(module.getpass, "getpass", lambda prompt: pytest.fail("Unexpected token prompt"))
        monkeypatch.setattr("sys.argv", ["admin_server.py"])
    else:
        monkeypatch.setenv("ADMIN_CLOUDFLARE_ACCOUNT_ID", "overridden")
        monkeypatch.setenv("ADMIN_D1_DATABASE_ID", "overridden")
        monkeypatch.setattr(module.getpass, "getpass", lambda prompt: "prompt-token")
        monkeypatch.setattr("sys.argv", ["admin_server.py", account_id, database_id])

    def database(account, database, token):
        captured.update(account=account, database=database, token=token)
        return D1ApiDatabase(account, database, token)

    class Server:
        server_port = 8765

        def __init__(self, address, handler):
            pass

        def serve_forever(self):
            pass

        def server_close(self):
            pass

    monkeypatch.setattr(module, "D1ApiDatabase", database)
    monkeypatch.setattr(module, "ThreadingHTTPServer", Server)
    module.main()
    assert captured == {
        "account": account_id, "database": database_id,
        "token": "environment-token" if use_environment else "prompt-token",
    }


def test_admin_startup_requires_ids_before_prompt(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("admin_server", Path(__file__).parent.parent / "scripts" / "admin_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv("ADMIN_CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("ADMIN_D1_DATABASE_ID", raising=False)
    monkeypatch.setattr("sys.argv", ["admin_server.py"])
    monkeypatch.setattr(module.getpass, "getpass", lambda prompt: pytest.fail("Unexpected token prompt"))
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    assert "Provide account and database IDs" in capsys.readouterr().err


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
        for path in ("/", "/analysis", "/expenses"):
            client.request("GET", path, headers={"Host": host})
            response = client.getresponse()
            assert response.status == 200 and b"Till admin" in response.read()
        client.request("GET", "/api/admin/accounts", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and "BBVA" in json.loads(response.read())["accounts"]
        client.request("GET", "/api/admin/balances", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())["totals"] == {}
        client.request("POST", "/api/admin/expenses", json.dumps({"expenses": [ROW] * 500, "preview": True}), headers)
        response = client.getresponse()
        assert response.status == 200 and len(json.loads(response.read())["expenses"]) == 500
        assert len(requests) == 6  # warning checks plus accounts, balances, and one query for the preview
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
        client.request("GET", "/api/admin/analysis?period=2026-10", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())["trends"][0]["amount_cents"] == 700
        client.request("GET", "/api/admin/balance-history?year=2026", headers={"Host": host})
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())["history"] == []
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
