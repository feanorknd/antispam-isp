/* Todas las URLs son relativas: funciona en /dashboard/ y en /spam-status/. */
"use strict";
const $ = id => document.getElementById(id);
const number = v => new Intl.NumberFormat("es").format(v || 0);
const date = v => new Date(v * 1000).toLocaleString("es", {dateStyle: "short", timeStyle: "short"});
const chosen = new Map();
let overviewAbort, usersAbort, chartEvents, searchTimer, data, offset = 0, userOffset = 0;
let rejectionsAbort, eventsAbort, overviewParams, rejectionsOffset = 0;
let eventsOffset = 0, eventsLimit = 25, eventsTotal = 0, eventsUser = "", eventsAccount = "";
const kinds = {blocked: "Bloqueo de cuenta", unblocked: "Desbloqueo", held: "Retención", hold_ended: "Fin de retención", rejected: "Rechazo"};
const actions = {
  "block-user": ["Bloquear cuenta", "Impide nuevos envíos externos por SMTP autenticado. Para una cuenta local, suspende nuevos envíos por sendmail/postdrop, también los locales."],
  "unblock": ["Desbloquear cuenta", "Retira el bloqueo. Mantiene la alerta y los mensajes retenidos."],
  "ack": ["Cerrar alerta", "Da la alerta por revisada y evita volver a abrirla por las mismas evidencias. Mantiene el bloqueo y las retenciones."],
  "release-held": ["Liberar retenidos", "Devuelve a la cola los mensajes retenidos de la cuenta y desactiva nuevas retenciones para este incidente. Mantiene el bloqueo y la alerta. La liberación no confirma la entrega."],
  "resolve-user": ["Resolver como falso positivo", "Cancela las acciones pendientes del incidente, libera las retenciones, cierra la alerta y retira el bloqueo."],
  "delete-held": ["Eliminar retenidos", "Borra de forma irreversible los mensajes verificados en HOLD de esta cuenta y desactiva nuevas retenciones para este incidente. Mantiene el bloqueo y la alerta."],
  "purge-user-queue": ["Purgar salida externa", "Borra de forma irreversible el correo externo pendiente verificado de la cuenta en las colas activa, diferida y HOLD. Conserva los mensajes con destinatarios locales pendientes. No cambia el bloqueo ni la alerta."],
};
let actionPending = false;
const openHeld = new Set();

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
async function request(endpoint, params, signal) {
  const response = await fetch("api/" + endpoint + "?" + params.toString(), {signal, cache: "no-store", credentials: "same-origin"});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "No se pudo consultar el histórico");
  return result;
}
function params() {
  const p = new URLSearchParams();
  let start, end;
  if ($("period").value === "custom") {
    start = new Date($("from").value).getTime() / 1000;
    end = new Date($("to").value).getTime() / 1000;
    if (!Number.isFinite(start) || !Number.isFinite(end)) throw new Error("Indique las fechas del periodo personalizado");
  } else {
    end = Math.ceil(Date.now() / 60000) * 60;
    start = end - Number($("period").value);
    // Evitar pedir más de 60 días por el redondeo del minuto actual.
    start = Math.max(start, Math.floor(Date.now() / 60000) * 60 - 5184000);
  }
  p.set("from", start); p.set("to", end);
  for (const key of ["bucket", "origin", "destination", "ignored"]) p.set(key, $(key).value);
  for (const account of chosen.keys()) p.append("user", account);
  p.set("offset", offset);
  return eventParams(p, eventsOffset);
}
function eventParams(query, pageOffset) {
  query.set("event_offset", pageOffset);
  query.set("event_limit", eventsLimit);
  query.set("event_user", eventsUser);
  query.set("event_account", eventsAccount);
  return query;
}
function error(message) { $("error").textContent = message; $("error").hidden = !message; }
async function load(reset = false) {
  if (reset) {
    offset = 0;
    rejectionsOffset = 0;
    eventsOffset = 0;
  }
  if (overviewAbort) overviewAbort.abort();
  if (rejectionsAbort) rejectionsAbort.abort();
  if (eventsAbort) eventsAbort.abort();
  $("rejections-previous").disabled = true;
  $("rejections-next").disabled = true;
  eventNavigation(true);
  const controller = new AbortController();
  overviewAbort = controller;
  $("refresh").disabled = true;
  try {
    const query = params();
    const result = await request("overview", query, controller.signal);
    if (controller.signal.aborted) return;
    data = result;
    overviewParams = query;
    error(""); render(result);
    loadRejections(rejectionsOffset);
  } catch (e) {
    if (e.name !== "AbortError") { error(e.message); $("notice").textContent = "No se ha actualizado el panel. Las cifras anteriores, si existen, conservan sus filtros anteriores."; }
  } finally { if (overviewAbort === controller) $("refresh").disabled = false; }
}
async function loadRejections(pageOffset) {
  if (!overviewParams) return;
  if (rejectionsAbort) rejectionsAbort.abort();
  const controller = new AbortController();
  rejectionsAbort = controller;
  const previous = $("rejections-previous"), next = $("rejections-next"), status = $("rejections-status");
  previous.disabled = next.disabled = true;
  status.hidden = false;
  status.textContent = "Cargando resumen de rechazos…";
  const query = new URLSearchParams(overviewParams);
  query.set("offset", pageOffset);
  try {
    const result = await request("rejection-summary", query, controller.signal);
    if (controller.signal.aborted) return;
    if (result.offset && !result.rows.length) {
      loadRejections(0);
      return;
    }
    rejectionsOffset = result.offset;
    rejectionTable(result.rows);
    previous.disabled = result.offset === 0;
    next.disabled = !result.has_more;
    status.hidden = true;
  } catch (e) {
    if (e.name !== "AbortError" && !controller.signal.aborted) {
      $("rejections").replaceChildren();
      status.textContent = e.message;
      previous.disabled = pageOffset === 0;
    }
  }
}
async function loadEvents(pageOffset) {
  if (!overviewParams) return;
  if (eventsAbort) eventsAbort.abort();
  const controller = new AbortController();
  eventsAbort = controller;
  eventNavigation(true);
  const status = $("events-status");
  status.hidden = false;
  status.textContent = "Cargando detalle de eventos…";
  const query = eventParams(new URLSearchParams(overviewParams), pageOffset);
  try {
    const result = await request("events", query, controller.signal);
    if (!controller.signal.aborted) renderEventPage(result);
  } catch (e) {
    if (e.name !== "AbortError" && !controller.signal.aborted) {
      status.textContent = e.message;
      eventNavigation();
    }
  }
}
function selections() {
  $("selected-count").textContent = chosen.size ? "· " + chosen.size + " seleccionado(s)" : "· Todos";
  $("selected-users").replaceChildren();
  for (const [account, label] of chosen) {
    const chip = node("button", label + " ×"); chip.type = "button";
    chip.addEventListener("click", () => { chosen.delete(account); syncOptions(); selections(); load(true); });
    $("selected-users").append(chip);
  }
}
function syncOptions() { for (const option of $("users").options) option.selected = chosen.has(option.value); }
async function users(more = false) {
  if (usersAbort) usersAbort.abort();
  usersAbort = new AbortController();
  if (!more) userOffset = 0;
  try {
    const result = await request("users", new URLSearchParams({search: $("user-search").value, offset: userOffset}), usersAbort.signal);
    if (!more) $("users").replaceChildren();
    for (const user of result.users) {
      const label = user.label + (user.ignored ? " · ignorada" : "");
      const option = node("option", label); option.value = user.account; option.selected = chosen.has(user.account);
      $("users").append(option);
    }
    userOffset += result.users.length;
    $("more-users").hidden = !result.has_more;
  } catch (e) { if (e.name !== "AbortError") error(e.message); }
}
function render(result) {
  const h = result.history, w = result.worker;
  const status = ["Datos analizados hasta " + (h.analysed_until ? date(h.analysed_until) : "pendiente")];
  if (!w.ok || Date.now() / 1000 - (w.heartbeat || 0) > 90) status.push("trabajador estadístico no disponible o atrasado");
  if (h.analysed_until && Date.now() / 1000 - h.analysed_until > 180) status.push("hay retraso en los datos");
  if (h.started_at && result.from < h.started_at) status.push("el intervalo comienza antes de la activación del histórico");
  if (h.dropped || h.loss_detected_at) status.push("hay pérdida de cobertura registrada");
  if (h.restored_at) status.push("histórico restaurado de una copia; revise su cobertura");
  if (h.coverage && h.coverage.length) status.push("cobertura: " + h.coverage.join("; "));
  if (result.incomplete_messages) status.push(number(result.incomplete_messages) + " mensajes con destinatarios incompletos");
  $("notice").textContent = status.join(" · ");
  $("range-label").textContent = date(result.from) + " — " + date(result.to) + " · " + ({minute: "minutos", hour: "horas", day: "días"}[result.bucket]);
  const totals = result.totals;
  const active = kind => result.active.find(r => r.kind === kind)?.n || 0;
  const cards = [["Mensajes aceptados", totals.messages], ["Destinatarios aceptados", totals.recipients],
    ["Diferidos (cohorte)", totals.deferred], ["Intentos rechazados", totals.rejected],
    ["Nuevas retenciones", totals.held], ["Cuentas bloqueadas ahora", active("blocked")]];
  $("cards").replaceChildren();
  for (const [title, amount] of cards) { const card = node("div", undefined, "card"); card.append(node("span", title), node("strong", number(amount))); $("cards").append(card); }
  chart(result);
  table(result.table);
  problemTable(result.problems);
  if (eventParams(new URLSearchParams(overviewParams), eventsOffset).toString() === overviewParams.toString()) renderEventPage(result);
  else loadEvents(eventsOffset);
  $("previous").disabled = result.offset === 0;
  $("next").disabled = !result.has_more;
}
function renderEventPage(result) {
  eventsOffset = result.events_offset;
  eventsTotal = result.events_total;
  const rejected = result.events_rejected;
  const total = `${number(rejected)} ${rejected === 1 ? "email rechazado" : "emails rechazados"}`;
  $("events-total").textContent = rejected === eventsTotal ? total : `${total} · ${number(eventsTotal)} eventos en total`;
  const pages = Math.ceil(eventsTotal / eventsLimit);
  const page = pages ? Math.floor(eventsOffset / eventsLimit) + 1 : 0;
  $("events-page").textContent = `Página ${number(page)} de ${number(pages)}`;
  eventTable(result.events);
  $("events-status").hidden = true;
  eventNavigation();
}
function eventNavigation(disabled = false) {
  $("events-first").disabled = $("events-previous").disabled = disabled || eventsOffset === 0;
  $("events-last").disabled = $("events-next").disabled = disabled || eventsOffset + eventsLimit >= eventsTotal;
}
function resetEventPage() {
  eventsOffset = eventsTotal = 0;
  $("events-total").textContent = $("events-page").textContent = "";
  $("events").replaceChildren();
  loadEvents(0);
}
function filterEvents(value, account = "") {
  eventsUser = value.trim();
  eventsAccount = account;
  $("events-user").value = eventsUser;
  resetEventPage();
}
function accountFilterButton(row) {
  const button = node("button", row.label);
  button.type = "button";
  button.addEventListener("click", () => { chosen.clear(); chosen.set(row.account, row.label); selections(); syncOptions(); load(true); });
  return button;
}
function table(rows) {
  const container = $("activity");
  container.replaceChildren();
  if (!rows.length) { container.append(node("p", "Sin actividad en esta página para los filtros seleccionados.", "empty")); return; }
  const groupedDestinations = $("destination").value !== "unknown";
  const groups = groupedDestinations ? [["remote", "Destinos remotos"], ["local", "Destinos locales"]] : [["unknown", null]];
  const headerRows = groupedDestinations ? 2 : 1;
  const table = node("table"), header = node("tr"), subhead = node("tr");
  function heading(text, scope, rows, columns) {
    const th = node("th", text); th.scope = scope; th.rowSpan = rows; th.colSpan = columns;
    return th;
  }
  for (const label of ["Usuario", "Origen"]) header.append(heading(label, "col", headerRows, 1));
  const identityColumns = node("colgroup"); identityColumns.span = 2;
  table.append(identityColumns, ...groups.map(() => {
    const group = node("colgroup"); group.span = 3; return group;
  }), node("colgroup"), node("colgroup"));
  for (const [, title] of groups) {
    if (title) header.append(heading(title, "colgroup", 1, 3));
    for (const label of ["Mensajes", "Destinatarios", "Estados"]) {
      (title ? subhead : header).append(heading(label, "col", 1, 1));
    }
  }
  for (const label of ["Retenidos ahora", "Rechazos"]) header.append(heading(label, "col", headerRows, 1));
  const thead = node("thead"); thead.append(header);
  if (groupedDestinations) thead.append(subhead);
  table.append(thead);
  const body = node("tbody");
  for (const row of rows) {
    const tr = node("tr"), cell = node("td"), button = accountFilterButton(row);
    cell.append(button); if (row.ignored) cell.append(node("span", "ignorada", "badge"));
    if (row.blocked || row.alert) {
      button.classList.add("account-problem");
      button.title = [row.blocked && "Bloqueada", row.alert && "Alerta abierta"].filter(Boolean).join(" · ");
      button.setAttribute("aria-label", row.label + " · " + button.title);
    }
    tr.append(cell, node("td", row.origin === "smtp" ? "SMTP" : "sendmail"));
    for (const [key] of groups) {
      const {messages = 0, recipients = 0, sent = 0, deferred = 0, bounced = 0} = row.destinations?.[key] || {};
      const pending = Math.max(0, recipients - sent - deferred - bounced);
      const values = node("span", undefined, "delivery-counts");
      for (const [i, [name, value]] of Object.entries({sent, deferred, bounced, pending}).entries()) {
        if (i) values.append(" | ");
        values.append(node("span", number(value), name));
      }
      const states = node("td", undefined, "number"); states.append(values);
      tr.append(node("td", number(messages), "number"), node("td", number(recipients), "number"), states);
    }
    const rejects = node("td", undefined, "number");
    rejects.append(node("span", number(row.rejected), "activity-reject-count"));
    tr.append(node("td", number(row.held), row.held ? "number rejected held-count" : "number"), rejects);
    body.append(tr);
  }
  table.append(body); container.append(table);
}
function rejectionTable(rows) {
  const container = $("rejections");
  container.replaceChildren();
  if (!rows.length) {
    container.append(node("p", "Sin rechazos para los filtros seleccionados.", "empty"));
    return;
  }
  const table = node("table"), thead = node("thead"), header = node("tr"), body = node("tbody");
  for (const label of ["Usuario o email", "Rechazos", "Asuntos distintos", "Destinatarios distintos", "Países distintos", "Emails entregados"]) {
    const th = node("th", label);
    th.scope = "col";
    header.append(th);
  }
  thead.append(header);
  for (const row of rows) {
    const tr = node("tr"), account = node("td"), button = node("button", row.label);
    button.type = "button";
    button.addEventListener("click", () => filterEvents(row.label, row.account));
    account.append(button);
    if (row.ignored) account.append(node("span", "ignorada", "badge"));
    tr.append(account);
    for (const key of ["rejected", "subjects", "recipients", "countries", "delivered"]) {
      tr.append(node("td", number(row[key]), "number"));
    }
    body.append(tr);
  }
  table.append(thead, body);
  container.append(table);
}
function eventTable(rows) {
  $("events").replaceChildren();
  if (!rows.length) { $("events").append(node("p", "Sin incidencias observadas en el periodo.", "empty")); return; }
  const table = node("table"), head = node("tr");
  for (const label of ["Fecha", "Usuario", "Evento", "ID de cola", "Detalle"]) head.append(node("th", label));
  const thead = node("thead"); thead.append(head); table.append(thead); const body = node("tbody");
  for (const row of rows) {
    const tr = node("tr"), detail = node("td", undefined, "detail");
    if (row.rejection) {
      const {reason, sender, recipient, subject, ip, country} = row.rejection;
      const fields = [["Motivo", reason], ["Remitente", mailAddress(sender)],
        ["Destinatario", mailAddress(recipient)], ["Asunto", subject ?? "<not logged>"]];
      if (ip) fields.push(["IP", country ? `${ip} (${country})` : ip]);
      for (const [label, value] of fields) {
        const field = node("div"); field.append(node("strong", label + ": "), value || "—"); detail.append(field);
      }
      detail.title = row.detail;
    } else detail.textContent = row.detail || "—";
    tr.append(node("td", date(row.at)), node("td", row.label), node("td", kinds[row.kind] || row.kind, row.kind === "rejected" ? "rejected" : "held"), node("td", row.qid || "—"), detail);
    body.append(tr);
  }
  table.append(body); $("events").append(table);
}
function mailAddress(value) { return value === "" ? "<>" : value || "—"; }

