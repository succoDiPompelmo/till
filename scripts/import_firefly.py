"""Preview or perform a one-time Firefly III migration into Till."""

import argparse
import asyncio
import getpass
import json
import sys
from collections import defaultdict
from pathlib import Path

from till.d1_api import D1ApiDatabase, D1Error
from till.firefly import migration_statement, prepare_export, snapshot_sql
from till.reconcile import prepare_combined
from till.repository import Repository


def summary(plan):
    print("Firefly transaction counts:")
    for kind, count in sorted(plan["counts"].items()):
        print(f"  {kind}: {count}")
    print(f"Asset accounts: {len(plan['accounts'])}")
    print(f"Zero opening balances to create: {len(plan['zero_openings'])}")
    print(f"Last transaction (UTC): {plan['last_date']}")


def details(plan):
    print("Firefly account -> Till account:")
    for source, target in plan["account_mappings"]:
        print(f"  {source} -> {target}")
    print("Zero openings:")
    for item in plan["zero_openings"]:
        print(f"  {item['account']} ({item['currency']}, {item['date']} UTC)")
    balances = defaultdict(int)
    for row in plan["rows"]:
        pair = (row["currency"], row["destination"])
        if row["type"] in ("Opening balance", "Deposit", "Transfer"):
            balances[pair] += row["amount_cents"]
        if row["type"] in ("Withdrawal", "Transfer"):
            balances[(row["currency"], row["source"])] -= row["amount_cents"]
    print("Balances from Firefly history only (before retained Till expenses):")
    for (currency, account), cents in sorted(balances.items()):
        sign = "-" if cents < 0 else ""
        print(f"  {account}: {sign}{abs(cents) // 100}.{abs(cents) % 100:02d} {currency}")


def verify_import(db, plan):
    rows = asyncio.run(db.all(
        "SELECT"
        " (SELECT COUNT(*) FROM firefly_import_run WHERE id = 1 AND source_digest = ? AND payload = '{}') AS runs,"
        " (SELECT COUNT(*) FROM firefly_imports) AS source_rows,"
        " (SELECT COUNT(*) FROM expenses WHERE firefly_key IS NOT NULL) AS expenses,"
        " (SELECT COUNT(*) FROM account_funds WHERE kind = 'opening' AND firefly_key IS NOT NULL) AS openings,"
        " (SELECT COUNT(*) FROM account_funds WHERE kind = 'opening' AND firefly_key IS NULL) AS zero_openings,"
        " (SELECT COUNT(*) FROM account_funds WHERE kind = 'income' AND firefly_key IS NOT NULL) AS income,"
        " (SELECT COUNT(*) FROM transfers WHERE firefly_key IS NOT NULL) AS transfers",
        (plan["digest"],),
    ))
    expected = {
        "runs": 1, "source_rows": len(plan["rows"]),
        "expenses": plan["counts"].get("Withdrawal", 0),
        "openings": plan["counts"].get("Opening balance", 0),
        "zero_openings": len(plan["zero_openings"]),
        "income": plan["counts"].get("Deposit", 0),
        "transfers": plan["counts"].get("Transfer", 0),
    }
    if len(rows) != 1 or rows[0] != expected:
        raise D1Error("Import was submitted but verification failed; inspect the ledger before taking further action.")


