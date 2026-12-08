"use strict";

const fields = ["date", "amount", "description", "merchant", "category", "tags", "account", "card"];
const mappingFields = ["date", "amount", "currency", ...fields.slice(2)];
const $ = id => document.getElementById(id);
let csvData = null;
let reviewed = null;
let offset = 0;
let current = [];
let batchVersion = 0;
let analysisVersion = 0;
let analysisRequested = false;
let historyVersion = 0;

function message(text) { $("message").textContent = text; }
async function request(path, method = "GET", data = null) {
  const options = {method};
  if (data !== null) {
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) {
    const details = (result.rows || []).map(row => `Row ${row.row}: ${row.error}`).join("\n");
    throw new Error([result.error || `HTTP ${response.status}`, details].filter(Boolean).join("\n"));
  }
  if ("non_eur_excluded" in result) $("currency-warning").hidden = !result.non_eur_excluded;
  return result;
}
function showError(error) { message(error.message); }
function button(text, action) {
  const el = document.createElement("button");
  el.type = "button";
  el.textContent = text;
  el.addEventListener("click", action);
  return el;
}
function input(field, value = "") {
  const el = document.createElement("input");
  el.value = field === "tags" && Array.isArray(value) ? value.join(", ") : value || "";
  el.setAttribute("aria-label", field);
  if (field === "account") el.setAttribute("list", "accounts");
  return el;
}
function invalidateReview() {
  batchVersion++;
  reviewed = null;
  $("review-panel").hidden = true;
}
function addRow(values = {}) {
  const tr = document.createElement("tr");
  for (const field of fields) {
    const td = document.createElement("td");
    const el = input(field, values[field]);
    el.dataset.field = field;
    el.addEventListener("input", invalidateReview);
    td.append(el);
    tr.append(td);
  }
  const td = document.createElement("td");
  td.append(button("Remove", () => { tr.remove(); invalidateReview(); }));
  tr.append(td);
  $("batch").append(tr);
  invalidateReview();
}
function batchRows() {
  return Array.from($("batch").rows, tr => {
    const row = Object.fromEntries(Array.from(tr.querySelectorAll("input"), el => [el.dataset.field, el.value.trim()]));
    row.tags = parseTags(row.tags);
    return row;
  });
}
function parseTags(value) { return value ? value.split(",").map(tag => tag.trim()).filter(Boolean) : []; }
function cell(tr, value) {
  const td = document.createElement("td");
  td.textContent = value ?? "";
  tr.append(td);
}
function money(cents) {
  const absolute = Math.abs(cents);
  const whole = String(Math.floor(absolute / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${cents < 0 ? "-" : ""}${whole}.${String(absolute % 100).padStart(2, "0")}`;
}
function expenseFields(e) {
  return {date: e.date, amount: money(e.amount_cents), currency: e.currency, description: e.description,
          merchant: e.merchant, category: e.category, tags: e.tags, account: e.account, card: e.card};
}
async function loadBalances() {
  $("balance-totals").textContent = "Loading balances...";
  $("balance-results").replaceChildren();
  $("balance-missing").textContent = "";
  let data;
  try { data = await request("/api/admin/balances"); }
  catch (error) { $("balance-totals").textContent = "Could not load balances."; throw error; }
  const totals = Object.entries(data.totals).sort(([a], [b]) => a.localeCompare(b));
  $("balance-totals").textContent = totals.length
    ? totals.map(([currency, cents]) => `${money(cents)} ${currency}`).join(" · ")
    : "No balances with an opening balance set.";
  const rows = [
    ...data.balances.map(row => ({...row, value: money(row.balance_cents)})),
    ...data.missing_openings.map(row => ({...row, value: "Opening balance not set"})),
  ];
  rows.sort((a, b) => a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency));
  for (const row of rows) {
    const tr = document.createElement("tr");
    for (const value of [row.account, row.currency, row.value]) cell(tr, value);
    $("balance-results").append(tr);
  }
  if (data.missing_openings.length) {
    $("balance-missing").textContent = "Accounts without an opening balance are excluded from the totals.";
  }
}
async function loadHistory() {
  const year = $("balance-year").value;
  if (!/^\d{1,4}$/.test(year) || Number(year) < 1 || Number(year) > 9998) throw new Error("Choose a year from 1 to 9998.");
  const version = ++historyVersion;
  $("balance-history").replaceChildren();
  clearBalanceChart();
  $("history-status").textContent = "Loading monthly balances...";
  let data;
  try { data = await request(`/api/admin/balance-history?year=${year.padStart(4, "0")}`); }
  catch (error) {
    if (version === historyVersion) $("history-status").textContent = "Could not load monthly balances.";
    throw error;
  }
  if (version !== historyVersion) return;
  updateBalanceChart(data, year.padStart(4, "0"));
  const key = row => JSON.stringify([row.account.toLowerCase(), row.currency]);
  const pairs = new Map([...data.balances, ...data.missing_openings].map(row => [key(row), row]));
  const values = new Map();
  for (const row of data.history) {
    if (!values.has(key(row))) values.set(key(row), new Map());
    values.get(key(row)).set(row.month, row.balance_cents);
  }
  const totals = new Map();
  const rows = [...pairs.values()].sort((a, b) => a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency));
  for (const row of rows) {
    const months = values.get(key(row)) || new Map();
    if (!totals.has(row.currency)) totals.set(row.currency, Array.from({length: 12}, () => ({sum: 0, known: 0, missing: 0})));
    const tr = document.createElement("tr");
    cell(tr, row.account);
    cell(tr, row.currency);
    for (let month = 1; month <= 12; month++) {
      const total = totals.get(row.currency)[month - 1];
      if (months.has(month)) {
        const amount = months.get(month);
        total.sum += amount;
        total.known++;
        cell(tr, money(amount));
      } else {
        total.missing++;
        cell(tr, "—");
      }
    }
    $("balance-history").append(tr);
  }
  for (const [currency, months] of [...totals].sort(([a], [b]) => a.localeCompare(b))) {
    const tr = document.createElement("tr");
    tr.className = "history-total";
    cell(tr, "Total");
    cell(tr, currency);
    for (const month of months) cell(tr, month.known ? `${money(month.sum)}${month.missing ? " *" : ""}` : "—");
    $("balance-history").append(tr);
  }
  $("history-status").textContent = rows.length ? `Closing balances for ${year}.` : "No accounts to display.";
}
function chart(container, groups) {
  container.replaceChildren();
  if (!groups.size) {
    container.textContent = "No expenses to display.";
    return;
  }
  const svgNS = "http://www.w3.org/2000/svg";
  for (const [currency, rows] of [...groups].sort(([a], [b]) => a.localeCompare(b))) {
    const heading = document.createElement("h4");
    heading.textContent = currency;
    container.append(heading);
    const max = rows.reduce((largest, row) => Math.max(largest, Math.abs(row.amount_cents)), 0);
    for (const row of rows) {
      const wrapper = document.createElement("div");
      wrapper.className = "chart-row";
      const label = document.createElement("span");
      label.textContent = row.label;
      const svg = document.createElementNS(svgNS, "svg");
      svg.setAttribute("viewBox", "0 0 200 16");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("aria-hidden", "true");
      const axis = document.createElementNS(svgNS, "line");
      for (const [key, value] of Object.entries({x1: 100, x2: 100, y1: 0, y2: 16})) axis.setAttribute(key, value);
      axis.setAttribute("class", "chart-axis");
      const bar = document.createElementNS(svgNS, "rect");
      const width = max ? Math.abs(row.amount_cents) / max * 98 : 0;
      for (const [key, value] of Object.entries({x: row.amount_cents < 0 ? 100 - width : 100, y: 2, width, height: 12})) bar.setAttribute(key, value);
      bar.setAttribute("class", row.amount_cents < 0 ? "chart-negative" : "chart-positive");
      svg.append(axis, bar);
      const amount = document.createElement("span");
      amount.className = "chart-amount";
      amount.textContent = money(row.amount_cents);
      wrapper.append(label, svg, amount);
      container.append(wrapper);
    }
  }
}
async function analyze() {
  const period = $("analysis-period").value;
  if (!period) throw new Error("Choose a month to analyze.");
  analysisRequested = true;
  const version = ++analysisVersion;
  $("analysis").hidden = true;
  const data = await request(`/api/admin/analysis?period=${encodeURIComponent(period)}`);
  if (version !== analysisVersion) return;
  const totals = new Map();
  for (const name of ["category", "merchant", "account"]) {
    const body = $(`analysis-${name}`);
    body.replaceChildren();
    const rows = data.breakdowns.filter(row => row.dimension === name);
    rows.sort((a, b) => a.currency.localeCompare(b.currency) || b.amount_cents - a.amount_cents || a.label.localeCompare(b.label));
    for (const row of rows) {
      const tr = document.createElement("tr");
      for (const value of [row.label, row.currency, money(row.amount_cents), row.count]) cell(tr, value);
      body.append(tr);
      if (name === "category") totals.set(row.currency, (totals.get(row.currency) || 0) + row.amount_cents);
    }
  }
  const categoryGroups = new Map();
  for (const row of data.breakdowns.filter(row => row.dimension === "category")) {
    if (!categoryGroups.has(row.currency)) categoryGroups.set(row.currency, []);
    categoryGroups.get(row.currency).push(row);
  }
  for (const rows of categoryGroups.values()) rows.sort((a, b) => b.amount_cents - a.amount_cents || a.label.localeCompare(b.label));
  chart($("category-chart"), categoryGroups);
  const trendGroups = new Map();
  for (const row of data.trends) {
    if (!trendGroups.has(row.currency)) trendGroups.set(row.currency, new Map());
    trendGroups.get(row.currency).set(row.month, row.amount_cents);
  }
  chart($("trend-chart"), new Map([...trendGroups].map(([currency, months]) => [
    currency, Array.from({length: 12}, (_, i) => {
      const month = String(i + 1).padStart(2, "0");
      return {label: `${period.slice(0, 4)}-${month}`, amount_cents: months.get(month) ?? 0};
    }),
  ])));
  $("analysis-trend").replaceChildren();
  for (const row of data.trends) {
    const tr = document.createElement("tr");
    for (const value of [`${period.slice(0, 4)}-${row.month}`, row.currency, money(row.amount_cents), row.count]) cell(tr, value);
    $("analysis-trend").append(tr);
  }
  $("analysis-title").textContent = `Net spending for ${period}`;
  $("analysis-total").textContent = totals.size
    ? Array.from(totals, ([currency, cents]) => `${money(cents)} ${currency}`).sort().join(" · ")
    : "No expenses in this month.";
  $("trend-title").textContent = `Monthly trend for ${period.slice(0, 4)} (months with entries)`;
  $("analysis").hidden = false;
}
async function load() {
  const period = $("period").value;
  if (!period) throw new Error("Choose a month.");
  const data = await request(`/api/admin/expenses?period=${encodeURIComponent(period)}&offset=${offset}`);
  current = data.expenses;
  $("results").replaceChildren();
  for (const e of current) {
    const tr = document.createElement("tr");
    for (const value of [e.date, `${money(e.amount_cents)} ${e.currency}`, e.description || e.merchant, e.category, (e.tags || []).join(", "), e.account]) cell(tr, value);
    const td = document.createElement("td");
    td.append(button("Edit", () => edit(e)));
    tr.append(td);
    $("results").append(tr);
  }
  $("page").textContent = `${current.length} expenses (offset ${offset})`;
  $("previous").disabled = offset === 0;
  $("next").disabled = !data.has_more;
}
function edit(e) {
  $("edit-title").textContent = `Edit expense #${e.id}`;
  $("edit").dataset.id = e.id;
  $("edit-fields").replaceChildren();
  const values = expenseFields(e);
  for (const field of fields) {
    const label = document.createElement("label");
    label.textContent = field;
    const el = input(field, values[field]);
    el.name = field;
    label.append(el);
    $("edit-fields").append(label);
  }
  $("edit").hidden = false;
}

$("refresh-balances").addEventListener("click", () => Promise.all([loadBalances(), loadHistory()]).catch(showError));
$("load-history").addEventListener("click", () => loadHistory().catch(showError));
$("balance-year").addEventListener("input", () => {
  historyVersion++;
  $("balance-history").replaceChildren();
  clearBalanceChart();
  $("history-status").textContent = "Select Show year to load balances.";
});
$("analyze").addEventListener("click", () => analyze().catch(showError));
$("analysis-period").addEventListener("change", () => { analysisVersion++; analysisRequested = false; $("analysis").hidden = true; });
$("load").addEventListener("click", () => { offset = 0; load().catch(showError); });
$("previous").addEventListener("click", () => { offset = Math.max(0, offset - 100); load().catch(showError); });
$("next").addEventListener("click", () => { offset += 100; load().catch(showError); });
$("cancel-edit").addEventListener("click", () => { $("edit").hidden = true; });
$("edit").addEventListener("submit", async event => {
  event.preventDefault();
  const submit = $("edit").querySelector("[type=submit]");
  submit.disabled = true;
  try {
    const data = Object.fromEntries(new FormData($("edit")));
    data.tags = parseTags(data.tags);
    await request(`/api/admin/expenses/${$("edit").dataset.id}`, "PUT", data);
    $("edit").hidden = true;
    message("Expense updated.");
    await load();
    if (analysisRequested) analyze().catch(showError);
  } catch (error) { showError(error); }
  finally { submit.disabled = false; }
});
$("add-row").addEventListener("click", () => addRow({date: new Date().toLocaleDateString("en-CA")}));
$("review").addEventListener("click", async () => {
  invalidateReview();
  try {
    const rows = batchRows();
    const version = batchVersion;
    const data = await request("/api/admin/expenses", "POST", {expenses: rows, preview: true});
    if (version !== batchVersion) return message("The batch changed during validation. Validate it again.");
    reviewed = rows;
    $("preview").replaceChildren();
    for (const e of data.expenses) {
      const tr = document.createElement("tr");
      for (const value of [e.spent_at, money(e.amount_cents), e.currency, e.description, e.merchant, e.category, (e.tags || []).join(", "), e.account, e.card]) cell(tr, value);
      $("preview").append(tr);
    }
    $("review-panel").hidden = false;
    message(`${rows.length} rows validated. Review before saving.`);
  } catch (error) { showError(error); }
});
$("save-batch").addEventListener("click", async () => {
  if (!reviewed) return;
  const rows = reviewed;
  $("save-batch").disabled = true;
  invalidateReview();
  try {
    const data = await request("/api/admin/expenses", "POST", {expenses: rows});
    $("batch").replaceChildren();
    addRow({date: new Date().toLocaleDateString("en-CA")});
    message(`Saved ${data.expenses.length} expenses.`);
    await load();
    if (analysisRequested) analyze().catch(showError);
  } catch (error) {
    showError(new Error(`${error.message}\nIf the request timed out, check existing expenses before retrying to avoid duplicates.`));
  } finally { $("save-batch").disabled = false; }
});
$("parse-csv").addEventListener("click", async () => {
  try {
    const file = $("file").files[0];
    if (!file || file.size > 4 * 1024 * 1024) throw new Error("Choose a CSV file no larger than 4 MB.");
    const text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
    csvData = await request("/csv", "POST", {text, delimiter: $("delimiter").value});
    $("map-fields").replaceChildren();
    for (const field of mappingFields) {
      const label = document.createElement("label");
      label.textContent = field;
      const select = document.createElement("select");
      select.dataset.field = field;
      select.add(new Option("(not mapped)", ""));
      csvData.headers.forEach((header, i) => select.add(new Option(`${header} (column ${i + 1})`, String(i))));
      const match = csvData.headers.findIndex(header => header.trim().toLowerCase() === field);
      if (match >= 0) select.value = String(match);
      label.append(select);
      $("map-fields").append(label);
    }
    $("mapping").hidden = false;
    message(`Read ${csvData.rows.length} CSV rows. Map the columns.`);
  } catch (error) { csvData = null; $("mapping").hidden = true; showError(error); }
});
$("map-csv").addEventListener("click", () => {
  if (!csvData) return;
  const mapping = Object.fromEntries(Array.from($("map-fields").querySelectorAll("select"), el => [el.dataset.field, el.value]));
  if (mapping.date === "" || mapping.amount === "") return message("Map both date and amount.");
  if (mapping.currency === "" && csvData.headers.some(header => header.trim().toLowerCase() === "currency")) {
    return message("Map the currency column to check for non-EUR amounts.");
  }
  const mappedRows = [];
  for (const [index, row] of csvData.rows.entries()) {
    const values = Object.fromEntries(mappingFields.map(field => [field, mapping[field] === "" ? "" : row[Number(mapping[field])]]));
    if (values.currency.trim() && values.currency.trim().toUpperCase() !== "EUR") {
      return message(`Row ${index + 1}: only EUR amounts are supported in the admin panel.`);
    }
    values.tags = parseTags(values.tags);
    if ($("date-format").value !== "iso") {
      const parts = values.date.trim().match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
      if (!parts) return message(`Row ${index + 1}: date does not match the selected format.`);
      const day = $("date-format").value === "dmy" ? parts[1] : parts[2];
      const month = $("date-format").value === "dmy" ? parts[2] : parts[1];
      values.date = `${parts[3]}-${month.padStart(2, "0")}-${day.padStart(2, "0")}`;
    }
    if ($("invert").checked && values.amount.trim()) {
      const amount = values.amount.trim();
      values.amount = amount.startsWith("-") ? amount.slice(1).trim() : `-${amount.replace(/^\+/, "")}`;
    }
    mappedRows.push(values);
  }
  if ($("batch").rows.length && !confirm("Replace the current batch?")) return;
  $("batch").replaceChildren();
  for (const values of mappedRows) addRow(values);
  message(`Loaded ${csvData.rows.length} rows. Edit them and validate before saving.`);
});

for (const name of [...fields, ""]) {
  const th = document.createElement("th");
  th.textContent = name;
  $("batch-head").append(th);
}
$("period").value = new Date().toLocaleDateString("en-CA").slice(0, 7);
$("analysis-period").value = $("period").value;
$("balance-year").value = new Date().getFullYear();
addRow({date: new Date().toLocaleDateString("en-CA")});
const path = window.location.pathname;
for (const [pagePath, id] of [["/", "overview-page"], ["/analysis", "analysis-page"], ["/expenses", "expenses-page"]]) {
  $(id).hidden = path !== pagePath;
  if (path === pagePath) document.querySelector(`[data-page="${pagePath}"]`).setAttribute("aria-current", "page");
}
request("/api/admin/accounts").then(data => {
  $("connection").textContent = `Connected to D1. Default currency: ${data.currency}; timezone: ${data.timezone}.`;
  for (const account of data.accounts) $("accounts").append(new Option(account, account));
  if (path === "/") return Promise.all([loadBalances(), loadHistory()]);
  if (path === "/analysis") return analyze();
  if (path === "/expenses") return load();
}).catch(showError);
