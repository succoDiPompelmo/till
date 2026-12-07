"""Prepare and import a Firefly III transaction export."""

import csv
import copy
import hashlib
import io
import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from .repository import account_candidate, normalize_tags
from .timeutil import to_db

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_REQUIRED = {
    "user_id", "journal_id", "group_id", "type", "amount", "currency_code", "date",
    "description", "source_name", "source_type", "destination_name", "destination_type",
    "category", "tags", "foreign_currency_code", "foreign_amount",
}
_KINDS = {
    "Withdrawal": ("Asset account", "Cash account"),
    "Deposit": ("Cash account", "Asset account"),
    "Transfer": ("Asset account", "Asset account"),
    "Opening balance": ("Initial balance account", "Asset account"),
}
_SNAPSHOT_COLUMNS = {
    "accounts": ("id", "name"),
    "expenses": ("id", "amount_cents", "currency", "description", "merchant", "tags",
                 "category", "account", "card", "source", "spent_at", "created_at", "firefly_key"),
    "account_funds": ("id", "account", "amount_cents", "currency", "kind", "description",
                      "created_at", "firefly_key"),
    "transfers": ("id", "from_account", "to_account", "amount_cents", "currency", "description",
                  "transferred_at", "firefly_key"),
}


def snapshot_sql() -> str:
    parts = []
    for table, columns in _SNAPSHOT_COLUMNS.items():
        fields = ", ".join(columns)
        parts.append(
            f"'{table}', json((SELECT json_group_array(json_array({fields}))"
            f" FROM (SELECT {fields} FROM {table} ORDER BY id)))"
        )
    return "SELECT json_object(" + ", ".join(parts) + ") AS snapshot"


def prepare_export(
    content: bytes, existing_accounts: list[str] | None = None, account_mappings: dict[str, str] | None = None
) -> dict[str, Any]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Export must be UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("Export must have a header without duplicate columns")
    missing = _REQUIRED - set(reader.fieldnames)
    if missing:
        raise ValueError("Missing columns: " + ", ".join(sorted(missing)))
    accounts = {name.translate(_ASCII_LOWER): name for name in (existing_accounts or [])}
    source_accounts: dict[str, str] = {}
    mappings = account_mappings if account_mappings is not None else {}
    if not isinstance(mappings, dict) or any(
        not isinstance(source, str) or not isinstance(target, str) or not source.strip() or not target.strip()
        or source != source.strip() or target != target.strip()
        for source, target in mappings.items()
    ):
        raise ValueError("Account mapping must contain non-empty, trimmed source and target names")
    used_mappings: set[str] = set()
    rows = []
    keys, groups = set(), set()
    openings: dict[tuple[str, str], str] = {}
    first_activity: dict[tuple[str, str], str] = {}

    def account(name: str) -> str:
        name = name.strip()
        if not name or len(name) > 40:
            raise ValueError("Asset account name must contain 1 to 40 characters")
        if name in mappings:
            used_mappings.add(name)
        candidate = account_candidate(mappings.get(name, name))
        if len(candidate) > 40:
            raise ValueError("Mapped account name must contain at most 40 characters")
        folded = candidate.translate(_ASCII_LOWER)
        if folded in source_accounts and source_accounts[folded] != name:
            raise ValueError("Two Firefly account names resolve to the same Till account")
        source_accounts[folded] = name
        return accounts.setdefault(folded, candidate)

    try:
        for line, row in enumerate(reader, 2):
            try:
                if None in row or any(value is None for name, value in row.items() if name != "recurrence_date"):
                    raise ValueError("Column count does not match the header")
                kind = row["type"].strip()
                if kind not in _KINDS or (row["source_type"], row["destination_type"]) != _KINDS[kind]:
                    raise ValueError("Unsupported transaction type or account types")
                if row["foreign_currency_code"].strip() or row["foreign_amount"].strip():
                    raise ValueError("Foreign-currency transactions are not supported")
                user, journal, group = (row[field].strip() for field in ("user_id", "journal_id", "group_id"))
                if not all(re.fullmatch(r"[0-9]+", value) for value in (user, journal, group)):
                    raise ValueError("User, journal and group IDs must be numeric")
                key = f"{user}:{journal}"
                group_key = f"{user}:{group}"
                if key in keys or group_key in groups:
                    raise ValueError("Duplicate journal or split transaction group")
                keys.add(key)
                groups.add(group_key)
                currency = row["currency_code"].strip().upper()
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise ValueError("Invalid currency")
                if not re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,2})?", row["amount"].strip()):
                    raise ValueError("Invalid amount")
                try:
                    amount = Decimal(row["amount"].strip()) * 100
                    if not amount.is_finite() or amount != amount.to_integral_value():
                        raise ValueError("Amount must be an exact number of cents")
                    cents = int(amount)
                except InvalidOperation as exc:
                    raise ValueError("Invalid amount") from exc
                if abs(cents) > 999_999_999_999:
                    raise ValueError("Amount is too large")
                if (kind == "Withdrawal" and cents >= 0) or (kind != "Withdrawal" and cents <= 0):
                    raise ValueError("Unexpected amount sign")
                date = datetime.fromisoformat(row["date"].strip().replace("Z", "+00:00"))
                if date.tzinfo is None or date.utcoffset() is None:
                    raise ValueError("Transaction date must include a timezone offset")
                timestamp = to_db(date)
                description = row["description"].strip()
                category = row["category"].strip().lower() or "uncategorized"
                if len(description) > 200 or len(category) > 32:
                    raise ValueError("Description or category is too long")
                tags = normalize_tags(row["tags"].split(",") if row["tags"].strip() else [])
                source = account(row["source_name"]) if row["source_type"] == "Asset account" else None
                destination = account(row["destination_name"]) if row["destination_type"] == "Asset account" else None
                if kind == "Transfer" and source.translate(_ASCII_LOWER) == destination.translate(_ASCII_LOWER):
                    raise ValueError("Transfer accounts must be different")
                for name in (source, destination):
                    if name:
                        pair = (name, currency)
                        first_activity[pair] = min(first_activity.get(pair, timestamp), timestamp)
                if kind == "Opening balance":
                    pair = (destination, currency)
                    if pair in openings:
                        raise ValueError("Multiple opening balances for an account and currency")
                    openings[pair] = timestamp
                # Notes and bill links are deliberately excluded.
                original = {k: v for k, v in row.items() if k not in ("notes", "bill") and v is not None}
                rows.append({
                    "key": key, "type": kind, "amount_cents": -cents if kind == "Withdrawal" else cents,
                    "currency": currency, "date": timestamp, "description": description or None,
                    "category": category, "tags": tags, "source": source, "destination": destination,
                    "counterparty": row["destination_name"].strip() if kind == "Withdrawal" else row["source_name"].strip(),
                    "original": original,
                })
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"CSV row {line}: {exc}") from exc
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc
    if not rows:
        raise ValueError("Export has no transactions")
    if set(mappings) - used_mappings:
        raise ValueError("Account mapping contains names not present as Firefly asset accounts")
    for pair, timestamp in openings.items():
        if first_activity[pair] < timestamp:
            raise ValueError("An account has transactions before its opening balance")
    zero_openings = [
        {"account": name, "currency": currency, "date": date}
        for (name, currency), date in sorted(first_activity.items())
        if (name, currency) not in openings
    ]
    return {
        "digest": hashlib.sha256(content).hexdigest(),
        "rows": rows,
        "accounts": sorted({name for row in rows for name in (row["source"], row["destination"]) if name}),
        "account_mappings": sorted((original, accounts[folded]) for folded, original in source_accounts.items()),
        "zero_openings": zero_openings,
        "opening_pairs": list(first_activity),
        "counts": dict(Counter(row["type"] for row in rows)),
        "last_date": max(row["date"] for row in rows),
    }


