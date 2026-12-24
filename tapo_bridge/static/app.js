import {ontapoSettings} from "./ontapo.js";
import {cameraClient} from "./client.js";
import {words} from "./i18n.js";
import {browserApp} from "./pwa.js";

const $ = (selector) => document.querySelector(selector);
const pages = {overview: "◫", cameras: "▣", live: "▷", archive: "◴", control: "⌖", telegram: "↗", history: "◷", cloud: "☁", settings: "⚙", logs: "≡"};
const states = ["pending", "preparing", "ready", "sending", "retry", "sent", "failed", "oversize", "uncertain", "discarded"];
const settingGroups = {
  poll: ["poll_seconds", "settle_seconds", "stable_seconds"],
  retries: ["retry_base", "retry_max", "max_attempts"],
  storage: ["spool_mib", "reserve_mib", "retention_days"],
};
let language = localStorage.getItem("tapo-language") || (navigator.language.startsWith("ru") ? "ru" : "en");
let theme = localStorage.getItem("tapo-theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
let page = "overview";
let authenticated = false;
let renderId = 0;
let filter = "";
let before = "";
let toastTimer;
const t = (key) => words[key]?.[language === "ru" ? 1 : 0] || key;
const html = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const button = (label, action, style = "", extra = "") => `<button class="btn ${style}" type="${action ? "button" : "submit"}" ${action ? `data-action="${action}"` : ""} ${extra}>${html(t(label))}</button>`;
const dateTime = (value) => value ? new Intl.DateTimeFormat(language, {dateStyle: "medium", timeStyle: "short"}).format(new Date(value * 1000)) : "—";
const timeTag = (value) => value ? `<time datetime="${new Date(value * 1000).toISOString()}">${html(dateTime(value))}</time>` : "—";
const number = (value) => new Intl.NumberFormat(language).format(value);
const bytes = (value) => value == null ? "—" : value < 1024 ** 2 ? `${number(Math.round(value / 1024))} KiB` : `${number(Math.round(value / 1024 ** 2 * 10) / 10)} MiB`;
const route = (fields) => ({chat_id: fields.chat_id?.trim() || null, topic_id: fields.topic_id ? Number(fields.topic_id) : null});
const positive = new Set(["connected", "online", "sent", "working", "INFO"]);
const negative = new Set(["offline", "failed", "oversize", "ERROR", "relogin", "restricted", "unsupported"]);
const warning = new Set(["uncertain", "retry", "WARNING", "waiting", "unverified", "unavailable"]);
const badge = (code) => `<span class="badge ${positive.has(code) ? "good" : negative.has(code) ? "bad" : warning.has(code) ? "warn" : ""}">${html(t(code))}</span>`;
const field = (name, value = "", options = {}) => `<label class="field">${html(t(options.label || name))}
  <input name="${name}" type="${options.type || "text"}" value="${html(value)}"
    ${options.required ? "required" : ""} ${options.placeholder ? `placeholder="${html(t(options.placeholder))}"` : ""}
    ${options.autocomplete ? `autocomplete="${options.autocomplete}"` : ""} ${options.attrs || ""}></label>`;
const routeFields = (data) => [
  field("chat_id", data.chat_id, {attrs: 'placeholder="-100…" maxlength="32"'}),
  field("topic_id", data.topic_id, {type: "number", attrs: 'min="1" max="2147483647"'}),
].join("");
const heading = (name, actions = "") => `<div class="heading"><div><h1>${html(t(name))}</h1>
  <p>${html(t(name + "Help"))}</p></div><div class="actions">${actions}</div></div>`;
const section = (name, body, actions = "") => `<section class="panel section"><div class="section-head">
  <h2>${html(t(name))}</h2>${actions}</div>${body}</section>`;
const empty = (key) => `<p class="empty">${html(t(key))}</p>`;
const links = () => `${button(language === "ru" ? "English" : "Русский", "language", "", 'lang="' + (language === "ru" ? "en" : "ru") + '"')}
  ${button(theme === "dark" ? "light" : "dark", "theme")}`;

function toast(key, error = false) {
  const box = $("#toast");
  clearTimeout(toastTimer);
  box.textContent = t(key);
  box.className = error ? "toast error" : "toast";
  box.hidden = false;
  toastTimer = setTimeout(() => { box.hidden = true; }, error ? 7000 : 3500);
}

async function api(path, method = "GET", data) {
  let response;
  try {
    response = await fetch(`/api/${path}`, {
      method,
      headers: {"X-Tapo-Request": "1", ...(data === undefined ? {} : {"Content-Type": "application/json"})},
      body: data === undefined ? undefined : JSON.stringify(data),
      cache: "no-store",
    });
  } catch {
    throw new Error("network");
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401 && path !== "login") {
      authenticated = false;
      showAuth();
    }
    const error = new Error(typeof body.detail === "string" ? body.detail : "loadError");
    error.fields = body.fields || [];
    throw error;
  }
  return body;
}

