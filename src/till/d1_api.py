"""D1 REST transport for the local admin; no Worker invocation is required."""

import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


class D1Error(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class D1ApiDatabase:
    def __init__(self, account_id: str, database_id: str, token: str):
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account_id):
            raise ValueError("Cloudflare account ID must be 32 hexadecimal characters")
        try:
            database_id = str(UUID(database_id))
        except ValueError as exc:
            raise ValueError("D1 database ID must be a UUID") from exc
        if not token.strip() or "\r" in token or "\n" in token:
            raise ValueError("Cloudflare API token is invalid")
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/d1/database/{database_id}/query"
        self.token = token

    def _error_detail(self, data: Any) -> str:
        if not isinstance(data, dict) or not isinstance(data.get("errors"), list):
            return ""
        messages = [
            str(error.get("message", ""))
            for error in data["errors"] if isinstance(error, dict)
        ]
        return "; ".join(message for message in messages if message).replace(self.token, "[redacted]")

    def _query(self, sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
        request = Request(
            self.url,
            data=json.dumps({"sql": sql, "params": list(params)}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with build_opener(_NoRedirect).open(request, timeout=30) as response:
                body = response.read(5 * 1024 * 1024 + 1)
        except HTTPError as exc:
            try:
                detail = self._error_detail(json.loads(exc.read(65536)))
            except (UnicodeDecodeError, json.JSONDecodeError):
                detail = ""
            message = f"Cloudflare D1 API returned HTTP {exc.code}."
            if detail:
                message += f" {detail}"
            else:
                message += " Check the token, permissions and database IDs."
            raise D1Error(message) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise D1Error("Cloudflare D1 API could not be reached. Check the database before retrying a save.") from exc
        if len(body) > 5 * 1024 * 1024:
            raise D1Error("Cloudflare D1 API response exceeded 5 MB.")
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise D1Error("Cloudflare D1 API returned invalid JSON.") from exc
        if not isinstance(data, dict):
            raise D1Error("Cloudflare D1 API returned an invalid response.")
        if data.get("success") is not True:
            detail = self._error_detail(data)
            raise D1Error(f"Cloudflare D1 query failed: {detail or 'unknown API error'}")
        result = data.get("result")
        if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
            raise D1Error("Cloudflare D1 API returned an invalid query result.")
        if result[0].get("success") is not True:
            raise D1Error("Cloudflare D1 query failed.")
        return result[0]

    async def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        result = self._query(sql, params)
        rows = result.get("results")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise D1Error("Cloudflare D1 API returned invalid rows.")
        return rows

    async def run(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        result = self._query(sql, params)
        meta = result.get("meta")
        if not isinstance(meta, dict) or not isinstance(meta.get("last_row_id"), int):
            raise D1Error("Cloudflare D1 API did not return a last row ID.")
        return meta["last_row_id"]
