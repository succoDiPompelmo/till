"""Local admin operations, independent of the database transport."""

import json
import re
from datetime import UTC, datetime

from .app import HttpResult
from .config import Config
from .money import AmountError, parse_amount
from .repository import Expense, Repository, account_candidate, normalize_tags
from .timeutil import from_db, get_zone, parse_iso, period_bounds, to_db

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class AdminApp:
    def __init__(self, repo: Repository, config: Config, now: datetime | None = None):
        self.repo = repo
        self.config = config
        self.zone = get_zone(config.timezone)
        self._now = now

    def expense_data(self, expense: Expense) -> dict:
        data = expense.to_dict()
        data["date"] = from_db(expense.spent_at, self.zone).isoformat()
        return data

    def validate(self, row, accounts):
        if not isinstance(row, dict):
            raise ValueError("Expected an expense object")
        allowed = {"amount", "currency", "date", "category", "account", "description", "merchant", "card", "tags"}
        if set(row) - allowed:
            raise ValueError("Unknown expense field")
        for key, value in row.items():
            if key == "tags":
                continue
            if not isinstance(value, str):
                raise ValueError(f"{key} must be text")
            if len(value) > (32 if key == "category" else 40 if key == "account" else 200):
                raise ValueError(f"{key} is too long")
        amount = row.get("amount", "").strip()
        number = (r"(?:\d+(?:[.,]\d{1,2})?|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?"
                  r"|\d{1,3}(?:\.\d{3})+,\d{1,2}|\d{1,3}(?:[' \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?)")
        if not re.fullmatch(rf"[+-]?\s*(?:[A-Za-z]{{3}}|[€$£¥₣₹₺₽])?\s*{number}\s*(?:[A-Za-z]{{3}}|[€$£¥₣₹₺₽])?", amount):
            raise ValueError("Invalid amount")
        if not re.fullmatch(rf"[+-]?\s*(?:EUR|€)?\s*{number}\s*(?:EUR|€)?", amount, re.IGNORECASE):
            raise ValueError("Only EUR amounts are supported in the admin panel")
        try:
            cents, currency = parse_amount(amount, "EUR")
        except (AmountError, ArithmeticError, ValueError) as exc:
            raise ValueError("Invalid amount") from exc
        if abs(cents) > 999_999_999_999:
            raise ValueError("Amount is too large")
        if code := row.get("currency", "").strip():
            if not re.fullmatch(r"[A-Za-z]{3}", code):
                raise ValueError("Currency must be a three-letter code")
            if code.upper() != "EUR":
                raise ValueError("Only EUR amounts are supported in the admin panel")
        date = parse_iso(row.get("date", ""))
        if date is None:
            raise ValueError("Date must be ISO 8601 (YYYY-MM-DD or YYYY-MM-DDTHH:MM)")
        try:
            if date.tzinfo is None:
                local = date.replace(tzinfo=self.zone)
                if local.astimezone(UTC).astimezone(self.zone).replace(tzinfo=None) != date:
                    raise ValueError("Date does not exist in the configured timezone")
                date = local
            spent_at = to_db(date)
        except OverflowError as exc:
            raise ValueError("Date is out of range") from exc
        account = row.get("account", "").strip()
        if account:
            resolved = accounts.get(account_candidate(account).translate(_ASCII_LOWER))
            if resolved is None:
                raise ValueError(f"Unknown account: {account}")
            account = resolved
        return {
            "amount_cents": cents, "currency": currency, "spent_at": spent_at,
            "tags": normalize_tags(row.get("tags", [])),
            "category": row.get("category", "").strip().lower() or "uncategorized",
            "account": account or None,
            "description": row.get("description", "").strip() or None,
            "merchant": row.get("merchant", "").strip() or None,
            "card": row.get("card", "").strip() or None,
        }

    async def handle(self, method, path, query, body):
        non_eur_excluded = None
        if method == "GET" and path in ("/api/admin/accounts", "/api/admin/balances",
                                         "/api/admin/balance-history", "/api/admin/analysis", "/api/admin/expenses"):
            non_eur_excluded = await self.repo.has_non_eur()
        if path == "/api/admin/accounts" and method == "GET":
            return HttpResult(200, {"accounts": await self.repo.accounts(), "timezone": self.config.timezone,
                                    "currency": "EUR", "non_eur_excluded": non_eur_excluded})
        if path == "/api/admin/balances" and method == "GET":
            balances = [row for row in await self.repo.balances("EUR") if row["currency"] == "EUR"]
            totals = {}
            for row in balances:
                currency = row["currency"]
                totals[currency] = totals.get(currency, 0) + row["balance_cents"]
            return HttpResult(200, {"balances": balances, "totals": totals,
                                    "missing_openings": [row for row in await self.repo.missing_openings("EUR") if row["currency"] == "EUR"],
                                    "non_eur_excluded": non_eur_excluded})
        if path == "/api/admin/balance-history" and method == "GET":
            year = query.get("year", "")
            if not re.fullmatch(r"\d{4}", year):
                return HttpResult(400, {"error": "Choose a four-digit year"})
            try:
                now = self._now or datetime.now(UTC)
                start = to_db(period_bounds(f"{year}-01", now, self.zone)[0])
                ends = [to_db(period_bounds(f"{year}-{month:02d}", now, self.zone)[1])
                        for month in range(1, 13)]
            except (ValueError, OverflowError) as exc:
                return HttpResult(400, {"error": str(exc)})
            openings, changes = await self.repo.balance_events(start, ends[-1])
            series = {}
            for opening in openings:
                key = (opening["account"].translate(_ASCII_LOWER), opening["currency"])
                series[key] = {"account": opening["account"], "currency": opening["currency"],
                               "opened_on": from_db(opening["opened_at"], self.zone).date().isoformat(),
                               "start_cents": opening["start_cents"], "changes": {}}
            for change in changes:
                key = (change["account"].translate(_ASCII_LOWER), change["currency"])
                day = from_db(change["happened_at"], self.zone).date().isoformat()
                daily = series[key]["changes"]
                daily[day] = daily.get(day, 0) + change["change_cents"]
            return HttpResult(200, {
                "balances": [row for row in await self.repo.balances("EUR") if row["currency"] == "EUR"],
                "missing_openings": [row for row in await self.repo.missing_openings("EUR") if row["currency"] == "EUR"],
                "history": await self.repo.monthly_balances(ends),
                "series": list(series.values()),
                "non_eur_excluded": non_eur_excluded,
            })
        if path == "/api/admin/analysis" and method == "GET":
            period = query.get("period", "")
            if not re.fullmatch(r"\d{4}-\d{2}", period):
                return HttpResult(400, {"error": "Choose a month (YYYY-MM)"})
            try:
                now = self._now or datetime.now(UTC)
                start, end, _ = period_bounds(period, now, self.zone)
                year = int(period[:4])
                bounds = [period_bounds(f"{year:04d}-{month:02d}", now, self.zone) for month in range(1, 13)]
                month_bounds = [(to_db(first), to_db(last)) for first, last, _ in bounds]
                result = await self.repo.admin_analysis(to_db(start), to_db(end), month_bounds)
            except (ValueError, OverflowError) as exc:
                return HttpResult(400, {"error": str(exc)})
            result["non_eur_excluded"] = non_eur_excluded
            return HttpResult(200, result)
        if path == "/api/admin/expenses" and method == "GET":
            try:
                start, end, _ = period_bounds(query.get("period", "month"), self._now or datetime.now(UTC), self.zone)
                offset = int(query.get("offset", "0"))
                if offset < 0 or offset > 1000000:
                    raise ValueError("Invalid offset")
            except ValueError as exc:
                return HttpResult(400, {"error": str(exc)})
            expenses = await self.repo.admin_list(to_db(start), to_db(end), offset)
            return HttpResult(200, {"expenses": [self.expense_data(e) for e in expenses[:100]],
                                    "has_more": len(expenses) > 100, "non_eur_excluded": non_eur_excluded})
        match = re.fullmatch(r"/api/admin/expenses/([1-9][0-9]{0,17})", path)
        if (path == "/api/admin/expenses" and method == "POST") or (match and method == "PUT"):
            try:
                payload = json.loads(body)
            except (json.JSONDecodeError, TypeError):
                return HttpResult(400, {"error": "Body must be JSON"})
            if match:
                rows, preview = [payload], False
            elif isinstance(payload, dict) and isinstance(payload.get("expenses"), list) and isinstance(payload.get("preview", False), bool):
                rows, preview = payload["expenses"], payload.get("preview", False)
            else:
                return HttpResult(400, {"error": "Expected expenses array"})
            if not 1 <= len(rows) <= 500:
                return HttpResult(400, {"error": "Provide between 1 and 500 expenses"})
            accounts = {name.translate(_ASCII_LOWER): name for name in await self.repo.accounts()}
            normalized, errors = [], []
            for index, row in enumerate(rows):
                try:
                    normalized.append(self.validate(row, accounts))
                except ValueError as exc:
                    errors.append({"row": index + 1, "error": str(exc)})
            if errors:
                return HttpResult(400, {"error": "Validation failed; nothing was saved", "rows": errors})
            if preview:
                return HttpResult(200, {"expenses": normalized})
            if match:
                existing = await self.repo.get(int(match.group(1)))
                if existing and existing.currency != "EUR":
                    return HttpResult(400, {"error": "Only EUR expenses can be edited in the admin panel"})
                expense = await self.repo.admin_update(int(match.group(1)), normalized[0])
                if expense is None:
                    return HttpResult(404, {"error": "Expense not found"})
                return HttpResult(200, {"expense": self.expense_data(expense)})
            expenses = await self.repo.admin_import(normalized)
            return HttpResult(201, {"expenses": [self.expense_data(e) for e in expenses]})
        return HttpResult(404, {"error": "not found"})