function applyPreferences() {
  document.documentElement.lang = language;
  document.documentElement.dataset.theme = theme;
}

function showAuth() {
  client.leave();
  client.resetExport();
  renderId++;
  $("#shell").hidden = true;
  const auth = $("#auth");
  auth.hidden = false;
  auth.innerHTML = `<section class="panel"><div class="brand"><span class="mark" aria-hidden="true"></span>Tapo Cloud Bridge</div>
    <div class="actions">${links()}</div><h1>${html(t("admin"))}</h1>
    <form data-form="admin">${field("password", "", {type: "password", required: true, autocomplete: "current-password", attrs: 'maxlength="256"'})}
    <div>${button("signIn", null, "primary")}</div></form></section>`;
  pwa.mount();
}

function chrome() {
  $("#auth").hidden = true;
  $("#shell").hidden = false;
  $("#breadcrumb").textContent = t(page);
  $("#nav").setAttribute("aria-label", t("navigation"));
  $("#nav-toggle").textContent = t("navigation");
  $("#nav").innerHTML = Object.entries(pages).map(([key, icon]) => `<a href="#${key}" ${key === page ? 'aria-current="page"' : ""}>
    <span class="nav-icon" aria-hidden="true">${icon}</span>${html(t(key))}</a>`).join("");
  $("#controls").innerHTML = links() + button("logout", "logout");
  pwa.mount();
}

function toggleMenu(open) {
  $("#nav").dataset.expanded = String(open);
  $("#nav-toggle").setAttribute("aria-expanded", String(open));
}
$("#nav-toggle").addEventListener("click", () => toggleMenu($("#nav").dataset.expanded !== "true"));
$("#nav").addEventListener("click", (event) => {
  if (event.target.closest("a")) toggleMenu(false);
});

function eventList(events) {
  if (!events.length) return empty("emptyEvents");
  return `<ul class="timeline">${events.map((entry) => `<li><span>${html(t(entry.code))}</span>${timeTag(entry.at)}</li>`).join("")}</ul>`;
}

function metric(title, value, icon, extra = "") {
  return `<article class="panel metric"><span class="icon" aria-hidden="true">${icon}</span>
    <span class="metric-label">${html(t(title))}</span><strong>${html(value)}</strong>${extra}</article>`;
}

