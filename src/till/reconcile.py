"""Reconcile the Firefly migration with bank and meal-voucher statements."""

import csv
import hashlib
import io
import json
import re
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from xml.etree import ElementTree

from .firefly import prepare_export
from .timeutil import from_db, get_zone, to_db

_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_ROME = get_zone("Europe/Rome")


def _cents(value):
    amount = Decimal(value)
    if not amount.is_finite() or amount * 100 != (amount * 100).to_integral_value():
        raise ValueError("Amount is not an exact number of cents")
    return int(amount * 100)


def _timestamp(value, fmt):
    return to_db(datetime.strptime(value, fmt).replace(tzinfo=_ROME))


def _sheet(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        sheets = [n for n in names if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", n)]
        if sheets != ["xl/worksheets/sheet1.xml"]:
            raise ValueError("Expected one spreadsheet worksheet")
        strings = []
        if "xl/sharedStrings.xml" in names:
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            strings = ["".join(item.itertext()) for item in root.findall("s:si", _NS)]
        root = ElementTree.fromstring(archive.read(sheets[0]))
        result = []
        for row in root.findall("s:sheetData/s:row", _NS):
            values = {}
            for cell in row.findall("s:c", _NS):
                column = re.match(r"[A-Z]+", cell.attrib["r"]).group()
                element = cell.find("s:v", _NS)
                value = element.text if element is not None else "".join(cell.itertext())
                if cell.get("t") == "s":
                    value = strings[int(value)]
                values[column] = value or ""
            result.append(values)
        return result


def _key(origin, identity):
    return origin + ":" + hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _row(origin, identity, kind, amount, date, source=None, destination=None, description=None, original=None):
    if amount <= 0:
        raise ValueError(f"{origin}: transaction amount must be positive")
    return {
        "key": _key(origin, identity), "origin": origin, "type": kind, "amount_cents": amount,
        "currency": "EUR", "date": date, "source": source, "destination": destination,
        "description": description, "counterparty": description, "category": "uncategorized",
        "tags": [], "original": original or identity,
    }


def _csv(content, delimiter):
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True)
    rows = list(reader)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or not rows:
        raise ValueError("Invalid or empty statement")
    if any(None in row or any(v is None for v in row.values()) for row in rows):
        raise ValueError("Inconsistent statement columns")
    return rows


def _firefly_account(plan, name):
    matches = [target for source, target in plan["account_mappings"] if source.casefold() == name.casefold()]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one Firefly account named {name}")
    return matches[0]


def _match_existing_firefly(plan, account, kind, amount, date, days=0, destination=None):
    date = from_db(date, _ROME).date()
    return [
        row for row in plan["rows"]
        if row["type"] == kind and row["amount_cents"] == amount
        and (row["source"] if kind in ("Withdrawal", "Transfer") else row["destination"]) == account
        and (destination is None or row["destination"] == destination)
        and abs((from_db(row["date"], _ROME).date() - date).days) <= days
    ]


def _statement_balance_check(rows):
    completed = [r for r in rows if r["State"] == "COMPLETATO"]
    if not completed:
        raise ValueError("Revolut has no completed transactions")
    for previous, current in zip(completed, completed[1:]):
        if current["Data di completamento"] < previous["Data di completamento"]:
            raise ValueError("Revolut completed transactions are not ordered")
        expected = _cents(previous["Saldo"]) + _cents(current["Importo"]) - _cents(current["Costo"])
        if expected != _cents(current["Saldo"]):
            raise ValueError("Revolut running balance does not reconcile")
    return _cents(completed[-1]["Saldo"]) + sum(
        _cents(r["Importo"]) - _cents(r["Costo"]) for r in rows if r["State"] == "In sospeso"
    )


def _revolut(content, plan, account):
    rows = _csv(content, ",")
    required = {"Tipo", "Prodotto", "Data di inizio", "Data di completamento", "Descrizione",
                "Importo", "Costo", "Valuta", "State", "Saldo"}
    if not required <= rows[0].keys():
        raise ValueError("Unexpected Revolut columns")
    if any(r["Valuta"] != "EUR" or r["Prodotto"] != "Attuale" for r in rows):
        raise ValueError("Unsupported Revolut currency or product")
    if any(r["State"] not in ("COMPLETATO", "In sospeso", "OPERAZIONE ANNULLATA") for r in rows):
        raise ValueError("Unsupported Revolut transaction status")
    closing = _statement_balance_check(rows)
    result, topups = [], []
    seen = set()
    matched_firefly = set()
    skipped = 0
    for item in rows:
        if item["State"] == "OPERAZIONE ANNULLATA":
            continue
        typ, amount, fee = item["Tipo"], _cents(item["Importo"]), _cents(item["Costo"])
        if fee < 0:
            raise ValueError("Revolut fee must not be negative")
        identity = {key: item[key] for key in ("Tipo", "Data di inizio", "Descrizione", "Importo", "Valuta")}
        key = _key("revolut", identity)
        if key in seen:
            raise ValueError("Ambiguous duplicate Revolut transaction identity")
        seen.add(key)
        date = _timestamp(item["Data di inizio"], "%Y-%m-%d %H:%M:%S")
        if typ == "Ricarica" and amount > 0 and not fee:
            topups.append((item, date, amount))
            continue
        if typ not in ("Pagamento con carta", "Pagamento", "Prelievo"):
            raise ValueError(f"Unsupported Revolut type: {typ}")
        net = amount - fee
        if net == 0:
            raise ValueError("Revolut transaction has zero net amount")
        kind = "Withdrawal" if net < 0 else "Deposit"
        candidates = _match_existing_firefly(plan, account, kind, abs(net), date)
        if len(candidates) > 1:
            raise ValueError("Ambiguous Revolut/Firefly overlap")
        if candidates:
            if candidates[0]["key"] in matched_firefly:
                raise ValueError("Multiple Revolut transactions match one Firefly transaction")
            matched_firefly.add(candidates[0]["key"])
            skipped += 1
            continue
        result.append(_row("revolut", identity, kind, abs(net), date,
                           source=account if net < 0 else None,
                           destination=account if net > 0 else None,
                           description=item["Descrizione"],
                           original=identity | {"state": item["State"], "fee": item["Costo"]}))
    return result, topups, closing, skipped


def _bank(content, plan, account, revolut, topups):
    rows = _csv(content, ";")
    required = {"Data Op.", "Data Val.", "Causale", "Descrizione", "Importo", "Divisa"}
    if not required <= rows[0].keys() or any(r["Divisa"] != "EUR" for r in rows):
        raise ValueError("Unexpected Crédit Agricole statement")
    parsed = []
    for item in rows:
        value = _cents(item["Importo"].lstrip("'").replace(".", "").replace(",", "."))
        date = _timestamp(item["Data Op."], "%d/%m/%Y")
        text = item["Descrizione"].upper()
        destinations = [name for name in ("REVOLUT", "ING", "FINECO") if name in text]
        if len(destinations) > 1:
            raise ValueError("Ambiguous bank transfer destination")
        destination = None
        if value < 0 and item["Causale"] == "DISPOSIZIONE DI PAGAMENTO":
            if not destinations:
                raise ValueError("Unknown bank transfer destination")
            destination = revolut if destinations[0] == "REVOLUT" else _firefly_account(plan, destinations[0])
        parsed.append((item, value, date, destination))
    # Firefly records the two tax debits as one expense.
    taxes = [(i, value, date) for i, (item, value, date, _) in enumerate(parsed)
             if item["Causale"] == "IMPOSTE E TASSE" and value < 0]
    grouped = set()
    for i, value, date in taxes:
        if i in grouped:
            continue
        same_day = [(j, v) for j, v, d in taxes if d == date and j not in grouped]
        if len(same_day) > 1:
            total = -sum(v for _, v in same_day)
            matches = _match_existing_firefly(plan, account, "Withdrawal", total, date, days=1)
            matches = [r for r in matches if "tari" in (r["description"] or "").lower()]
            if len(matches) == 1:
                grouped.update(j for j, _ in same_day)
    result, matched_topups, matched_firefly = [], set(), set()
    skipped = len(grouped)
    for index, (item, value, date, destination) in enumerate(parsed):
        if index in grouped:
            continue
        if value == 0:
            raise ValueError("Bank transaction has zero amount")
        kind = "Transfer" if destination else "Withdrawal" if value < 0 else "Deposit"
        candidates = _match_existing_firefly(plan, account, kind, abs(value), date, destination=destination)
        if len(candidates) > 1:
            raise ValueError("Ambiguous Crédit Agricole/Firefly overlap")
        if candidates:
            if candidates[0]["key"] in matched_firefly:
                raise ValueError("Multiple bank transactions match one Firefly transaction")
            matched_firefly.add(candidates[0]["key"])
            skipped += 1
            continue
        if destination == revolut:
            date_day = from_db(date, _ROME).date()
            matches = [i for i, (_, td, amount) in enumerate(topups)
                       if i not in matched_topups and amount == -value
                       and abs((from_db(td, _ROME).date() - date_day).days) <= 3]
            if len(matches) != 1:
                raise ValueError("Revolut top-up does not uniquely match a bank transfer")
            matched_topups.add(matches[0])
        identity = {k: item[k] for k in ("Data Op.", "Data Val.", "Causale", "Descrizione", "Importo", "Divisa")}
        description = item["Causale"] if kind == "Transfer" else item["Descrizione"][:200]
        result.append(_row("credit-agricole", identity, kind, abs(value), date,
                           source=account if value < 0 else None,
                           destination=destination if destination else account if value > 0 else None,
                           description=description))
    if len(matched_topups) != len(topups):
        raise ValueError("Some Revolut top-ups have no matching bank transfer")
    return result, skipped


def _edenred(contents, plan, account):
    unique = {}
    overlap = 0
    for content in contents:
        rows = _sheet(content)
        for index, row in enumerate(rows):
            if row.get("B") not in ("Utilizzo", "Ricarica"):
                continue
            if index + 2 >= len(rows) or rows[index + 1].get("D") != "ID Carnet":
                raise ValueError("Unexpected Edenred voucher detail")
            detail = rows[index + 2]
            identity = {k: row.get(k, "") for k in ("A", "B", "C", "D", "E")}
            identity["voucher"] = {k: detail.get(k, "") for k in ("B", "C", "D", "E", "F")}
            key = _key("edenred", identity)
            if key in unique:
                overlap += 1
            else:
                unique[key] = (row, identity)
    if not unique:
        raise ValueError("No Edenred voucher transactions found")
    groups = defaultdict(list)
    for row, identity in unique.values():
        match = re.fullmatch(r"(\d+)\s+da\s+[^\d]*(\d+),(\d{2})", row["D"])
        if not match:
            raise ValueError("Invalid Edenred voucher value")
        cents = int(match[1]) * (int(match[2]) * 100 + int(match[3]))
        date = _timestamp(row["A"], "%d/%m/%Y %H:%M:%S")
        groups[(date, row["B"], row["E"])].append((cents, identity))
    result, skipped, matched_firefly = [], 0, set()
    for (date, typ, description), values in sorted(groups.items()):
        amount = sum(v[0] for v in values)
        kind = "Withdrawal" if typ == "Utilizzo" else "Deposit"
        candidates = _match_existing_firefly(plan, account, kind, amount, date, days=0 if kind == "Withdrawal" else 4)
        if len(candidates) > 1:
            raise ValueError("Ambiguous Edenred/Firefly overlap")
        if candidates:
            if candidates[0]["key"] in matched_firefly:
                raise ValueError("Multiple Edenred transactions match one Firefly transaction")
            matched_firefly.add(candidates[0]["key"])
            skipped += len(values)
            continue
        identities = [v[1] for v in values]
        result.append(_row("edenred", identities, kind, amount, date,
                           source=account if kind == "Withdrawal" else None,
                           destination=account if kind == "Deposit" else None,
                           description=description[:200], original={"vouchers": identities}))
    return result, skipped, overlap


def _bbva(content, plan, account, scalable):
    rows = [r for r in _sheet(content) if r.get("F") and r.get("C") != "Data"]
    if not rows:
        raise ValueError("Empty BBVA statement")
    for previous, current in zip(rows, rows[1:]):
        if _cents(previous["H"]) - _cents(current["H"]) != _cents(previous["F"]):
            raise ValueError("BBVA running balance does not reconcile")
    closing = _cents(rows[0]["H"])
    parsed = [(item, _cents(item["F"]), _timestamp(item["C"], "%d/%m/%Y")) for item in rows]
    cash = [(i, item, amount, date) for i, (item, amount, date) in enumerate(parsed)
            if amount < 0 and item.get("D", "").startswith("Rit. contanti")]
    grouped = set()
    for i, item, amount, date in cash:
        if i in grouped:
            continue
        group = [(j, amount2) for j, _, amount2, date2 in cash
                 if j not in grouped and abs((from_db(date2, _ROME).date() - from_db(date, _ROME).date()).days) <= 1]
        matches = _match_existing_firefly(plan, account, "Withdrawal", -sum(v for _, v in group), date, days=1)
        matches = [r for r in matches if "cash exchange" in (r["description"] or "").lower()]
        if len(matches) == 1:
            grouped.update(j for j, _ in group)
    result, skipped, matched_firefly = [], len(grouped), set()
    for index, (item, value, date) in enumerate(parsed):
        if index in grouped:
            continue
        if not value or item.get("G") != "EUR":
            raise ValueError("Unsupported BBVA amount or currency")
        destination = scalable if value < 0 and "scalable" in item.get("E", "").lower() else None
        kind = "Transfer" if destination else "Withdrawal" if value < 0 else "Deposit"
        candidates = _match_existing_firefly(plan, account, kind, abs(value), date, destination=destination)
        if len(candidates) > 1:
            raise ValueError("Ambiguous BBVA/Firefly overlap")
        if candidates:
            if candidates[0]["key"] in matched_firefly:
                raise ValueError("Multiple BBVA transactions match one Firefly transaction")
            matched_firefly.add(candidates[0]["key"])
            skipped += 1
            continue
        if value < 0 and item.get("D") == "Bonifico eseguito" and not destination:
            raise ValueError("Unknown BBVA transfer destination")
        identity = {k: item.get(k, "") for k in ("B", "C", "D", "E", "F", "G", "H")}
        result.append(_row("bbva", identity, kind, abs(value), date,
                           source=account if value < 0 else None,
                           destination=destination if destination else account if value > 0 else None,
                           description=(item.get("D") or item.get("E") or "")[:200]))
    return result, closing, skipped


def prepare_combined(firefly, revolut, bank, edenred, bbva, existing_accounts=None, account_mappings=None):
    plan = prepare_export(firefly, existing_accounts, account_mappings)
    rev = _firefly_account(plan, "Revolut")
    ca = _firefly_account(plan, "Credit Agricole")
    eden = _firefly_account(plan, "Edenred")
    bbva_name = _firefly_account(plan, "BBVA")
    existing = {n.lower(): n for n in existing_accounts or []}
    scalable = existing.get("scalable", "Scalable")
    revolut_rows, topups, rev_closing, rev_overlap = _revolut(revolut, plan, rev)
    bank_rows, bank_overlap = _bank(bank, plan, ca, rev, topups)
    eden_rows, eden_overlap, eden_duplicates = _edenred(edenred, plan, eden)
    bbva_rows, bbva_closing, bbva_overlap = _bbva(bbva, plan, bbva_name, scalable)
    plan["rows"].extend(revolut_rows + bank_rows + eden_rows + bbva_rows)
    keys = [r["key"] for r in plan["rows"]]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate source transaction identity")
    plan["accounts"] = sorted({n for row in plan["rows"] for n in (row["source"], row["destination"]) if n})
    plan["counts"] = dict(Counter(r["type"] for r in plan["rows"]))
    plan["last_date"] = max(r["date"] for r in plan["rows"])
    plan["digest"] = hashlib.sha256(b"".join(hashlib.sha256(c).digest() for c in
        [firefly, revolut, bank, *edenred, bbva])).hexdigest()
    plan["reconciliation"] = {
        "revolut_statement_balance_cents": rev_closing,
        "bbva_statement_balance_cents": bbva_closing,
        "overlap": {"revolut": rev_overlap, "credit-agricole": bank_overlap,
                    "edenred": eden_overlap, "edenred_between_files": eden_duplicates, "bbva": bbva_overlap},
        "scalable": scalable,
    }
    return plan