function problemTable(rows) {
  const container = $("problems");
  container.replaceChildren();
  if (!rows?.length) {
    container.append(node("p", rows ? "No hay alertas abiertas, bloqueos ni mensajes retenidos." : "Estado operativo no disponible.", "empty"));
    return;
  }
  const table = node("table"), headings = ["Cuenta", "Origen", "Estado", "Motivo", "Apertura", "Retenidos ahora", "Acciones"];
  const head = table.createTHead().insertRow(), body = table.createTBody();
  for (const title of headings) { const th = node("th", title); th.scope = "col"; head.append(th); }
  for (const row of rows) {
    const tr = body.insertRow(), incident = row.incident;
    const state = [row.blocked && "Bloqueada", incident && "Alerta abierta", row.held && "Correo retenido"].filter(Boolean);
    let reason = "—";
    if (incident?.reason === "external_rejections") {
      reason = `Rechazos externos: ${number(incident.peak)} (umbral ${number(incident.base_maximum / 2)} en ${number(incident.period)} s)`;
    } else if (incident?.reason === "manual") reason = "Bloqueo manual";
    else if (incident) reason = `Destinatarios externos: ${number(incident.peak)} / ${number(incident.maximum)} en ${number(incident.period)} s`;
    tr.append(node("td", row.label), node("td", row.origin === "smtp" ? "SMTP" : "sendmail"),
      node("td", state.join(" · "), "rejected"), node("td", reason), node("td", incident ? date(incident.opened) : "—"));
    const heldCell = node("td", number(row.held), row.held ? "rejected held-count" : "");
    const controls = node("td"), list = node("div", undefined, "action-list");
    tr.append(heldCell, controls);
    if (row.held) {
      const detailsRow = body.insertRow(), details = detailsRow.insertCell();
      details.colSpan = headings.length; detailsRow.hidden = true;
      const button = node("button", "Ver retenidos"); button.type = "button"; button.setAttribute("aria-expanded", "false");
      button.addEventListener("click", () => showHeld(row, detailsRow, details, button, detailsRow.hidden));
      list.append(button);
      if (openHeld.has(row.account)) showHeld(row, detailsRow, details, button, true);
    } else openHeld.delete(row.account);
    for (const action of Object.keys(actions).filter(key => row.actions.includes(key))) {
      const button = node("button", actions[action][0]); button.type = "button"; button.disabled = actionPending;
      button.dataset.action = action;
      if (["delete-held", "purge-user-queue"].includes(action)) button.classList.add("rejected");
      button.addEventListener("click", () => performAction(row, action));
      list.append(button);
    }
    controls.append(list.childElementCount ? list : "—");
  }
  container.append(table);
}