async function overview() {
  const data = await api("overview");
  const inQueue = ["pending", "preparing", "ready", "sending", "retry"].reduce((sum, state) => sum + (data.queue[state] || 0), 0);
  const attention = ["failed", "oversize", "uncertain"].reduce((sum, state) => sum + (data.queue[state] || 0), 0);
  const problems = attention ? `<a href="#history">${badge("uncertain")} · ${number(attention)}</a>` : "";
  return heading("overview", button("refresh", "refresh")) + `<div class="grid">
    ${metric("system", t(data.worker), "◇")}
    ${metric("cameras", `${number(data.cameras.enabled)} / ${number(data.cameras.total)}`, "▣",
      `<span class="small">${html(t("activeCameras"))}</span>`)}
    ${metric("queue", number(inQueue), "↗", problems)}
    ${metric("sentTotal", number(data.queue.sent || 0), "✓")}
    </div><div class="layout">
      ${section("activity", eventList(data.events), `<a class="btn" href="#logs">${html(t("logs"))}</a>`)}
      <div class="stack">${section("session", `<div class="line"><span>${html(t("cloud"))}</span>${badge(data.cloud)}</div>`,
        `<a class="btn" href="#cloud">${html(t("cloud"))}</a>`)}
      ${section("spool", `<progress class="progress" value="${data.spool_bytes}" max="${data.spool_limit}" aria-label="${html(t("spool"))}"></progress>
        <p class="small">${html(bytes(data.spool_bytes))} / ${html(bytes(data.spool_limit))}</p>`)}
      </div></div>`;
}

function cameraCard(camera, id) {
  const details = `<form data-form="camera" data-id="${id}">
    <label class="check"><input type="checkbox" name="enabled" ${camera.enabled ? "checked" : ""}> ${html(t("activeCameras"))}</label>
    <div class="fields">${field("label", camera.label, {attrs: 'maxlength="100"'})}
    ${field("timezone", camera.timezone, {attrs: 'placeholder="Europe/Moscow" maxlength="80"'})}
    ${routeFields(camera)}</div><p class="hint">${html(t("timezoneHint"))} ${html(t("cameraRoute"))}</p>
    <div>${button("save", null, "primary")}</div></form>`;
  let archive = "";
  if (camera.enabled && camera.present) {
    archive = `<details><summary>${html(t("backfill"))}</summary>${camera.backfill_day
      ? `<div class="line"><span>${html(t("importPosition"))} · ${html(camera.backfill_day)} → ${html(camera.backfill_end)}</span>
        ${button("stopImport", "stop-import", "", `data-id="${id}"`)}</div>`
      : `<form data-form="backfill" data-id="${id}"><p class="hint">${html(t("backfillHelp"))}</p>
        <div class="fields">${field("first", "", {type: "date", required: true})}${field("last", "", {type: "date", required: true})}</div>
        <div>${button("importAction")}</div></form>`}</details>`;
  }
  return `<section class="panel stack"><div class="section-head">
    <div><h2>${html(camera.label || camera.name)}</h2><p class="small">${html(camera.model)} · ${html(t("lastPoll"))} ${timeTag(camera.last_poll)}</p></div>
    ${badge(camera.present ? camera.status : "missing")}</div>
    ${camera.present ? `<div class="actions"><a class="btn" href="#control/${id}">${html(t("control"))}</a>
      <a class="btn" href="#archive/${id}">${html(t("archive"))}</a><a class="btn" href="#live">${html(t("live"))}</a></div>` : ""}
    ${details}${archive}</section>`;
}

async function cameras() {
  const data = await api("cameras");
  return heading("cameras", button("discover", "discover", "primary")) +
    (data.length ? `<div class="stack">${data.map((camera) => cameraCard(camera, Number(camera.id))).join("")}</div>`
      : `<section class="panel">${empty("emptyCameras")}<a class="btn" href="#cloud">${html(t("cloud"))}</a></section>`);
}

async function telegram() {
  const data = await api("telegram");
  return heading("telegram") + section("defaultRoute", `<form data-form="telegram"><div class="fields">
    ${field("token", "", {type: "password", autocomplete: "off", placeholder: data.has_token ? "tokenSaved" : "tokenMissing"})}
    ${routeFields(data)}<label class="field">${html(t("captionLanguage"))}
      <select name="caption_language">
        <option value="ru" ${data.caption_language === "ru" ? "selected" : ""}>Русский</option>
        <option value="en" ${data.caption_language === "en" ? "selected" : ""}>English</option>
      </select></label></div><p class="hint">${html(t("topicHint"))}</p><div class="actions">
    ${button("save", null, "primary")}${button("test", "telegram-test")}
    ${data.has_token ? button("clearToken", "telegram-clear", "danger") : ""}</div></form>`) + await client.telegramApi();
}

