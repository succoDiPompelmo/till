import csv
import io
import json
import sqlite3
import zipfile
from xml.etree import ElementTree

import pytest

from scripts.import_firefly import verify_import
from till.d1_api import D1Error
from till.firefly import migration_statement, prepare_export, snapshot_sql
from till.reconcile import _bank, _bbva, _edenred, _revolut


FIELDS = [
    "user_id", "journal_id", "group_id", "type", "amount", "currency_code", "date",
    "description", "source_name", "source_type", "destination_name", "destination_type",
    "category", "tags", "foreign_currency_code", "foreign_amount", "notes", "bill",
]


def export(*changes):
    base = {
        "user_id": "1", "currency_code": "EUR", "date": "2024-01-01T10:00:00+01:00",
        "description": "Example", "category": "Food", "tags": "one, two",
        "notes": "discard me", "bill": "discard me too",
    }
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS)
    writer.writeheader()
    for index, row in enumerate(changes, 1):
        writer.writerow(base | {"journal_id": str(index), "group_id": str(index)} | row)
    return output.getvalue().encode()


OPENING = {"type": "Opening balance", "amount": "100.00", "source_name": "Initial",
           "source_type": "Initial balance account", "destination_name": "BBVA", "destination_type": "Asset account"}
EXPENSE = {"type": "Withdrawal", "amount": "-12.00", "source_name": "BBVA",
           "source_type": "Asset account", "destination_name": "Shop", "destination_type": "Cash account"}
INCOME = {"type": "Deposit", "amount": "20.00", "source_name": "Employer",
          "source_type": "Cash account", "destination_name": "BBVA", "destination_type": "Asset account"}
TRANSFER = {"type": "Transfer", "amount": "5.00", "source_name": "BBVA",
            "source_type": "Asset account", "destination_name": "Cash", "destination_type": "Asset account"}


def snapshot(repo):
    return repo.db.conn.execute(snapshot_sql()).fetchone()[0]


def test_import_rebuilds_ledger_keeps_later_expenses_and_preserves_metadata(repo, run):
    conn = repo.db.conn
    run(repo.set_opening_balance("BBVA", 700, "EUR", "2024-01-01 00:00:00"))
    run(repo.add_transfer("BBVA", "Revolut", 100, "EUR", "2024-01-01 00:00:00"))
    run(repo.add_expense(amount_cents=300, currency="EUR", spent_at="2025-01-01 00:00:00",
                         source="test", account="BBVA"))
    plan = prepare_export(export(OPENING, EXPENSE, INCOME, TRANSFER), run(repo.accounts()))
    assert len(plan["zero_openings"]) == 1
    statement = migration_statement(plan, snapshot(repo))
    conn.execute(*statement)
    assert {row["account"]: row["balance_cents"] for row in run(repo.balances("EUR"))} == {
        "BBVA": 10000, "Cash": 500,
    }
    assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 2
    expense = conn.execute("SELECT amount_cents, category, tags FROM expenses WHERE source = 'firefly'").fetchone()
    assert (expense[0], expense[1], json.loads(expense[2])) == (1200, "food", ["one", "two"])
    source = json.loads(conn.execute("SELECT data FROM firefly_imports WHERE transaction_type = 'Deposit'").fetchone()[0])
    assert source["category"] == "Food" and source["tags"] == "one, two"
    assert "notes" not in source and "bill" not in source
    assert conn.execute("SELECT payload FROM firefly_import_run").fetchone()[0] == "{}"
    verify_import(repo.db, plan)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(*statement)
    assert conn.execute("SELECT COUNT(*) FROM account_funds WHERE kind = 'income'").fetchone()[0] == 1
    conn.execute("DELETE FROM transfers")
    with pytest.raises(D1Error, match="verification failed"):
        verify_import(repo.db, plan)