def check_balances(plan, expected, snapshot=None, statement=None):
    balances = defaultdict(int)
    for row in plan["rows"]:
        if row["type"] in ("Opening balance", "Deposit", "Transfer"):
            balances[row["destination"]] += row["amount_cents"]
        if row["type"] in ("Withdrawal", "Transfer"):
            balances[row["source"]] -= row["amount_cents"]
    if snapshot is not None:
        payload = json.loads(statement[1][2])
        linked = {row["existing_id"] for row in payload["rows"] if "existing_id" in row}
        for row in json.loads(snapshot)["expenses"]:
            if row[0] not in linked and row[7]:
                balances[row[7]] -= row[1]
    for account, cents in expected.items():
        if balances[account] != cents:
            raise ValueError(f"Balance mismatch for {account}: {balances[account]} cents, expected {cents} cents")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, help="Firefly transaction CSV")
    parser.add_argument("--account-id", help="Cloudflare account ID")
    parser.add_argument("--database-id", help="D1 database ID")
    parser.add_argument("--apply", action="store_true", help="Perform the destructive migration after confirmation")
    parser.add_argument("--details", action="store_true", help="Print mapped account names and zero openings")
    parser.add_argument("--account-map", type=Path, help="JSON object mapping Firefly account names to Till names")
    parser.add_argument("--revolut", type=Path)
    parser.add_argument("--credit-agricole", type=Path)
    parser.add_argument("--edenred", type=Path, nargs=2)
    parser.add_argument("--bbva", type=Path)
    parser.add_argument("--expect-balance", action="append", default=[], metavar="ACCOUNT=CENTS",
                        help="Expected final account balance in integer cents; repeat per account")
    args = parser.parse_args()
    if bool(args.account_id) != bool(args.database_id):
        parser.error("--account-id and --database-id must be provided together")
    if args.apply and not args.account_id:
        parser.error("--apply requires --account-id and --database-id")
    try:
        content = args.export.read_bytes()
        mappings = json.loads(args.account_map.read_text(encoding="utf-8-sig")) if args.account_map else None
        if args.account_map and not isinstance(mappings, dict):
            raise ValueError("Account mapping must be a JSON object")
        db = None
        snapshot = None
        existing_accounts = []
        if args.account_id:
            token = getpass.getpass("Cloudflare API token: ").strip()
            db = D1ApiDatabase(args.account_id, args.database_id, token)
            runs = asyncio.run(db.all("SELECT source_digest FROM firefly_import_run"))
            if runs:
                raise ValueError("A Firefly import is already recorded; do not retry or reset the ledger")
            snapshot = asyncio.run(db.all(snapshot_sql()))[0]["snapshot"]
            state = json.loads(snapshot)
            existing_accounts = [row[1] for row in state["accounts"]]
        statement_paths = (args.revolut, args.credit_agricole, args.edenred, args.bbva)
        if any(statement_paths) and not all(statement_paths):
            raise ValueError("Provide all four statement options together")
        expected = {}
        for value in args.expect_balance:
            account, separator, cents = value.rpartition("=")
            if not separator or not account or not cents.lstrip("-").isdigit() or account in expected:
                raise ValueError("Expected balance must be a unique ACCOUNT=integer-cents entry")
            expected[account] = int(cents)
        if all(statement_paths):
            if len(expected) < 4:
                raise ValueError("Combined import requires expected balances for all four statement accounts")
            plan = prepare_combined(content, args.revolut.read_bytes(), args.credit_agricole.read_bytes(),
                                    [p.read_bytes() for p in args.edenred], args.bbva.read_bytes(),
                                    existing_accounts, mappings)
            mapped = dict(plan["account_mappings"])
            required = {mapped[name] for name in ("Revolut", "Credit Agricole", "Edenred", "BBVA")}
            if not required <= expected.keys():
                raise ValueError("Expected balances must cover Revolut, Credit Agricole, Edenred and BBVA")
        else:
            if expected:
                raise ValueError("Expected balances require all statement options")
            plan = prepare_export(content, existing_accounts, mappings)
        summary(plan)
        if "reconciliation" in plan:
            print("Statement overlap removed:", plan["reconciliation"]["overlap"])
            print(f"Scalable opening balance is unknown: {plan['reconciliation']['scalable']}")
            if (expected[mapped["Revolut"]] != plan["reconciliation"]["revolut_statement_balance_cents"]
                    or expected[mapped["BBVA"]] != plan["reconciliation"]["bbva_statement_balance_cents"]):
                raise ValueError("Expected Revolut or BBVA balance differs from its statement")
            if db is None:
                check_balances(plan, expected)
                print("All expected balances reconcile with the combined source history.")
        if args.details or args.apply:
            details(plan)
        if db is None:
            print("Source-only preview; the target database was not checked.")
            return 0
        state = json.loads(snapshot)
        print(f"Existing expenses to retain: {len(state['expenses'])}")
        unassigned = sum(row[7] is None or not row[7].strip() for row in state["expenses"])
        if unassigned:
            print(f"Warning: {unassigned} retained expenses have no account and won't affect balances.")
        print(f"Existing opening/income rows to DELETE: {len(state['account_funds'])}")
        print(f"Existing transfers to DELETE: {len(state['transfers'])}")
        extra_accounts = set(existing_accounts) - set(plan["accounts"])
        if extra_accounts:
            print(f"Warning: {len(extra_accounts)} existing Till accounts have no imported opening balance.")
        sql, params = migration_statement(plan, snapshot)
        if expected:
            check_balances(plan, expected, snapshot, (sql, params))
            linked = sum("existing_id" in row for row in json.loads(params[2])["rows"])
            print(f"Existing expenses linked without duplication: {linked}")
            print("All expected balances reconcile, including retained expenses.")
        else:
            print("No overlapping existing expense dates found.")
        if not args.apply:
            print("Target preview only; nothing was changed.")
            return 0
        print("Back up the database first. All existing openings, income and transfers will be deleted.")
        print("Expense records will be retained. Verify account mappings and duplicate history before proceeding.")
        try:
            confirmation = input("Type REPLACE to confirm the backup and import: ").strip()
        except EOFError:
            confirmation = ""
        if confirmation != "REPLACE":
            print("Cancelled; nothing was changed.")
            return 1
        asyncio.run(db.run(sql, params))
        verify_import(db, plan)
        if expected:
            actual = {row["account"]: row["balance_cents"] for row in asyncio.run(Repository(db).balances("EUR"))}
            if any(actual.get(account) != cents for account, cents in expected.items()):
                raise D1Error("Import committed but account balances did not verify; inspect the ledger.")
        print("Import committed and row counts verified. Reconcile account balances before using Till.")
        return 0
    except (OSError, ValueError, D1Error, json.JSONDecodeError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        print("If a write was attempted, check firefly_import_run and the database before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