async function cloud() {
  const data = await api("cloud");
  const mfa = data.mfa ? section("mfa", `<div class="stack"><p class="hint">${html(t("mfaHint"))}</p>
    <div>${button(data.mfa.sent === null ? "sendCode" : "resendCode", "mfa-send")}</div>
    ${data.mfa.sent === null ? "" : `<form data-form="code">
      ${field("code", "", {required: true, autocomplete: "one-time-code", attrs: 'maxlength="16" inputmode="numeric"'})}
      <div>${button("verify", null, "primary")}</div></form>`}</div>`) : "";
  return heading("cloud") + section("session", `<div class="line">${badge(data.state)}${data.state !== "signed_out"
    ? button("disconnect", "cloud-logout", "danger") : ""}</div>`) + mfa +
    (data.mfa ? "" : section(data.state === "connected" ? "reconnect" : "signIn", `<form data-form="cloud"><div class="fields">
      ${field("email", "", {type: "email", required: true, autocomplete: "username"})}
      ${field("password", "", {label: "cloudPassword", type: "password", required: true, autocomplete: "off"})}
      </div><div>${button("signIn", null, "primary")}</div></form>`));
}

async function settings() {
  const data = await api("settings");
  const settings = Object.entries(settingGroups).map(([group, fields]) => section(group, `<div class="fields">
    ${fields.map((key) => field(key, data[key], {type: "number", required: true, attrs: 'min="0" step="1"'})).join("")}</div>`)).join("");
  return heading("settings") + `<form data-form="settings">${settings}<div>${button("save", null, "primary")}</div></form>`
    + pwa.panel() + await ontapo.panel();
}

function filterField(values) {
  return `<select id="filter" aria-label="${html(t(page === "logs" ? "level" : "status"))}">
    <option value="">${html(t("all"))}</option>
    ${values.map((key) => `<option value="${key}" ${key === filter ? "selected" : ""}>${html(t(key))}</option>`).join("")}
    </select>`;
}

function filteredPanel(body, filter) {
  return `<section class="panel"><div class="section-head">${filter}</div>${body}</section>`;
}

function paging(data) {
  return data.length === 50 ? `<div class="line">${button("more", "more", "", `data-id="${Number(data.at(-1).id)}"`)}</div>` : "";
}