async function showHeld(row, detailsRow, cell, button, expanded) {
  detailsRow.hidden = !expanded;
  button.textContent = expanded ? "Ocultar retenidos" : "Ver retenidos";
  button.setAttribute("aria-expanded", String(expanded));
  if (!expanded) { openHeld.delete(row.account); return; }
  openHeld.add(row.account);
  cell.textContent = "Consultando mensajes retenidos…";
  try {
    const {held} = await request("held", new URLSearchParams({account: row.account}));
    if (!held.length) { cell.textContent = "Ya no hay mensajes retenidos para esta cuenta."; return; }
    const table = node("table"), head = table.createTHead().insertRow(), body = table.createTBody();
    table.append(node("caption", "Mensajes retenidos de " + row.label));
    for (const label of ["Retenido desde", "ID de cola", "Remitente", "Destinatarios", "Asunto"]) {
      const th = node("th", label); th.scope = "col"; head.append(th);
    }
    for (const msg of held) body.insertRow().append(node("td", date(msg.at)), node("td", msg.qid),
      node("td", mailAddress(msg.sender)), node("td", msg.recipients.join(", ") || "—", "detail"),
      node("td", msg.subject ?? "<not logged>", "detail"));
    cell.replaceChildren(table);
  } catch (e) { cell.textContent = e.message; }
}