def test_trigger_failure_rolls_back_ledger_reset(repo, run):
    conn = repo.db.conn
    run(repo.set_opening_balance("BBVA", 700, "EUR", "2024-01-01 00:00:00"))
    plan = prepare_export(export(OPENING, EXPENSE), run(repo.accounts()))
    plan["rows"][1]["key"] = plan["rows"][0]["key"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(*migration_statement(plan, snapshot(repo)))
    assert conn.execute("SELECT amount_cents FROM account_funds").fetchone()[0] == 700
    assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM firefly_import_run").fetchone()[0] == 0


def test_snapshot_guard_and_overlapping_expenses(repo, run):
    conn = repo.db.conn
    plan = prepare_export(export(OPENING, EXPENSE), run(repo.accounts()))
    sql, params = migration_statement(plan, snapshot(repo))
    run(repo.set_opening_balance("BBVA", 700, "EUR", "2024-01-01 00:00:00"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, params)
    assert conn.execute("SELECT amount_cents FROM account_funds").fetchone()[0] == 700
    run(repo.add_expense(amount_cents=100, currency="EUR", spent_at="2023-12-01 00:00:00", source="test"))
    with pytest.raises(ValueError, match="overlap"):
        migration_statement(plan, snapshot(repo))


def test_retained_expense_without_source_opening_is_rejected(repo, run):
    run(repo.add_expense(amount_cents=100, currency="EUR", spent_at="2025-01-01 00:00:00",
                         source="test", account="Revolut"))
    plan = prepare_export(export(OPENING, EXPENSE), run(repo.accounts()))
    with pytest.raises(ValueError, match="no Firefly account"):
        migration_statement(plan, snapshot(repo))


@pytest.mark.parametrize("change", [
    {"amount": "12.00"},
    {"foreign_currency_code": "USD"},
    {"date": "2024-01-01T10:00:00"},
])
def test_invalid_or_unsupported_transaction_is_rejected(change):
    with pytest.raises(ValueError, match="CSV row 2"):
        prepare_export(export(EXPENSE | change))


def test_split_groups_are_rejected():
    with pytest.raises(ValueError, match="split transaction"):
        prepare_export(export(EXPENSE, EXPENSE | {"group_id": "1"}))


def test_account_mapping_uses_existing_canonical_name_and_rejects_merges():
    plan = prepare_export(export(EXPENSE), ["My Bank"], {"BBVA": "my bank"})
    assert plan["account_mappings"] == [("BBVA", "My Bank")]
    assert plan["rows"][0]["source"] == "My Bank"
    with pytest.raises(ValueError, match="same Till account"):
        prepare_export(export(TRANSFER), ["My Bank"], {"BBVA": "My Bank", "Cash": "My Bank"})
    with pytest.raises(ValueError, match="not present"):
        prepare_export(export(EXPENSE), [], {"Unknown": "My Bank"})


def test_existing_revolut_expense_is_linked_and_category_preserved(repo, run):
    run(repo.add_expense(amount_cents=1200, currency="EUR", spent_at="2024-01-01 09:00:02",
                         source="shortcut", account="Revolut", description="The Shop", category="food"))
    plan = prepare_export(export(EXPENSE | {"source_name": "Revolut", "description": "Shop"}), run(repo.accounts()))
    plan["reconciliation"] = {}
    plan["rows"][0]["origin"] = "revolut"
    conn = repo.db.conn
    conn.execute(*migration_statement(plan, snapshot(repo)))
    row = conn.execute("SELECT id, category, firefly_key FROM expenses").fetchone()
    assert tuple(row) == (1, "food", "1:1")
    assert conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 1


def test_ambiguous_existing_expense_is_not_linked(repo, run):
    run(repo.add_expense(amount_cents=1200, currency="EUR", spent_at="2024-01-01 09:00:00",
                         source="shortcut", account="Revolut", description="Shop"))
    plan = prepare_export(export(EXPENSE | {"source_name": "Revolut", "description": "Shop"}), run(repo.accounts()))
    plan["reconciliation"] = {}
    plan["rows"][0]["origin"] = "revolut"
    plan["rows"].append(plan["rows"][0] | {"key": "other"})
    with pytest.raises(ValueError, match="unique match"):
        migration_statement(plan, snapshot(repo))


def test_revolut_pending_fees_and_running_balance():
    fields = ["Tipo", "Prodotto", "Data di inizio", "Data di completamento", "Descrizione",
              "Importo", "Costo", "Valuta", "State", "Saldo"]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    base = {"Tipo": "Pagamento con carta", "Prodotto": "Attuale", "Valuta": "EUR"}
    writer.writerow(base | {"Data di inizio": "2024-01-02 10:00:00", "Data di completamento": "2024-01-03 10:00:00",
                            "Descrizione": "One", "Importo": "-5.00", "Costo": "0.50",
                            "State": "COMPLETATO", "Saldo": "94.50"})
    writer.writerow(base | {"Data di inizio": "2024-01-03 10:00:00", "Data di completamento": "2024-01-04 10:00:00",
                            "Descrizione": "Two", "Importo": "-10.00", "Costo": "0.00",
                            "State": "COMPLETATO", "Saldo": "84.50"})
    writer.writerow(base | {"Data di inizio": "2024-01-04 10:00:00", "Descrizione": "Three",
                            "Importo": "-4.00", "Costo": "0.00", "State": "In sospeso"})
    writer.writerow(base | {"Data di inizio": "2024-01-04 11:00:00", "Descrizione": "Cancelled",
                            "Importo": "-7.00", "Costo": "0.00", "State": "OPERAZIONE ANNULLATA"})
    data = output.getvalue().encode()
    plan = prepare_export(export(OPENING))
    rows, topups, closing, overlap = _revolut(data, plan, "Revolut")
    assert (len(rows), topups, closing, overlap) == (3, [], 8050, 0)
    assert rows[0]["amount_cents"] == 550
    with pytest.raises(ValueError, match="running balance"):
        _revolut(data.replace(b"84.50", b"84.51"), plan, "Revolut")


def spreadsheet(rows):
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = ElementTree.Element(f"{{{ns}}}worksheet")
    data = ElementTree.SubElement(sheet, f"{{{ns}}}sheetData")
    for index, values in enumerate(rows, 1):
        row = ElementTree.SubElement(data, f"{{{ns}}}row", r=str(index))
        for column, value in values.items():
            cell = ElementTree.SubElement(row, f"{{{ns}}}c", r=f"{column}{index}", t="inlineStr")
            text = ElementTree.SubElement(ElementTree.SubElement(cell, f"{{{ns}}}is"), f"{{{ns}}}t")
            text.text = value
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", ElementTree.tostring(sheet, encoding="utf-8"))
    return result.getvalue()


def test_edenred_deduplicates_vouchers_but_groups_distinct_vouchers():
    def voucher(number):
        return [
            {"A": "02/01/2024 10:00:00", "B": "Utilizzo", "C": "Card", "D": "1 da  €8,00", "E": "Store"},
            {"D": "ID Carnet"}, {"D": "Carnet", "E": number, "F": "1"},
        ]
    first = spreadsheet(voucher("1") + voucher("2"))
    second = spreadsheet(voucher("2") + voucher("3"))
    plan = prepare_export(export(OPENING))
    rows, matched, overlap = _edenred([first, second], plan, "Edenred")
    assert (len(rows), matched, overlap) == (1, 0, 1)
    assert rows[0]["amount_cents"] == 2400


def test_bbva_combines_atm_rows_matching_firefly_expense():
    opening = OPENING | {"amount": "90.00"}
    expense = EXPENSE | {"amount": "-60.00", "description": "Cash Exchange", "date": "2024-01-03T10:00:00+01:00"}
    plan = prepare_export(export(opening, expense))
    data = spreadsheet([
        {"C": "03/01/2024", "D": "Rit. contanti", "E": "ATM", "F": "-25", "G": "EUR", "H": "30"},
        {"C": "02/01/2024", "D": "Rit. contanti", "E": "ATM", "F": "-35", "G": "EUR", "H": "55"},
    ])
    rows, balance, overlap = _bbva(data, plan, "BBVA", "Scalable")
    assert (rows, balance, overlap) == ([], 3000, 2)


def test_bank_and_revolut_topups_become_one_transfer():
    data = ("Data Op.;Data Val.;Causale;Descrizione;Importo;Divisa\n"
            "02/01/2024;02/01/2024;DISPOSIZIONE DI PAGAMENTO;RICARICA REVOLUT;'-100,00;EUR\n").encode()
    plan = prepare_export(export(OPENING))
    topups = [({}, "2024-01-02 09:00:00", 10000)]
    rows, matched = _bank(data, plan, "Credit Agricole", "Revolut", topups)
    assert matched == 0
    assert [(r["type"], r["amount_cents"], r["source"], r["destination"]) for r in rows] == [
        ("Transfer", 10000, "Credit Agricole", "Revolut")
    ]
    with pytest.raises(ValueError, match="uniquely match"):
        _bank(data, plan, "Credit Agricole", "Revolut", [])