function table(columns, rows) {
  return `<div class="table-wrap"><table role="table"><thead role="rowgroup"><tr role="row">${columns.map((col) =>
    `<th role="columnheader" scope="col">${html(t(col))}</th>`).join("")}</tr></thead><tbody role="rowgroup">${rows.map((row) =>
    `<tr role="row">${row.map((cell, index) => `<td role="cell"><span class="mobile-label" aria-hidden="true">${html(t(columns[index]))}</span><div>${cell}</div></td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function query(key) {
  const params = new URLSearchParams();
  if (filter) params.set(key, filter);
  if (before) params.set("before", before);
  return params.size ? `?${params}` : "";
}

async function history() {
  const data = await api("history" + query("state"));
  const rows = data.map((job) => {
    const id = `data-id="${Number(job.id)}"`;
    let actions = "";
    if (job.state === "uncertain") actions = `<div class="actions">${button("received", "job-received", "", id)}${button("resend", "job-resend", "", id)}</div>`;
    if (["failed", "oversize", "retry"].includes(job.state)) actions = button("retryAction", "job-retry", "", id);
    if (["failed", "oversize"].includes(job.state)) actions = `<div class="actions">${actions}${button("discard", "job-discard", "danger", id)}</div>`;
    const destination = job.state === "uncertain" && job.delivery_chat
      ? `<span class="small">${html(t("route"))} ${html(job.delivery_chat)}${job.delivery_topic ? " · " + html(job.delivery_topic) : ""}</span>` : "";
    const detail = `<div class="stack">${destination}${job.error ? `<span>${html(t(job.error))}</span>` : ""}
      ${job.parts > 1 ? `<span class="small">${html(t("parts"))} ${job.delivered_parts}/${job.parts}</span>` : ""}
      ${job.state === "retry" ? `<span class="small">${html(t("nextRetry"))} ${timeTag(job.next_at)} · ${job.attempts}</span>` : ""}${actions}</div>`;
    return [html(job.camera), timeTag(job.start), timeTag(job.sent_at), html(bytes(job.bytes)), badge(job.state), detail];
  });
  return heading("history", button("refresh", "refresh")) + filteredPanel((data.length
    ? table(["camera", "recorded", "delivered", "size", "status", "error"], rows) : empty("emptyHistory")) +
    paging(data), filterField(states));
}

async function logs() {
  const data = await api("logs" + query("level"));
  const rows = data.map((entry) => [timeTag(entry.at), badge(entry.level), html(t(entry.code)),
    entry.camera_id || "—", entry.job_id || "—"]);
  return heading("logs", button("refresh", "refresh")) + filteredPanel((data.length
    ? table(["time", "level", "event", "cameraRef", "jobRef"], rows) : empty("emptyEvents")) +
    paging(data), filterField(["INFO", "WARNING", "ERROR"]));
}

const ontapo = ontapoSettings({api, t, html, section, button, badge, dateTime, toast});
const client = cameraClient({api, t, html, button, field, heading, section, badge, dateTime, bytes, toast, render});
const pwa = browserApp({t, html, button, section});
const renderers = {overview, cameras, live: client.live, archive: client.archive, control: client.control,
  telegram, cloud, settings, history, logs};

async function render() {
  applyPreferences();
  if (!authenticated) { showAuth(); return; }
  const [locationPage, camera] = location.hash.slice(1).split("/");
  const next = Object.hasOwn(pages, locationPage) ? locationPage : "overview";
  if (page !== next) {
    filter = ""; before = "";
    toggleMenu(false);
    $("#view").innerHTML = heading(next) + empty("loading");
  }
  page = next;
  client.before(page, Number(camera));
  chrome();
  const id = ++renderId;
  try {
    const content = await renderers[page]();
    if (id === renderId) {
      $("#view").innerHTML = content;
      client.mounted(page);
      if (page === "settings") { ontapo.mount(); pwa.mount(); }
    }
  } catch (error) {
    if (id === renderId) $("#view").innerHTML = heading(page, button("refresh", "refresh")) + empty(error.message);
  }
}

async function submit(kind, fields, id) {
  if (kind.startsWith("ui-")) return client.submit(kind, fields, id);
  if (kind === "ontapo-policy") return ontapo.save(fields);
  if (kind === "admin") {
    await api("login", "POST", {password: fields.password});
    authenticated = true;
  } else if (kind === "camera") {
    await api(`cameras/${id}`, "PUT", {...route(fields), enabled: fields.enabled === "on", label: fields.label, timezone: fields.timezone.trim()});
    toast("saved");
  } else if (kind === "backfill") {
    if (!confirm(t("backfillConfirm"))) return;
    await api(`cameras/${id}/backfill`, "POST", {...fields, confirmed: true});
    toast("backfill_requested");
  } else if (kind === "telegram") {
    const saved = await api("telegram", "PUT", {...route(fields), token: fields.token.trim() || null,
      caption_language: fields.caption_language});
    const token = document.querySelector('form[data-form="telegram"] input[name="token"]');
    if (token) {
      token.value = "";
      token.placeholder = t(saved.has_token ? "tokenSaved" : "tokenMissing");
    }
    toast("saved");
    return;
  } else if (kind === "cloud") {
    await api("cloud/login", "POST", fields);
  } else if (kind === "code") {
    await api("cloud/mfa/verify", "POST", {code: fields.code.trim()});
  } else if (kind === "settings") {
    const current = await api("settings");
    await api("settings", "PUT", {...current, ...Object.fromEntries(Object.entries(fields).map(([key, value]) => [key, Number(value)]))});
    toast("saved");
  }
  await render();
}

document.addEventListener("submit", async (event) => {
  const form = event.target.closest("form[data-form]");
  if (!form) return;
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(form));
  const controls = [...form.querySelectorAll("button")];
  controls.forEach((element) => { element.disabled = true; });
  try {
    await submit(form.dataset.form, fields, Number(form.dataset.id));
  } catch (error) {
    const names = error.fields?.map(t).join(", ");
    toast(names ? `${t(error.message)} ${names}` : error.message, true);
    for (const input of form.querySelectorAll('input[type="password"]')) input.value = "";
  } finally {
    controls.forEach((element) => { element.disabled = false; });
  }
});

document.addEventListener("click", async (event) => {
  const element = event.target.closest("button[data-action]");
  if (!element) return;
  const action = element.dataset.action;
  const id = Number(element.dataset.id);
  element.disabled = true;
  try {
    if (action.startsWith("ui-")) { await client.action(action, element); return; }
    if (action.startsWith("pwa-")) { await pwa.action(action); return; }
    if (action.startsWith("ontapo-")) { await ontapo.action(action); return; }
    if (action === "language") {
      language = language === "ru" ? "en" : "ru";
      localStorage.setItem("tapo-language", language);
    } else if (action === "theme") {
      theme = theme === "dark" ? "light" : "dark";
      localStorage.setItem("tapo-theme", theme);
    } else if (action === "logout") {
      client.leave();
      client.resetExport();
      await api("logout", "POST");
      authenticated = false;
    } else if (action === "discover") {
      await api("cameras/discover", "POST");
      toast("cameras_discovered");
    } else if (action === "stop-import") {
      await api(`cameras/${id}/backfill`, "DELETE");
    } else if (action === "cloud-logout") {
      if (!confirm(t("disconnectConfirm"))) return;
      await api("cloud/logout", "POST");
    } else if (action === "mfa-send") {
      await api("cloud/mfa/send", "POST", {method: 2});
      toast("codeSent");
    } else if (action === "telegram-clear") {
      const current = await api("telegram");
      await api("telegram", "PUT", {...route(current), clear_token: true});
      toast("saved");
    } else if (action === "telegram-test") {
      await api(`telegram/test?language=${language}`, "POST");
      toast("testOk");
      return;
    } else if (action === "job-retry") {
      await api(`history/${id}/retry`, "POST");
    } else if (action === "job-discard") {
      if (!confirm(t("discardConfirm"))) return;
      await api(`history/${id}/discard`, "POST");
    } else if (action === "job-received" || action === "job-resend") {
      const received = action === "job-received";
      if (!confirm(t(received ? "receivedConfirm" : "resendConfirm"))) return;
      await api(`history/${id}/resolve`, "POST", {action: received ? "received" : "resend"});
    } else if (action === "more") {
      before = id;
    } else if (action === "refresh") {
      before = "";
    }
    await render();
  } catch (error) {
    toast(error.message, true);
  } finally {
    element.disabled = false;
  }
});

document.addEventListener("change", (event) => {
  if (ontapo.change(event)) return;
  if (event.target.id !== "filter") { client.change(event); return; }
  filter = event.target.value;
  before = "";
  render();
});
window.addEventListener("hashchange", render);
pwa.start();
applyPreferences();
try {
  await api("overview");
  authenticated = true;
} catch (error) {
  if (error.message !== "admin_required") toast(error.message, true);
}
await render();
setInterval(() => {
  if (authenticated && page === "overview" && !document.hidden) render();
}, 30000);