async function performAction(row, action) {
  const [label, effect] = actions[action];
  if (actionPending || !window.confirm(`${label} · ${row.account}\n\n${effect}\n\n¿Confirmas la acción?`)) return;
  actionPending = true;
  for (const button of $("problems").querySelectorAll(".action-list button[data-action]")) button.disabled = true;
  const notice = $("action-result");
  notice.hidden = false; notice.className = ""; notice.textContent = `Ejecutando «${label}» para ${row.account}…`;
  try {
    const response = await fetch("api/action", {method: "POST", credentials: "same-origin", cache: "no-store",
      headers: {"Content-Type": "application/json", "X-Outbound-Spam-Confirm": "yes"},
      body: JSON.stringify({account: row.account, action, revision: row.revision})});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "No se pudo completar la acción");
    notice.textContent = row.account + " · " + result.message;
  } catch (e) {
    notice.className = "error"; notice.textContent = `${row.account} · ${e.message}`;
  } finally {
    actionPending = false;
    if (data) problemTable(data.problems);
    await load();
  }
}
function svg(tag, attrs, text) {
  const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, val] of Object.entries(attrs)) element.setAttribute(key, val);
  if (text !== undefined) element.textContent = text;
  return element;
}
function chart(result) {
  if (chartEvents) chartEvents.abort();
  chartEvents = new AbortController();
  const root = $("chart"); root.replaceChildren();
  const detail = $("chart-detail"), tooltip = $("chart-tooltip");
  tooltip.hidden = true;
  const step = result.step, start = Math.floor(result.from / step) * step;
  const count = Math.ceil((result.to - start) / step);
  const series = Object.fromEntries(["remote", "local", "unknown", "rejected", "held"].map(k => [k, Array(count).fill(0)]));
  if ($("metric").value !== "deliveries") {
    for (const row of result.graph) { const i = Math.floor((row.at - start) / step); if (series[row.destination] && i >= 0 && i < count) series[row.destination][i] += row[$("metric").value]; }
  }
  for (const row of result.event_graph) {
    const key = row.kind === "sent" ? ($("metric").value === "deliveries" ? row.destination : null) : row.kind;
    const i = Math.floor((row.at - start) / step);
    if (series[key] && i >= 0 && i < count) series[key][i] += row.n;
  }
  // Los contadores son enteros: elegir intervalos enteros antes de dibujar,
  // en lugar de redondear etiquetas fraccionarias que acabarían repitiéndose.
  const peak = Math.max(1, ...Object.values(series).flat());
  const magnitude = 10 ** Math.floor(Math.log10(Math.max(1, peak / 4)));
  const tick = [1, 2, 5, 10].map(n => n * magnitude).find(n => n >= peak / 4);
  const intervals = Math.ceil(peak / tick), max = intervals * tick;
  const left = 65, top = 20, width = 1000, height = 250;
  const x = time => left + (time - result.from) * width / (result.to - result.from);
  const y = n => top + height - n * height / max;
  const bounds = i => [Math.max(result.from, start + i * step), Math.min(result.to, start + (i + 1) * step)];
  for (let i = 0; i <= intervals; i++) {
    const val = tick * i, py = y(val);
    root.append(svg("line", {x1: left, y1: py, x2: left + width, y2: py, class: "grid"}), svg("text", {x: left - 8, y: py + 4, "text-anchor": "end"}, number(val)));
  }
  for (let i = 0; i < Math.min(6, count); i++) {
    const index = Math.floor(i * (count - 1) / Math.max(1, Math.min(6, count) - 1));
    const [from, to] = bounds(index);
    root.append(svg("text", {x: x((from + to) / 2), y: 298, "text-anchor": "middle"}, date(from)));
  }
  for (const [key, values] of Object.entries(series)) {
    const className = "series " + key;
    if (count === 1) {
      root.append(svg("circle", {cx: x((result.from + result.to) / 2), cy: y(values[0]), r: 3, class: className}));
      continue;
    }
    const path = values.map((value, i) => {
      const [from, to] = bounds(i);
      const command = i === 0 ? "M" : "L";
      return `${command}${x((from + to) / 2).toFixed(2)},${y(value).toFixed(2)}`;
    }).join(" ");
    root.append(svg("path", {d: path, class: className}));
  }
  for (const event of result.markers || []) {
    const marker = svg("text", {x: x(event.at), y: 16, class: "marker " + event.kind}, event.kind === "blocked" ? "▼" : "▲");
    marker.append(svg("title", {}, date(event.at) + " · " + kinds[event.kind] + " · " + event.label)); root.append(marker);
  }
  const labels = {remote: "Remotos", local: "Locales", unknown: "Sin clasificar", rejected: "Rechazados", held: "Retenidos"};
  const summary = read => Object.entries(labels).map(([key, label]) => label + ": " + number(read(series[key])));
  const total = "Total del periodo · " + summary(values => values.reduce((sum, value) => sum + value, 0)).join(" · ");
  const selection = svg("rect", {y: top, height, width: 0, class: "chart-selection"});
  const overlay = svg("rect", {x: left, y: top, width, height, fill: "transparent", class: "chart-overlay",
    "aria-label": "Arrastre para seleccionar un periodo"});
  let drag;
  function localPoint(event) {
    const point = root.createSVGPoint(); point.x = event.clientX; point.y = event.clientY;
    return point.matrixTransform(root.getScreenCTM().inverse());
  }
  const plotX = point => Math.max(left, Math.min(left + width, point.x));
  const timeAt = px => result.from + (px - left) / width * (result.to - result.from);
  function resetHover() { detail.textContent = total; tooltip.hidden = true; }
  function hover(event, point) {
    if (point.x < left || point.x > left + width || point.y < top || point.y > top + height) {
      resetHover(); return;
    }
    const i = Math.min(count - 1, Math.floor((timeAt(point.x) - start) / step));
    const title = date(bounds(i)[0]), values = summary(items => items[i]);
    detail.textContent = title + " · " + values.join(" · ");
    if (event.pointerType === "touch") return;
    tooltip.replaceChildren(node("strong", title), ...values.map(value => node("div", value)));
    tooltip.hidden = false;
    const plotEdge = Math.min(overlay.getBoundingClientRect().right, root.parentElement.getBoundingClientRect().right, innerWidth);
    const box = tooltip.getBoundingClientRect(), gap = 12;
    const px = event.clientX + gap + box.width > plotEdge ? event.clientX - gap - box.width : event.clientX + gap;
    tooltip.style.left = `${Math.max(4, Math.min(innerWidth - box.width - 4, px))}px`;
    tooltip.style.top = `${Math.max(4, Math.min(innerHeight - box.height - 4, event.clientY + gap))}px`;
  }
  function cancelDrag() {
    drag = undefined;
    selection.setAttribute("width", "0");
    resetHover();
  }
  resetHover();
  overlay.addEventListener("pointerdown", event => {
    if (event.button !== 0 || !event.isPrimary || drag) return;
    drag = {id: event.pointerId, x: plotX(localPoint(event)), clientX: event.clientX};
    overlay.setPointerCapture(event.pointerId);
  });
  overlay.addEventListener("pointermove", event => {
    if (!event.isPrimary) return;
    const point = localPoint(event);
    if (drag?.id === event.pointerId) {
      const px = plotX(point);
      selection.setAttribute("x", Math.min(drag.x, px));
      selection.setAttribute("width", Math.abs(px - drag.x));
    }
    hover(event, point);
  });
  overlay.addEventListener("pointerup", event => {
    if (drag?.id !== event.pointerId) return;
    const point = localPoint(event), px = plotX(point), initial = drag;
    cancelDrag();
    if (Math.abs(event.clientX - initial.clientX) < 4 || initial.x === px) {
      if (event.pointerType !== "touch") hover(event, point);
      return;
    }
    const from = Math.max(result.from, Math.floor(timeAt(Math.min(initial.x, px)) / 60) * 60);
    const to = Math.min(result.to, Math.ceil(timeAt(Math.max(initial.x, px)) / 60) * 60);
    if (to <= from) return;
    $("period").value = "custom"; $("custom-range").hidden = false;
    $("from").value = localInput(from); $("to").value = localInput(to); load(true);
  });
  overlay.addEventListener("pointercancel", cancelDrag);
  overlay.addEventListener("lostpointercapture", () => { if (drag) cancelDrag(); });
  overlay.addEventListener("pointerleave", resetHover);
  overlay.addEventListener("blur", resetHover);
  window.addEventListener("blur", cancelDrag, {signal: chartEvents.signal});
  root.append(selection, overlay);
}
function localInput(seconds) { const d = new Date(seconds * 1000); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); }
$("timezone").textContent = "Horas: " + Intl.DateTimeFormat().resolvedOptions().timeZone + "; tramos alineados en UTC";
for (const [label, explanation] of Object.values(actions)) $("actions-help").append(node("dt", label), node("dd", explanation));
$("from").value = localInput(Date.now() / 1000 - 86400); $("to").value = localInput(Date.now() / 1000);
for (const id of ["bucket", "origin", "destination", "ignored"]) $(id).addEventListener("change", () => load(true));
$("period").addEventListener("change", () => { $("custom-range").hidden = $("period").value !== "custom"; if ($("period").value !== "custom") load(true); });
$("metric").addEventListener("change", () => { if (data) chart(data); });
$("users").addEventListener("change", () => { for (const option of $("users").options) { if (option.selected) chosen.set(option.value, option.textContent); else chosen.delete(option.value); } selections(); load(true); });
$("user-search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => users(), 250); });
$("clear-users").addEventListener("click", () => { chosen.clear(); syncOptions(); selections(); load(true); });
$("more-users").addEventListener("click", () => users(true));
$("refresh").addEventListener("click", () => { load(); users(); });
$("apply").addEventListener("click", () => load(true));
$("previous").addEventListener("click", () => { offset = Math.max(0, offset - 100); load(); });
$("next").addEventListener("click", () => { offset += 100; load(); });
$("rejections-previous").addEventListener("click", () => loadRejections(Math.max(0, rejectionsOffset - 100)));
$("rejections-next").addEventListener("click", () => loadRejections(rejectionsOffset + 100));
$("events-first").addEventListener("click", () => loadEvents(0));
$("events-previous").addEventListener("click", () => loadEvents(Math.max(0, eventsOffset - eventsLimit)));
$("events-next").addEventListener("click", () => loadEvents(eventsOffset + eventsLimit));
$("events-last").addEventListener("click", () => loadEvents((Math.ceil(eventsTotal / eventsLimit) - 1) * eventsLimit));
$("events-limit").addEventListener("change", () => { eventsLimit = Number($("events-limit").value); resetEventPage(); });
$("events-filter").addEventListener("submit", event => { event.preventDefault(); filterEvents($("events-user").value); });
$("events-clear").addEventListener("click", () => filterEvents(""));
setInterval(() => { if (!document.hidden && $("period").value !== "custom") { load(); if (!$ ("user-search").value) users(); } }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && $("period").value !== "custom") load(); });
users(); load();
