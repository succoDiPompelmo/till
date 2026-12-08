"use strict";

let balanceChartData = null;
let balanceChartYear = "";
let balanceChartDay = "";
const balanceChartSelected = new Set();
const balanceChartKnown = new Set();
const balanceChartColors = ["#20659a", "#b2532d", "#318058", "#985b99", "#976e12", "#297d80", "#a13d57"];
const balanceChartNS = "http://www.w3.org/2000/svg";

function balanceChartKey(row) {
  return JSON.stringify([row.account.toLowerCase(), row.currency]);
}
function balanceChartSvg(name, attributes) {
  const element = document.createElementNS(balanceChartNS, name);
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  return element;
}
function clearBalanceChart() {
  balanceChartData = null;
  document.getElementById("balance-chart-panel").hidden = true;
}
function updateBalanceChart(data, year) {
  balanceChartData = data;
  balanceChartYear = year;
  const pairs = [...data.series, ...data.missing_openings];
  for (const row of pairs) {
    const key = balanceChartKey(row);
    if (!balanceChartKnown.has(key)) balanceChartSelected.add(key);
    balanceChartKnown.add(key);
  }
  document.getElementById("balance-chart-panel").hidden = false;
  balanceChartFilters();
}
function balanceChartFilters() {
  const currency = "EUR";
  const accounts = document.getElementById("balance-chart-accounts");
  accounts.replaceChildren();
  const pairs = new Map([...balanceChartData.series, ...balanceChartData.missing_openings]
    .filter(row => row.currency === currency).map(row => [balanceChartKey(row), row]));
  for (const [key, row] of [...pairs].sort((a, b) => a[1].account.localeCompare(b[1].account))) {
    const label = document.createElement("label");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = balanceChartSelected.has(key);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) balanceChartSelected.add(key);
      else balanceChartSelected.delete(key);
      drawBalanceChart();
    });
    label.append(checkbox, document.createTextNode(row.account));
    accounts.append(label);
  }
  drawBalanceChart();
}
function drawBalanceChart() {
  const currency = "EUR";
  const showTotal = document.getElementById("balance-chart-show-total").checked;
  document.getElementById("balance-chart-total-note").hidden = !showTotal;
  const container = document.getElementById("balance-chart");
  const legend = document.getElementById("balance-chart-legend");
  const info = document.getElementById("balance-chart-info");
  container.replaceChildren();
  legend.replaceChildren();
  info.replaceChildren();
  const pairs = new Map([...balanceChartData.series, ...balanceChartData.missing_openings]
    .filter(row => row.currency === currency && balanceChartSelected.has(balanceChartKey(row)))
    .map(row => [balanceChartKey(row), row]));
  if (!pairs.size) {
    info.textContent = "Select at least one account.";
    return;
  }
  const dates = [];
  const date = new Date(`${balanceChartYear}-01-01T00:00:00Z`);
  while (date.getUTCFullYear() === Number(balanceChartYear)) {
    dates.push(date.toISOString().slice(0, 10));
    date.setUTCDate(date.getUTCDate() + 1);
  }
  const seriesByKey = new Map(balanceChartData.series.map(row => [balanceChartKey(row), row]));
  const lines = [...pairs].sort((a, b) => a[1].account.localeCompare(b[1].account)).map(([key, row], index) => {
    const series = seriesByKey.get(key);
    let balance = series ? series.start_cents : 0;
    const values = dates.map(day => {
      if (series) balance += series.changes[day] || 0;
      return series && day >= series.opened_on ? balance : null;
    });
    return {name: row.account, color: balanceChartColors[index % balanceChartColors.length], values};
  });
  const totals = dates.map((_, index) => {
    const known = lines.map(line => line.values[index]).filter(value => value !== null);
    return {value: known.length ? known.reduce((sum, value) => sum + value, 0) : null,
            partial: known.length !== lines.length};
  });
  const allValues = [...lines.flatMap(line => line.values), ...(showTotal ? totals.map(total => total.value) : [])]
    .filter(value => value !== null);
  if (!allValues.length) {
    info.textContent = "No selected account has a known balance in this year.";
    return;
  }
  let min = allValues.reduce((a, b) => Math.min(a, b));
  let max = allValues.reduce((a, b) => Math.max(a, b));
  if (min === max) {
    const padding = Math.max(Math.abs(min) * 0.05, 100);
    min -= padding;
    max += padding;
  }
  const left = 125, right = 980, top = 15, bottom = 250;
  const x = index => left + index / (dates.length - 1) * (right - left);
  const y = value => bottom - (value - min) / (max - min) * (bottom - top);
  const graph = balanceChartSvg("svg", {viewBox: "0 0 1000 295", preserveAspectRatio: "none",
    role: "slider", tabindex: "0", "aria-label": "Daily balance date",
    "aria-valuemin": "1", "aria-valuemax": String(dates.length)});
  for (let tick = 0; tick <= 4; tick++) {
    const value = min + (max - min) * tick / 4;
    const position = y(value);
    graph.append(balanceChartSvg("line", {x1: left, y1: position, x2: right, y2: position, stroke: "#d8dfe7"}));
    const text = balanceChartSvg("text", {x: left - 8, y: position + 4, "text-anchor": "end", "font-size": "12"});
    text.textContent = money(Math.round(value));
    graph.append(text);
  }
  for (const month of ["01", "04", "07", "10", "12"]) {
    const index = dates.indexOf(`${balanceChartYear}-${month}-01`);
    const text = balanceChartSvg("text", {x: x(index), y: 275, "text-anchor": "middle", "font-size": "12"});
    text.textContent = `${balanceChartYear}-${month}`;
    graph.append(text);
  }
  function path(values, color, width, dashed = false) {
    let d = "";
    for (let i = 0; i < values.length; i++) {
      if (values[i] !== null && (i === 0 || values[i - 1] === null) && (i === values.length - 1 || values[i + 1] === null)) {
        graph.append(balanceChartSvg("circle", {cx: x(i), cy: y(values[i]), r: 3, fill: color}));
      }
    }
    for (let i = 1; i < values.length; i++) {
      if (values[i - 1] !== null && values[i] !== null) {
        d += `M${x(i - 1).toFixed(2)},${y(values[i - 1]).toFixed(2)}L${x(i).toFixed(2)},${y(values[i]).toFixed(2)}`;
      }
    }
    if (d) graph.append(balanceChartSvg("path", {d, fill: "none", stroke: color, "stroke-width": width,
      ...(dashed ? {"stroke-dasharray": "6 4"} : {})}));
  }
  for (const line of lines) path(line.values, line.color, 1.6);
  if (showTotal) {
    for (const partial of [false, true]) {
      let d = "";
      for (let i = 1; i < totals.length; i++) {
        const before = totals[i - 1], after = totals[i];
        if (before.value !== null && after.value !== null && (before.partial || after.partial) === partial) {
          d += `M${x(i - 1).toFixed(2)},${y(before.value).toFixed(2)}L${x(i).toFixed(2)},${y(after.value).toFixed(2)}`;
        }
      }
      if (d) graph.append(balanceChartSvg("path", {d, fill: "none", stroke: "#172033", "stroke-width": 3,
        ...(partial ? {"stroke-dasharray": "6 4"} : {})}));
    }
    for (let i = 0; i < totals.length; i++) {
      if (totals[i].value !== null && (i === 0 || totals[i - 1].value === null) &&
          (i === totals.length - 1 || totals[i + 1].value === null)) {
        graph.append(balanceChartSvg("circle", {cx: x(i), cy: y(totals[i].value), r: 4, fill: "#172033"}));
      }
    }
  }
  for (const line of [...(showTotal ? [{name: "Total", color: "#172033"}] : []), ...lines]) {
    const label = document.createElement("span");
    const swatch = balanceChartSvg("svg", {viewBox: "0 0 12 12", width: "12", height: "12", "aria-hidden": "true"});
    swatch.append(balanceChartSvg("rect", {width: "12", height: "12", fill: line.color}));
    label.append(swatch, document.createTextNode(` ${line.name}`));
    legend.append(label);
  }
  const cursor = balanceChartSvg("line", {y1: top, y2: bottom, stroke: "#6b7787", "stroke-dasharray": "3 3"});
  graph.append(cursor);
  const markers = [...(showTotal ? [{color: "#172033", values: totals.map(total => total.value)}] : []), ...lines].map(line => {
    const marker = balanceChartSvg("circle", {r: 4, fill: line.color, stroke: "white", "stroke-width": 1});
    graph.append(marker);
    return {element: marker, values: line.values};
  });
  container.append(graph);
  let index = dates.includes(balanceChartDay) ? dates.indexOf(balanceChartDay) : dates.length - 1;
  function inspect(next) {
    index = Math.max(0, Math.min(dates.length - 1, next));
    balanceChartDay = dates[index];
    cursor.setAttribute("x1", x(index));
    cursor.setAttribute("x2", x(index));
    for (const marker of markers) {
      const value = marker.values[index];
      marker.element.setAttribute("visibility", value === null ? "hidden" : "visible");
      if (value !== null) {
        marker.element.setAttribute("cx", x(index));
        marker.element.setAttribute("cy", y(value));
      }
    }
    const total = totals[index];
    const totalText = total.value === null ? "Unknown" : `${money(total.value)} ${currency}${total.partial ? " (partial)" : ""}`;
    const details = lines.map(line => `${line.name}: ${line.values[index] === null ? "Unknown" : `${money(line.values[index])} ${currency}`}`);
    info.replaceChildren();
    const heading = document.createElement("strong");
    heading.textContent = showTotal ? `${dates[index]} — Total: ${totalText}` : dates[index];
    info.append(heading);
    for (const detail of details) {
      const row = document.createElement("div");
      row.textContent = detail;
      info.append(row);
    }
    graph.setAttribute("aria-valuenow", index + 1);
    graph.setAttribute("aria-valuetext", `${dates[index]}${showTotal ? `, total ${totalText}` : ""}. ${details.join(". ")}`);
  }
  graph.addEventListener("pointermove", event => {
    const rect = graph.getBoundingClientRect();
    const coordinate = (event.clientX - rect.left) / rect.width * 1000;
    inspect(Math.round((coordinate - left) / (right - left) * (dates.length - 1)));
  });
  graph.addEventListener("keydown", event => {
    if (event.key === "ArrowRight" || event.key === "ArrowUp") inspect(index + 1);
    else if (event.key === "ArrowLeft" || event.key === "ArrowDown") inspect(index - 1);
    else if (event.key === "Home") inspect(0);
    else if (event.key === "End") inspect(dates.length - 1);
    else return;
    event.preventDefault();
  });
  inspect(index);
}
document.getElementById("balance-chart-show-total").addEventListener("change", drawBalanceChart);
