"""Local browser interface for the deployed Till D1 database."""

import argparse
import asyncio
import csv
import getpass
import io
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from till.admin import AdminApp
from till.config import Config
from till.d1_api import D1ApiDatabase, D1Error
from till.repository import Repository

ASSETS = Path(__file__).parent / "admin"
MAX_BODY = 5 * 1024 * 1024


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def respond(self, status, data, content_type="application/json; charset=utf-8"):
            if not isinstance(data, bytes):
                data = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def allowed_host(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def do_GET(self):
            if not self.allowed_host():
                return self.respond(403, {"error": "Invalid host"})
            path = urlsplit(self.path).path
            assets = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/analysis": ("index.html", "text/html; charset=utf-8"),
                      "/expenses": ("index.html", "text/html; charset=utf-8"),
                      "/balance-chart.js": ("balance-chart.js", "text/javascript; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
            if path in assets and not urlsplit(self.path).query:
                name, kind = assets[path]
                return self.respond(200, (ASSETS / name).read_bytes(), kind)
            if path in ("/api/admin/accounts", "/api/admin/balances", "/api/admin/balance-history",
                        "/api/admin/expenses", "/api/admin/analysis"):
                return self.admin("GET", "")
            self.respond(404, {"error": "Not found"})

        def read_body(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise ValueError("Content-Length required")
            if not 0 <= length <= MAX_BODY:
                raise ValueError("Request exceeds 5 MB")
            return self.rfile.read(length)

        def write_request(self):
            if not self.allowed_host() or self.headers.get("Origin") != f"http://127.0.0.1:{self.server.server_port}":
                return self.respond(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.respond(415, {"error": "JSON required"})
            try:
                body = self.read_body()
            except ValueError as exc:
                return self.respond(400, {"error": str(exc)})
            path = urlsplit(self.path).path
            if path == "/csv" and self.command == "POST":
                try:
                    data = json.loads(body)
                    text, delimiter = data["text"], data["delimiter"]
                    if not isinstance(text, str) or delimiter not in (",", ";", "\t", "|"):
                        raise ValueError("Invalid CSV input")
                    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), delimiter=delimiter, strict=True)
                    headers = next(reader, None)
                    rows = list(reader)
                    if not headers or not rows or len(rows) > 500:
                        raise ValueError("CSV must have a header and 1 to 500 data rows")
                    if any(len(row) != len(headers) for row in rows):
                        raise ValueError("Every CSV row must have the same number of columns as the header")
                except (ValueError, KeyError, TypeError, csv.Error, json.JSONDecodeError) as exc:
                    return self.respond(400, {"error": str(exc)})
                return self.respond(200, {"headers": headers, "rows": rows})
            if (path == "/api/admin/expenses" and self.command == "POST") or (
                re.fullmatch(r"/api/admin/expenses/[1-9][0-9]{0,17}", path) and self.command == "PUT"
            ):
                try:
                    return self.admin(self.command, body.decode("utf-8"))
                except UnicodeDecodeError:
                    return self.respond(400, {"error": "Body must be UTF-8"})
            self.respond(404, {"error": "Not found"})

        do_POST = write_request
        do_PUT = write_request

        def admin(self, method, body):
            url = urlsplit(self.path)
            try:
                result = asyncio.run(app.handle(method, url.path, dict(parse_qsl(url.query)), body))
            except D1Error as exc:
                return self.respond(502, {"error": str(exc)})
            self.respond(result.status, result.body)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account_id", nargs="?", default=os.environ.get("ADMIN_CLOUDFLARE_ACCOUNT_ID"),
                        help="Cloudflare account ID (or ADMIN_CLOUDFLARE_ACCOUNT_ID)")
    parser.add_argument("database_id", nargs="?", default=os.environ.get("ADMIN_D1_DATABASE_ID"),
                        help="D1 database ID (UUID; or ADMIN_D1_DATABASE_ID)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timezone", default="Europe/Rome", help="Match the deployed Worker's TIMEZONE (default: Europe/Rome)")
    parser.add_argument("--currency", default="EUR", help="Admin currency (EUR only)")
    args = parser.parse_args()
    if not args.account_id or not args.database_id:
        parser.error("Provide account and database IDs as arguments or ADMIN_CLOUDFLARE_ACCOUNT_ID and ADMIN_D1_DATABASE_ID")
    try:
        ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        parser.error("Invalid timezone")
    if args.currency.upper() != "EUR":
        parser.error("The admin panel supports EUR only")
    token = os.environ.get("ADMIN_CLOUDFLARE_API_TOKEN")
    if token is None:
        token = getpass.getpass("Cloudflare API token: ")
    token = token.strip()
    try:
        db = D1ApiDatabase(args.account_id, args.database_id, token)
    except ValueError as exc:
        parser.error(str(exc))
    config = Config(timezone=args.timezone, default_currency=args.currency.upper())
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(AdminApp(Repository(db), config)))
    print(f"Admin: http://127.0.0.1:{server.server_port} (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
