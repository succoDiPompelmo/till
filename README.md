# Till 💸

Personal expense tracker running entirely on Cloudflare — a **Python Worker** with a **D1** (SQLite) database.

Three ways to log expenses:

- **Telegram bot** — for anything not paid by Apple Pay (cash, bank transfers, online…): just send `12.50 lunch #food`.
- **PDF import** — send a statement or invoice as a Telegram document; Workers AI extracts expenses.
- **iPhone Shortcuts automation** — every Apple Pay payment is logged automatically through the Wallet *Transaction* trigger.

Uncategorized expenses get an inline keyboard in Telegram; tapping a category also *teaches* Till that merchant/description, so the next payment at the same place is categorized automatically.

```
Telegram ──webhook──▶ POST /telegram ─┐
iPhone Shortcut ────▶ POST /api/expenses ─┼─▶ Python Worker ─▶ D1
Spreadsheet/CSV ◀──── GET  /api/expenses ─┘         │
                                                     └─▶ Telegram Bot API (replies / notifications)
```

## Project layout

| Path | What |
| --- | --- |
| `src/entry.py` | Worker entrypoint: adapts the Workers runtime (Request, D1, `fetch`) to the app |
| `src/till/app.py` | HTTP routing, auth, Shortcut endpoint, CSV export |
| `src/till/bot.py` | Telegram message/command handling |
| `src/till/repository.py` | All SQL (runs on D1 in prod and sqlite3 in tests) |
| `src/till/money.py` | Amount parsing (`12,50 €`, `$1,234.56`, …) and formatting |
| `migrations/` | D1 schema migrations |
| `scripts/set_webhook.py` | Registers the Telegram webhook and command menu |
| `scripts/admin_server.py` | Local browser interface for bulk entry, CSV imports, and editing |

## Prerequisites