def migration_statement(plan: dict[str, Any], snapshot: str) -> tuple[str, tuple[Any, ...]]:
    data = json.loads(snapshot)
    rows = copy.deepcopy(plan["rows"])
    matched = set()
    for existing in data["expenses"]:
        candidates = []
        if "reconciliation" in plan and existing[7] and existing[5] is not None:
            existing_time = datetime.strptime(existing[10], "%Y-%m-%d %H:%M:%S")
            merchant = (existing[4] or existing[3] or "").strip().casefold()
            for row in rows:
                label = (row["description"] or "").strip().casefold()
                if (
                    row.get("origin") == "revolut" and row["type"] == "Withdrawal"
                    and row["source"].casefold() == existing[7].casefold()
                    and row["currency"] == existing[2] and row["amount_cents"] == existing[1]
                    and abs((datetime.strptime(row["date"], "%Y-%m-%d %H:%M:%S") - existing_time).total_seconds()) <= 120
                    and merchant and label and (merchant in label or label in merchant)
                ):
                    candidates.append(row)
        if not candidates and existing[10] > plan["last_date"]:
            continue
        if len(candidates) != 1 or candidates[0]["key"] in matched:
            raise ValueError("Existing Till expenses overlap the import period without a unique match; review them")
        candidates[0]["existing_id"] = existing[0]
        matched.add(candidates[0]["key"])
    opening_pairs = {(account.translate(_ASCII_LOWER), currency) for account, currency in plan["opening_pairs"]}
    if any(row[7] and (row[7].translate(_ASCII_LOWER), row[2]) not in opening_pairs for row in data["expenses"]):
        raise ValueError("A retained expense has no Firefly account/currency opening; review the account before importing")
    payload = json.dumps(
        {"rows": rows, "zero_openings": plan["zero_openings"], "accounts": plan["accounts"]}, ensure_ascii=False
    )
    if any(len(value.encode("utf-8")) > 1_900_000 for value in (payload, snapshot)):
        raise ValueError("Import or database snapshot exceeds the safe D1 parameter size")
    snapshot_expr = snapshot_sql().removeprefix("SELECT ").removesuffix(" AS snapshot")
    return (
        "INSERT INTO firefly_import_run (id, source_digest, snapshot_matches, payload)"
        f" VALUES (1, ?, CASE WHEN ({snapshot_expr}) = ? THEN 1 ELSE 0 END, ?)",
        (plan["digest"], snapshot, payload),
    )
