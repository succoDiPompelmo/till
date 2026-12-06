"use strict";

const fields = ["date", "amount", "currency", "description", "merchant", "category", "tags", "account", "card"];
const $ = id => document.getElementById(id);
let csvData = null;
let reviewed = null;
let offset = 0;
let current = [];
let batchVersion = 0;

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
  return `${cents < 0 ? "-" : ""}${Math.floor(absolute / 100)}.${String(absolute % 100).padStart(2, "0")}`;
}
function expenseFields(e) {
  return {date: e.date, amount: money(e.amount_cents), currency: e.currency, description: e.description,
          merchant: e.merchant, category: e.category, tags: e.tags, account: e.account, card: e.card};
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
    for (const field of fields) {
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
  const mappedRows = [];
  for (const [index, row] of csvData.rows.entries()) {
    const values = Object.fromEntries(fields.map(field => [field, mapping[field] === "" ? "" : row[Number(mapping[field])]]));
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
addRow({date: new Date().toLocaleDateString("en-CA")});
request("/api/admin/accounts").then(data => {
  $("connection").textContent = `Connected to D1. Default currency: ${data.currency}; timezone: ${data.timezone}.`;
  for (const account of data.accounts) $("accounts").append(new Option(account, account));
  return load();
}).catch(showError);