- [uv](https://docs.astral.sh/uv/) and **Node.js ≥ 22** (required by Wrangler)
- A Cloudflare account (`npx wrangler login`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather) (`/newbot`)

## Deploy

```powershell
# 1. Create the database and paste the printed database_id into wrangler.jsonc
npx wrangler d1 create till

# 2. Create the tables
npx wrangler d1 migrations apply till --remote

# 3. Deploy the Worker once so it exists on Cloudflare
uv run pywrangler deploy

# 4. Add secrets to the deployed Worker. Wrangler prompts for each value.
npx wrangler secret put TELEGRAM_BOT_TOKEN       # from BotFather
npx wrangler secret put TELEGRAM_WEBHOOK_SECRET  # random; Telegram sends it back on every webhook call
npx wrangler secret put SHORTCUT_TOKEN           # random; used by the iPhone Shortcut
npx wrangler secret put ALLOWED_CHAT_IDS         # your Telegram chat id(s), comma-separated (see below)

# 5. Point Telegram at the Worker (script prompts for the bot token and webhook secret without echoing them)
uv run scripts/set_webhook.py https://till.<your-subdomain>.workers.dev
```

Keep the bot token and webhook secret somewhere secure, such as a password manager: Cloudflare stores them as Worker secrets, but does not show their values later. The webhook setup script prompts for them interactively and does not save them to a file.

**Finding your chat id:** initially set `ALLOWED_CHAT_IDS` to a placeholder (for example `0`), then register the webhook and send `/start` to your bot. The bot replies with your chat id even though it is not yet authorized. Replace the placeholder by running `npx wrangler secret put ALLOWED_CHAT_IDS` again with your actual chat id(s), comma-separated.

Optional settings (`vars` in `wrangler.jsonc`, or secrets):

| Name | Default | Meaning |
| --- | --- | --- |
| `DEFAULT_CURRENCY` | `EUR` | Used when an amount has no symbol/code |
| `TIMEZONE` | `Europe/Rome` | Used for `/today`, `/month`, … and CSV dates |
| `NOTIFY_CHAT_ID` | the only allowed chat | Chat that receives a message for each Shortcut-logged payment |

## Local admin

The local admin is a browser interface for the **deployed** D1 database. It calls the Cloudflare D1 API directly; admin operations do not invoke the Worker. Telegram and Shortcuts continue using the Worker.

Apply the migrations to the remote database:

```powershell
npx wrangler d1 migrations apply till --remote
```

For databases created before the source check was removed from the initial schema, reapplying migrations will not update the existing table. They require a separate migration or a database reset.

Create a [Cloudflare API token](https://developers.cloudflare.com/fundamentals/api/get-started/create-token/) with D1 read and write permissions scoped to the appropriate account, using the narrowest available resource scope. Find the account ID in the Cloudflare dashboard and the D1 database ID in the D1 dashboard or `wrangler.jsonc`. Add `ADMIN_CLOUDFLARE_ACCOUNT_ID`, `ADMIN_D1_DATABASE_ID`, and `ADMIN_CLOUDFLARE_API_TOKEN` to `.dev.vars` (see `.dev.vars.example`), then start the server:

```powershell
uv run --env-file .dev.vars python scripts/admin_server.py
```

Alternatively, run `uv run python scripts/admin_server.py <account-id> <database-id>` and enter the token at the prompt. Explicit IDs override environment values; the prompt is used when `ADMIN_CLOUDFLARE_API_TOKEN` is unset. Existing environment variables take precedence over values loaded by `uv` from the file.

Open the printed `http://127.0.0.1:8765` address. Stop the server with Ctrl+C. The token is not sent to the browser. `.dev.vars` is plaintext and Wrangler also exposes its entries as bindings to the local Worker; keep it private and do not use untrusted Worker code. The server listens only on loopback; anyone with access to your computer while it is running may be able to use it. The Cloudflare token grants direct database access and can be more powerful than an application token: keep it private and revoke it if compromised.

The local timezone defaults to `Europe/Rome`. If your deployed Worker uses a different `TIMEZONE`, pass `--timezone <IANA-timezone>` so dates match. The admin panel accepts and displays EUR only; non-EUR records created elsewhere are excluded with a warning and are not converted or modified. Telegram and other interfaces retain their existing currency support. Direct API operations still count toward [D1's free limits](https://developers.cloudflare.com/d1/platform/pricing/) and Cloudflare API limits.

The Overview page shows each account's calculated EUR balance and total, and month-end balances for a selected year. Its daily balance chart lets you select accounts, show or hide their total, and inspect daily closing values by hovering or using arrow keys. The chart and monthly balances include transactions up to the local day or month's end, including any future-dated entries; future points are not forecasts. Before an opening balance the account balance is unknown; totals marked `*` and dashed chart segments exclude unknown balances. Accounts without a EUR opening balance are also excluded from current totals. The Analysis page shows net EUR spending for a selected month, broken down by category, merchant, and account, with category and calendar-year monthly graphs. The trend graph shows months without entries as zero; the trend table lists months with entries. All EUR expenses are included, even beyond the editing page; refunds reduce spending, and income and transfers are excluded. Months use the configured timezone. Use the Expense management page to find, edit, or import EUR expenses.

Choose a month to find expenses and edit their amount, date, description, merchant, category, tags, account, or card. Tags are stored and returned as arrays; in the admin interface, enter multiple tags separated by commas (for example `Electricity, Utilities`). Add several rows manually, or load a UTF-8 CSV with a header and map its columns. Comma, semicolon, tab, and pipe delimiters are supported. The CSV can contain up to 500 rows per import; split larger files first. Map at least date and amount, and map any currency column so non-EUR rows can be rejected. CSV dates can be ISO 8601, `DD/MM/YYYY`, or `MM/DD/YYYY`; choose the format explicitly. Manually entered dates must be ISO 8601 (`YYYY-MM-DD` or a date-time with an optional offset); dates without offsets use the Worker's timezone. Blank account is unassigned, and nonblank accounts must already exist. Positive amounts are expenses and negative amounts are refunds. Use the sign reversal option for bank CSVs that use negative spending, and exclude income and transfers.

Validate and inspect the normalized rows before confirming. The entire batch is rejected if any row is invalid. Imports are **not deduplicated**: repeated or overlapping imports create duplicates. If a save times out, check existing expenses before retrying. Editing and importing can change calculated account balances, including when a date crosses an opening balance. Admin edits do not change learned merchant or card rules and do not send Telegram notifications.

### One-time Firefly migration

The Firefly migration is separate from the expense CSV importer. It imports withdrawals as expenses, deposits as income, transfers as transfers, and opening balances at their original timestamps. Asset accounts without an opening receive a zero opening at their first transaction. Existing Till expenses are retained, but **all existing Till opening balances, income, and transfers are deleted**, including records later than the export. Notes and bill links are discarded. The original source fields other than notes and bill are retained for provenance; categories and tags on income and transfers are not currently exposed in Till's normal interface or reports.

First, preview the source locally without connecting to Cloudflare:

```powershell
uv run python scripts/import_firefly.py "<path-to-firefly-export.csv>" --details
```

Review the account mappings and balances against Firefly. Tags are interpreted as comma-separated; a literal comma in a tag name cannot be distinguished from a separator. By default, account names match existing Till accounts case-insensitively or are created as new accounts. For renamed accounts, optionally supply `--account-map "<path-to-account-map.json>"`, containing a JSON object such as `{"Old Firefly name": "Existing Till name"}`. Two Firefly accounts cannot map to the same Till account; resolve such cases separately. Keep the export and mapping file in a private location outside the repository.

Before using the target preview, back up the remote D1 database to a private, secure location and apply the migrations:

```powershell
npx wrangler d1 export till --remote --output "<secure-backup-path.sql>"
npx wrangler d1 migrations apply till --remote
uv run python scripts/import_firefly.py "<path-to-firefly-export.csv>" --account-id "<account-id>" --database-id "<database-id>" --details
```

For the combined Firefly, Revolut, Crédit Agricole, Edenred and BBVA migration, provide all statements and the expected balances in cents:

```powershell
uv run python scripts/import_firefly.py "<firefly.csv>" --revolut "<revolut.csv>" --credit-agricole "<credit.csv>" --edenred "<edenred-1.xlsx>" "<edenred-2.xlsx>" --bbva "<bbva.xlsx>" --expect-balance "Revolut=<cents>" --expect-balance "Credit Agricole=<cents>" --expect-balance "Edenred=<cents>" --expect-balance "BBVA=<cents>"
```

Add the target options above for a database preview or `--apply` to import. Expected balances use the mapped Till account names. The reconciler checks statement balances, skips cancelled Revolut entries, includes pending ones as expenses, adds fees, treats ATM withdrawals as expenses, and matches transfers between Crédit Agricole and Revolut. Existing matching Revolut expenses retain their IDs and categories. Matching requires the same account, currency and amount, a timestamp within two minutes, and compatible merchant names; ambiguous or unmatched overlapping Till expenses stop the import. Review all overlap counts and account mappings before applying.

The BBVA-to-Scalable transfers create a Scalable account; add its opening balance separately with `/openingbalance`. A transfer has one date in Till, so the two sides can differ from their bank statement dates. Pending Revolut entries have no pending status in Till; after importing, do not import those entries again when they complete. The statement reconciler is designed for the formats and account relationships described above and rejects unsupported formats and ambiguous matches.

The token is prompted without echo and is not saved. Add `--account-map` to both previews if needed. The target preview checks the existing ledger and stops on overlapping expenses unless the combined import finds a unique Revolut match as described above; it also stops if a retained expense's account and currency have no Firefly opening. Resolve those cases manually before importing. Unassigned expenses remain unassigned, and existing accounts absent from the export have no opening after the reset. Review those warnings and any gap between the export and current Till data.

When the backup and preview are satisfactory, run the target command again with `--apply`. The tool prints the mappings and deletion counts and requires typing `REPLACE`. It performs the reset and import in one guarded SQLite statement; if the relevant database rows change after preview, the import fails without applying. A successful migration is recorded once and cannot be repeated. If the request times out, **do not retry blindly**: inspect `firefly_import_run` and the ledger to determine whether it committed. Reconcile imported transaction counts and account balances, including any retained later expenses, before resuming normal use.

## Telegram usage

| Message | Effect |
| --- | --- |
| `12.50 lunch with Marco #food` | Logs €12.50, description "lunch with Marco", category `food` |
| `8,90 taxi` / `taxi 8,90` | Amount can come first or last; comma or dot decimals |
| `20 USD souvenir`, `£3 coffee` | Other currencies (totals are kept per currency) |
| `-15 refund #shopping` | Refunds are negative amounts |
| `12.50 lunch #food @revolut` | Assigns the expense to an account; omit `@...` to choose from Telegram buttons |
| `/quick` | Guided transfer, income / top-up, investment interest, or expense |
| `/today` `/week` `/month` `/year` `/month 2026-09` | Totals by account and category (currencies remain separate) |
| `/accounts` / `/accounts month` | List accounts / spending by account for a period |
| `/last [n]` | Latest expenses with their ids |
| `/undo`, `/del <id>` | Delete |
| `/cat <id> <category>` | Recategorize (and remember the merchant/description) |
| `/account <id> <name>` | Assign or change an expense's account |
| `/addaccount <name>` | Add an account |
| `/mapcard "Card or Pass" <account>` | Map an Apple Pay card label to an account |
| `/openingbalance "BBVA" 1200 EUR` | Record BBVA's opening balance for EUR (once per account/currency) |
| `/income "BBVA" 2000 EUR salary` | Record income or a top-up |
| `/transfer "BBVA" "Cash" 100 EUR` | Move money between accounts; transfers are not expenses |
| `/balance` | Show calculated account balances and overall totals by currency |
| `/transfers [n]` | Show recent transfers |

The initial accounts are **BBVA**, **Revolut**, **Prima Welfare**, and **Edenred**. Add more with `/addaccount`. If a Telegram expense has no account, Till asks you to pick one. Existing expenses without an account appear under **Unassigned**; use `/account <id> <name>` to assign them.

Use `/quick` to choose an action and account with buttons, then reply to the bot's prompt with the amount and optional details. For a transfer, choose both accounts. Income and interest increase the chosen account's balance; expenses decrease it, and negative expenses are refunds. Both income and expenses can be recorded for Edenred and Prima Welfare. Interest is recorded as income with an `Interest` note. If a reply is invalid, reply again to the original prompt. The shortcut records the transaction immediately on a valid reply; do not send it twice. Existing deployments can rerun `scripts/set_webhook.py` to add `/quick` to Telegram's command menu; this also resets the webhook and discards pending Telegram updates.

### PDF import

Send a PDF as a document to the bot. To assign its expenses to an existing account, use the account name as the document caption (for example `BBVA`); without a caption, expenses are unassigned. An unknown caption rejects the import. The bot imports automatically and replies with each imported expense's ID, date, merchant, and amount. Use `/del <id>` or `/account <id> <name>` to correct entries.

Till extracts text per page and sends it to Workers AI. For a page without sufficient text it attempts vision on a single embedded scan image of at most 2 MB; PDFs requiring full page rendering, multiple image tiles, or password decryption are not supported. PDFs are limited to 10 MB and 20 pages. The whole import fails if a page cannot be processed; malformed or incomplete AI transaction rows, income, and transfers are skipped. The skip count cannot include transactions the AI failed to detect. AI can make mistakes: check the resulting list against the document, especially dates, amounts, refunds, and invoice totals.

Imports are **not** deduplicated: resending a PDF, Telegram retries, overlapping statements, or an invoice and a bank statement can create duplicate expenses. The original PDF is not stored, but its contents are sent to Cloudflare Workers AI, with one AI request per page; normal Workers AI usage limits and charges apply.

The scanned-image fallback uses Cloudflare's Llama 3.2 Vision model, which requires accepting Meta's license and acceptable use policy with an initial request before first use. Follow the [model setup instructions](https://developers.cloudflare.com/workers-ai/models/llama-3.2-11b-vision-instruct/). AI bindings can use remote resources and incur charges even during local development.

For balances, add any accounts you use (for example `/addaccount Cash`) and enter each account's real starting balance with `/openingbalance "Account name" amount [currency]`. This is a baseline as of the moment you run the command: older expenses already in Till are not subtracted again. Set one opening balance for each currency you want tracked. Then record incoming money with `/income`, expenses as usual, and movements between your own accounts with `/transfer`. A cash withdrawal is a transfer (for example BBVA → Cash), not an expense; log the cash purchases separately. `/balance` applies expenses and refunds after each account/currency's opening balance and includes income and transfers. Overall totals include only account/currency pairs with opening balances; missing openings are listed separately. Currencies are calculated independently; the balance may go below zero if the opening balance or a transaction is missing.

## iPhone Shortcuts

Create a personal automation or shortcut that sends an HTTP `POST` request to:

```text
https://till.<your-subdomain>.workers.dev/api/expenses
```

Configure the request with:

- **Authorization header:** name the header `Authorization` and use the standard bearer-token format with your `SHORTCUT_TOKEN` secret as the credential.
- **JSON body:** include an `amount` field, and optionally fields for `merchant` and `card`. Use the variables provided by your chosen Shortcut trigger where available.

Example request body:

```json
{
  "amount": "12,40 €",
  "merchant": "Example Shop",
  "card": "My Revolut Card"
}
```

`amount` is required and can be a number or a currency-formatted string. Optional fields are `currency` (ISO code), `category`, `account` (account name), `name` (description), `note` (description alias), and `date` (ISO 8601; defaults to the time the Worker receives the request). For Wallet/card automations, send the card label when available; Till can ask you to map an unrecognized card to an account. Leave `account` out if you want that card mapping to determine the account.

Available triggers, input variables, and the Shortcuts interface can differ between iOS versions and payment methods. Choose a trigger that provides the transaction details you need, and map its amount value to the JSON key `amount`. A manually run shortcut can use prompts for an amount and description instead. Test with a small expense and remove the test entry afterward.

## Export

```powershell
curl -H "Authorization: Bearer <SHORTCUT_TOKEN>" "https://till.<your-subdomain>.workers.dev/api/expenses?period=2026-10&format=csv"
```

`period` is `today`, `week`, `month` (default), `year` or `YYYY-MM`; omit `format=csv` for JSON. Expense JSON includes a `tags` array; CSV exports encode that array as JSON in the tags column. The Shortcut endpoint accepts an optional `tags` array of strings.

## Development

```powershell
uv sync
uv run pytest                                       # unit tests (real SQL on sqlite3)

Copy-Item .dev.vars.example .dev.vars               # local-only secrets (not needed to deploy)
npx wrangler d1 migrations apply till --local
uv run pywrangler dev                               # http://localhost:8787
```

`.dev.vars` is a plain-text file for local development, not an encrypted vault. Keep it out of synced/shared folders if possible, use local/test credentials, and never commit it.

Schema changes: `npx wrangler d1 migrations create till <name>`, then apply `--local` / `--remote`. For an existing deployment, apply all new migrations before deploying code that depends on them:

```powershell
npx wrangler d1 migrations apply till --remote
uv run pywrangler deploy
```
