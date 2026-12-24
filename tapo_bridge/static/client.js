let hlsLoader;

function loadHls() {
  if (!hlsLoader) {
    hlsLoader = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "/static/hls.light.min.js";
      script.onload = () => resolve(window.Hls);
      script.onerror = () => { hlsLoader = undefined; reject(new Error("live_browser")); };
      document.head.append(script);
    });
  }
  return hlsLoader;
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const selectionLimit = 200;
const readable = ["privacy", "night", "motion", "person", "line", "intrusion", "tamper", "lamp",
  "lamp_config", "alarm", "push", "patrol_status", "patrol", "patrol_action", "tracking", "stream", "loop"];

export function cameraClient(ui) {
  const {api, t, html, button, field, heading, section, badge, dateTime, bytes, toast} = ui;
  const slots = new Map();
  let activePage = "";
  let cameraChoice = 0;
  let month = new Date().toISOString().slice(0, 7);
  let archiveDay = "";
  let kind = "all";
  let archive = null;
  let archiveRequest = 0;
  let selectionCamera = 0;
  const checkedClips = new Map();
  let exportJob = null;
  let motionStep = 45;
  let selectedAsset = null;
  let activeSelection = 0;
  const label = (name) => html(t(name));
  const attr = (id) => `data-id="${Number(id)}"`;
  const cameraName = (camera) => camera.label || camera.name;
  const cameras = async () => (await api("cameras")).filter((camera) => camera.present);
  const selector = (rows, selected) => `<label class="field">${label("camera")}<select id="client-camera">
    ${rows.map((camera) => `<option value="${Number(camera.id)}" ${camera.id === selected ? "selected" : ""}>
      ${html(cameraName(camera))}</option>`).join("")}</select></label>`;
  const available = (rows) => rows.some((row) => row.id === cameraChoice) ? cameraChoice : (rows[0]?.id || 0);
  const explanation = (data) => data.reason ? `<span class="hint">${label(data.reason)}</span>` : "";
  const slotRoot = (camera) => document.querySelector(`[data-live-camera="${Number(camera)}"]`);

  function release(id, lease) {
    return fetch(`/api/live/view/${id}/stop`, {
      method: "POST", headers: {"X-Tapo-Request": "1", "Content-Type": "application/json"},
      body: JSON.stringify({lease}), keepalive: true,
    }).catch(() => {});
  }

  function finish(slot, keep) {
    if (slot.player) slot.player.destroy();
    if (slot.video) {
      slot.video.removeAttribute("src");
      slot.video.load();
    }
    slot.player = slot.video = null;
    const pending = slot.id ? release(slot.id, slot.lease) : Promise.resolve();
    slot.id = null;
    if (!keep) {
      slot.stopped = true;
      if (slots.get(slot.camera) === slot) slots.delete(slot.camera);
    }
    return pending;
  }

  function leave() {
    activeSelection++;
    for (const slot of slots.values()) finish(slot, false);
    if (selectedAsset?.status === "preparing") {
      api(`viewing/assets/${selectedAsset.id}`, "DELETE").catch(() => {});
    }
    selectedAsset = null;
  }

  async function live() {
    const rows = await cameras();
    return heading("live") + (rows.length ? `<div class="live-grid">${rows.map((camera) => {
      const key = Number(camera.id);
      const slot = slots.get(key);
      return `<section class="panel stack" data-live-camera="${key}">
        <div class="section-head"><h2>${html(cameraName(camera))}</h2><span class="small">${html(camera.model)}</span></div>
        <div class="screen"><video controls playsinline muted aria-label="${html(cameraName(camera))}"></video></div>
        <p class="hint" data-live-status role="status">${label(slot?.status || "live_idle")}</p>
        <div class="actions"><select class="quality" data-profile aria-label="${label("quality")}">
          <option value="HD" ${slot?.resolution === "HD" ? "selected" : ""}>HD</option>
          <option value="VGA" ${slot?.resolution === "VGA" ? "selected" : ""}>VGA</option>
        </select>
        ${button("startPreview", "ui-live-start", "primary", attr(key))}
        ${button("stopPreview", "ui-live-stop", "", attr(key))}
        ${button("snapshot", "ui-snapshot", "", attr(key))}
        <label class="capture-label">${label("seconds")}<input type="number" min="5" max="30" value="10" data-seconds></label>
        ${button("capture", "ui-capture", "", attr(key))}</div>
        <div data-asset-output></div>
      </section>`;
    }).join("")}</div>` : section("cameras", `<p class="empty">${label("emptyCameras")}</p>`));
  }

  function hint(slot, key) {
    slot.status = key;
    const root = slotRoot(slot.camera);
    if (root) root.querySelector("[data-live-status]").textContent = t(key);
  }

  async function attach(slot) {
    const video = slotRoot(slot.camera)?.querySelector("video");
    if (!video || slot.video === video || !slot.id) return;
    if (slot.player) slot.player.destroy();
    slot.video = video;
    const url = `/api/live/view/${slot.id}/index.m3u8`;
    const Hls = await loadHls().catch(() => undefined);
    if (slot.stopped || slot.video !== video || !slot.id) return;
    if (Hls?.isSupported()) {
      const player = new Hls({enableWorker: false, liveSyncDurationCount: 2, maxBufferLength: 10});
      slot.player = player;
      player.on(Hls.Events.ERROR, (_, data) => {
        if (data.fatal && slot.player === player) {
          video.dataset.playbackError = data.details || "";
          video.dataset.playbackReason = data.reason || data.error?.message || "";
          slot.reconnect = data.type === Hls.ErrorTypes.MEDIA_ERROR ? "live_browser" : "relay_failed";
        }
      });
      player.on(Hls.Events.MANIFEST_PARSED, () => video.play().catch(() => {}));
      player.attachMedia(video);
      player.loadSource(url);
    } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = url;
      video.onerror = () => { if (!slot.stopped && slot.video === video && video.src) slot.reconnect = "live_browser"; };
      video.play().catch(() => {});
    } else {
      throw new Error("live_browser");
    }
  }

  async function maintain(slot) {
    let failures = 0;
    while (!slot.stopped) {
      try {
        if (!slot.id) {
          hint(slot, "preparing");
          const result = await api(`live/${slot.camera}`, "POST", {resolution: slot.resolution});
          if (slot.stopped) { release(result.id, result.lease); return; }
          slot.id = result.id;
          slot.lease = result.lease;
        }
        const state = await api(`live/view/${slot.id}/keep`, "POST", {lease: slot.lease});
        if (slot.stopped) return;
        if (slot.reconnect || ["failed", "expired"].includes(state.status)) {
          const reason = state.error || slot.reconnect || "view_expired";
          slot.reconnect = null;
          throw new Error(typeof reason === "string" ? reason : "relay_failed");
        }
        if (state.status === "ready") {
          failures = 0;
          hint(slot, state.audio ? "live_audio" : "live_silent");
          await attach(slot);
        }
        await wait(state.status === "ready" ? 6000 : 1400);
      } catch (error) {
        if (slot.stopped) return;
        hint(slot, error.message);
        const permanent = ["live_browser", "camera_missing", "cloud_signin_required",
          "cloud_permission", "cloud_model_rejected", "viewing_busy", "live_profile_busy"].includes(error.message);
        await finish(slot, !permanent);
        if (!permanent) await wait(Math.min(30000, 1800 * 2 ** Math.min(failures++, 5)));
      }
    }
  }

  async function prepare(endpoint, data, root) {
    const ticket = ++activeSelection;
    if (selectedAsset?.status === "preparing") {
      api(`viewing/assets/${selectedAsset.id}`, "DELETE").catch(() => {});
    }
    root.textContent = t("preparing");
    let result;
    try {
      result = await api(endpoint, "POST", data);
    } catch (error) {
      root.textContent = t(error.message);
      return;
    }
    if (ticket !== activeSelection || !root.isConnected) {
      api(`viewing/assets/${result.id}`, "DELETE").catch(() => {});
      return;
    }
    selectedAsset = result;
    while (ticket === activeSelection && root.isConnected) {
      let status;
      try {
        status = await api(`viewing/assets/${result.id}`);
      } catch (error) {
        root.textContent = t(error.message);
        return;
      }
      if (ticket !== activeSelection) return;
      selectedAsset.status = status.status;
      if (status.status === "ready") {
        const path = `/api/viewing/assets/${result.id}/file`;
        root.innerHTML = `${status.kind === "snapshot"
          ? `<img class="snapshot" src="${path}" alt="${label("snapshot")}">`
          : `<video class="archive-player" src="${path}" controls playsinline aria-label="${label("recording")}"></video>`}
          <a class="btn asset-link" href="${path}?download=true">${label("download")}</a>`;
        return;
      }
      if (status.status === "failed") {
        root.textContent = t(status.error);
        return;
      }
      await wait(1300);
    }
  }

  function parameter(name, datum) {
    const value = datum?.value;
    const body = value === undefined ? explanation(datum || {}) : typeof value === "boolean"
      ? `<p>${label(value ? "enabled" : "disabled")}</p>`
      : `<pre>${html(JSON.stringify(value, null, 2))}</pre>`;
    return `<details class="camera-reading"><summary>${label(name)} ${badge(datum?.state || "unverified")}</summary>${body}</details>`;
  }

  function infoRow(key, value) {
    return `<div class="line"><span>${label(key)}</span><strong>${html(value ?? "—")}</strong></div>`;
  }

  function lastAlarm(data = {state: "unverified"}) {
    const observed = data.latest;
    const detail = observed ? `<p><strong>${label(`alarmType_${observed.type}`)}</strong></p>
        <time datetime="${new Date(observed.at * 1000).toISOString()}">${html(
          new Intl.DateTimeFormat(document.documentElement.lang, {dateStyle: "medium", timeStyle: "medium"})
            .format(new Date(observed.at * 1000)))}</time>` : `<p class="hint">${label("noCameraAlarms")}</p>`;
    return section("last_alarm", `${detail}${explanation(data)}`, badge(data.state));
  }

  function microSD(data) {
    const card = data?.value;
    if (!card) return section("sd", `${badge(data?.state || "unverified")} ${explanation(data || {})}`);
    const status = card.state === "normal" ? "online" : card.state === "offline" ? "offline" : card.state;
    const yes = (value) => t(value ? "yes" : "no");
    return section("sd", `<div class="inline">${badge(status)}</div>
      ${infoRow("totalSpace", card.total_bytes ? bytes(card.total_bytes) : card.total_space || "—")}
      ${infoRow("usedSpace", card.total_bytes ? bytes(card.used_bytes) : "—")}
      ${infoRow("freeSpace", card.total_bytes ? bytes(card.free_bytes) : card.free_space || "—")}
      ${infoRow("percentUsed", card.percent_used == null ? "—" : `${card.percent_used}%`)}
      ${infoRow("writeProtected", yes(card.write_protected || card.read_only))}
      ${infoRow("loop", yes(card.loop_recording))}
      ${infoRow("recordingSince", card.recording_since ? dateTime(Date.parse(card.recording_since) / 1000) : "—")}`);
  }

  function controlState(name, datum) {
    return `<div class="line"><span>${label(name)}</span><div class="inline">${badge(datum.state)} ${explanation(datum)}</div></div>`;
  }

  async function control() {
    const rows = await cameras();
    cameraChoice = available(rows);
    const head = heading("control");
    if (!cameraChoice) return head + section("cameras", `<p class="empty">${label("emptyCameras")}</p>`);
    const id = cameraChoice;
    const pick = section("camera", selector(rows, id), button("refreshCamera", "ui-refresh-camera", "", attr(id)));
    let data, notices;
    try {
      [data, notices] = await Promise.all([api(`cameras/${id}/profile`), api(`cameras/${id}/monitor`)]);
    } catch (error) {
      return head + pick + section("status", `<p class="empty">${label(error.message)}</p>`);
    }
    const orientation = data.features.orientation.value;
    const clock = data.features.clock.value;
    const elapsed = clock ? Math.max(0, Date.now() - data.features.clock.at * 1000) : 0;
    const localClock = clock ? new Date(Date.parse(clock.iso) + elapsed + clock.offset * 1000).toISOString().slice(0, 19).replace("T", " ") : "—";
    const device = section("deviceInfo", `${infoRow("model", data.model)}${infoRow("hardware", data.hardware)}
      ${infoRow("firmware", data.firmware)}${infoRow("build", data.build)}
      ${infoRow("cameraClock", localClock)}${infoRow("timezone", clock?.iso.slice(-6))}
      ${infoRow("imageOrientation", orientation ? `${orientation.flip_type} / ${orientation.rotate_type}` : "—")}
      ${infoRow("ontapo", data.ontapo)}${infoRow("infoAt", dateTime(data.info_at))}
      ${parameter("firmwareStatus", data.features.firmware)}${parameter("imageOrientation", data.features.orientation)}
      ${parameter("components", data.features.components)}`, badge(data.connection));
    const ptz = data.controls.ptz;
    const recall = data.controls.recall;
    const enabled = (ptz.state === "working" || ptz.state === "unavailable" || ptz.reported) && !["restricted","unsupported"].includes(ptz.state);
    const presetRows = data.features.presets.value || [];
    const presetEnabled = presetRows.length && !["restricted","unsupported"].includes(recall.state);
    const reason = label(ptz.reason || "camera_check_ptz");
    const pad = [["moveUp", "0,1", "↑"], ["moveLeft", "-1,0", "←"], ["moveDown", "0,-1", "↓"], ["moveRight", "1,0", "→"]]
      .map(([name, direction, icon]) => `<button class="btn ${name}" type="button" aria-label="${label(name)}" title="${enabled ? label(name) : reason}"
        data-verified="${ptz.state === "working"}"
        data-action="ui-ptz" ${attr(id)} data-direction="${direction}" ${enabled ? "" : "disabled"}>${icon}</button>`).join("");
    const controls = section("ptz", `${controlState("movement", ptz)}<div class="ptz-pad" role="group" aria-label="${label("movement")}">${pad}</div>
      <label class="field step">${label("step")}<input id="camera-step" type="number" min="1" max="150" value="${motionStep}"></label>
      ${controlState("presets", recall)}
      ${presetRows.length ? `<div class="inline"><select id="camera-preset" aria-label="${label("presets")}">
        ${presetRows.map((preset) => `<option value="${html(preset.id)}">${html(preset.name || preset.id)}</option>`).join("")}
      </select>${button("recall", "ui-preset", "", `${attr(id)} ${presetEnabled ? "" : "disabled"}`)}</div>` : parameter("presets", data.features.presets)}
      ${controlState("reboot", data.controls.reboot)}${controlState("talk", data.controls.talk)}
      ${controlState("live", data.controls.live)}${controlState("archive", data.controls.archive)}`);
    const monitoring = section("monitoring", `<form data-form="ui-monitor" ${attr(id)}>
      <label class="check"><input type="checkbox" name="connection" ${notices.connection ? "checked" : ""}> ${label("monitorConnection")}</label>
      <label class="check"><input type="checkbox" name="storage" ${notices.storage ? "checked" : ""}> ${label("monitorStorage")}</label>
      <div>${button("save", null, "primary")}</div></form>`);
    return head + pick + `<div class="control-grid"><div class="stack">${device}${lastAlarm(data.features.last_alarm)}${microSD(data.features.sd)}</div>
      <div class="stack">${controls}${monitoring}</div></div>` +
      section("cameraParameters", `<p class="hint">${label("cloudReadOnly")}</p>
        <div class="reading-grid">${readable.map((key) => parameter(key, data.features[key])).join("")}</div>`);
  }

  function monthRange() {
    const first = `${month}-01`;
    const [year, part] = month.split("-").map(Number);
    const last = new Date(Date.UTC(year, part, 0)).toISOString().slice(0, 10);
    return {first, last};
  }

  function dateGrid(days, range) {
    const labels = Array.from({length: 7}, (_, i) =>
      new Date(Date.UTC(2026, 0, 5 + i)).toLocaleDateString(document.documentElement.lang, {weekday: "short", timeZone: "UTC"}));
    const weekdays = labels.map((name) => `<span class="small">${html(name)}</span>`).join("");
    const shift = (new Date(range.first).getUTCDay() + 6) % 7;
    const buttons = Array.from({length: Number(range.last.slice(-2))}, (_, index) => {
      const day = `${month}-${String(index + 1).padStart(2, "0")}`;
      return `<button class="btn ${day === archiveDay ? "primary" : ""}" type="button"
        data-action="ui-day" data-day="${day}" ${days.includes(day) ? "" : "disabled"}
        aria-pressed="${day === archiveDay}" aria-label="${day}">${index + 1}</button>`;
    }).join("");
    return `<div class="calendar">${weekdays}${"<span></span>".repeat(shift)}${buttons}</div>`;
  }

  function wall(at, offset) {
    return new Date((at + offset) * 1000).toISOString().slice(11, 19);
  }

  const clipKey = (clip) => `${clip.start}/${clip.end}`;
  const selection = (clip) => ({day: archiveDay, start: clip.start, end: clip.end});
  const exportActive = () => exportJob?.status === "preparing";

  function exportPanel(day, first) {
    return section("archiveDownload", `<div class="stack">
      <div class="actions">
        ${button("downloadChecked", "ui-export-selected", "primary")}
        ${button("downloadDay", "ui-export-day", "", day ? "" : "disabled")}
        ${button("clearSelection", "ui-export-clear")}
        <span class="hint" id="archive-selected" role="status"></span>
      </div>
      <details>
        <summary>${label("downloadPeriod")}</summary>
        <form data-form="ui-export-period">
          <div class="fields">
            ${field("first", day || first, {label: "archiveFrom", type: "date", required: true})}
            ${field("last", day || first, {label: "archiveTo", type: "date", required: true})}
          </div>
          <p class="hint">${label("archivePeriodHint")}</p>
          <div>${button("prepareDownload", null, "primary")}</div>
        </form>
      </details>
      <div class="export-status stack" id="export-status" hidden>
        <strong id="export-camera"></strong>
        <p id="export-state" role="status"></p>
        <progress class="progress" id="export-progress" aria-label="${label("archiveDownload")}"></progress>
        <p class="hint" id="export-size"></p>
        <div class="actions">
          <a class="btn primary" id="export-file" download hidden>${label("download")}</a>
          ${button("cancelDownload", "ui-export-cancel", "danger", "hidden")}
          ${button("removeDownload", "ui-export-remove", "", "hidden")}
        </div>
      </div>
    </div>`);
  }

  function selectionUI() {
    const count = document.querySelector("#archive-selected");
    if (!count) return;
    count.textContent = `${t("archiveSelected")} ${checkedClips.size}`;
    document.querySelector('[data-action="ui-export-selected"]').disabled = !checkedClips.size || exportActive();
    document.querySelector('[data-action="ui-export-clear"]').disabled = !checkedClips.size;
    document.querySelector('[data-action="ui-export-day"]').disabled = !archiveDay || exportActive();
    document.querySelector('[data-form="ui-export-period"] button').disabled = exportActive();
  }

  function exportUI() {
    selectionUI();
    const root = document.querySelector("#export-status");
    if (!root) return;
    const job = exportJob;
    root.hidden = !job;
    if (!job) return;
    const set = (id, value) => {
      const target = root.querySelector(id);
      if (target.textContent !== value) target.textContent = value;
    };
    const {status, phase, error, done, total, skipped, size, current_bytes, filename} = job;
    set("#export-camera", job.camera);
    const state = t(error || (status === "ready" ? "exportReady" : `export_${phase}`));
    set("#export-state", [state, total ? `${done} / ${total}` : "",
      skipped ? `${t("exportSkipped")} ${skipped}` : ""].filter(Boolean).join(" · "));
    const bar = root.querySelector("#export-progress");
    bar.hidden = status !== "preparing";
    if (total) { bar.max = total; bar.value = done; }
    else bar.removeAttribute("value");
    set("#export-size", [size ? `${t("size")} ${bytes(size)}` : "",
      current_bytes ? `${t("exportClipSize")} ${bytes(current_bytes)}` : ""].filter(Boolean).join(" · "));
    const link = root.querySelector("#export-file");
    link.hidden = status !== "ready";
    if (status === "ready") {
      link.href = `/api/viewing/assets/${job.id}/file?download=true`;
      link.download = filename;
      link.textContent = t(filename.endsWith(".zip") ? "downloadZIP" : "downloadMP4");
    } else link.removeAttribute("href");
    root.querySelector('[data-action="ui-export-cancel"]').hidden = !exportActive() || !job.id;
    root.querySelector('[data-action="ui-export-remove"]').hidden = exportActive();
  }

  async function startExport(body) {
    if (exportActive()) return;
    const previous = exportJob;
    const id = cameraChoice;
    const camera = document.querySelector("#client-camera").selectedOptions[0].textContent.trim();
    const job = {camera, status: "preparing", phase: "listing"};
    exportJob = job;
    exportUI();
    document.querySelector("#export-status")?.scrollIntoView({block: "nearest"});
    try {
      if (previous?.id && !previous.saving) await api(`viewing/assets/${previous.id}`, "DELETE");
      if (exportJob !== job) return;
      Object.assign(job, await api(`archive/${id}/export`, "POST", body));
      if (exportJob !== job) {
        discardExport(job);
        return;
      }
      while (exportJob === job && exportActive()) {
        try {
          Object.assign(job, await api(`viewing/assets/${job.id}`));
        } catch (error) {
          if (error.message !== "network") throw error;
          job.error = "network";
        }
        exportUI();
        if (exportJob === job && exportActive()) await wait(job.error ? 3000 : 1000);
      }
    } catch (error) {
      Object.assign(job, {status: "failed", error: error.message});
      exportUI();
    }
  }

  function discardExport(job) {
    if (!job?.id) return;
    return fetch(`/api/viewing/assets/${job.id}`, {
      method: "DELETE", headers: {"X-Tapo-Request": "1"}, keepalive: true,
    }).catch(() => {});
  }

  function resetExport() {
    discardExport(exportJob);
    exportJob = null;
    checkedClips.clear();
  }

  async function archivePage() {
    const ticket = ++archiveRequest;
    const rows = await cameras();
    if (ticket !== archiveRequest) return "";
    cameraChoice = available(rows);
    const head = heading("archive");
    if (!cameraChoice) return head + section("cameras", `<p class="empty">${label("emptyCameras")}</p>`);
    const id = cameraChoice;
    if (selectionCamera !== id) { checkedClips.clear(); selectionCamera = id; }
    const range = monthRange();
    const picker = `<div class="stack">${selector(rows, id)}
      <div class="month-picker">
        <button class="btn" type="button" data-action="ui-month" data-offset="-1" aria-label="${label("previousMonth")}">‹</button>
        <label class="field">${label("month")}<input type="month" id="archive-month" value="${html(month)}"></label>
        <button class="btn" type="button" data-action="ui-month" data-offset="1" aria-label="${label("nextMonth")}">›</button>
      </div></div>`;
    let days;
    try {
      days = await api(`archive/${id}/dates?first=${range.first}&last=${range.last}`);
    } catch (error) {
      return head + section("calendar", picker + `<p class="hint">${label(error.message)}</p>`)
        + exportPanel("", range.first);
    }
    if (ticket !== archiveRequest) return "";
    if (!days.includes(archiveDay)) archiveDay = days.at(-1) || "";
    const calendar = section("calendar", picker + dateGrid(days, range) +
      (days.length ? "" : `<p class="empty">${label("emptyArchive")}</p>`));
    const tools = exportPanel(archiveDay, range.first);
    if (!archiveDay) return head + `<div class="archive-layout">${calendar}<div class="stack">${tools}</div></div>`;
    const options = `<select id="archive-kind" aria-label="${label("recordingType")}">
      ${["all", "continuous", "events"].map((item) => `<option value="${item}" ${item === kind ? "selected" : ""}>${label(item)}</option>`).join("")}</select>`;
    try {
      const data = await api(`archive/${id}/clips?day=${archiveDay}&kind=${kind}`);
      if (ticket !== archiveRequest) return "";
      archive = data;
    } catch (error) {
      return head + calendar + tools + section("recording", `<p class="hint">${label(error.message)}</p>`);
    }
    const row = (clip, index) => `<li id="archive-clip-${index}" class="line" tabindex="-1">
      <label class="clip-select">
        <input type="checkbox" data-clip-select="${index}" aria-label="${label("archivePick")} ${wall(clip.start, archive.offset)}"
          ${checkedClips.has(clipKey(clip)) ? "checked" : ""} ${clip.settled ? "" : "disabled"}>
        <span><strong>${wall(clip.start, archive.offset)}–${wall(clip.end, archive.offset)}</strong>
          <span class="small">${label(clip.video_type === 1 ? "continuous" : clip.video_type === 2 ? "events" : "unknown")}</span>
          ${clip.event_type ? `<span class="small">${label(`alarmType_${clip.event_type}`)}</span>` : ""}</span></label>
      <span class="actions">${clip.settled ? button("playDownload", "ui-archive-play", "", `data-item="${index}"`) +
        button("downloadMP4", "ui-export-clip", "", `data-item="${index}"`) +
        button("telegramSend", "ui-archive-send", "", `data-item="${index}"`) : badge("archive_clip_growing")}</span></li>`;
    return head + `<div class="archive-layout">${calendar}<div class="stack">${tools}
      ${section("recording", `<div class="inline">${options}
        ${archive.clips.some((clip) => clip.settled) ? button("selectShown", "ui-export-all-shown") : ""}</div>
      ${archive.approximate ? `<p class="hint">${label("archiveUtc")}</p>` : ""}
      <canvas id="archive-timeline" width="600" height="48" aria-label="${label("timeline")}"></canvas>
      <div id="archive-player"></div><ul class="timeline archive-list">
      ${archive.clips.length ? archive.clips.map(row).join("") : `<li>${label("emptyArchive")}</li>`}</ul>`)}</div></div>`;
  }

  function drawTimeline() {
    const canvas = document.querySelector("#archive-timeline");
    if (!canvas || !archive) return;
    const context = canvas.getContext("2d");
    const width = canvas.width;
    const duration = archive.next_midnight - archive.midnight;
    const palette = getComputedStyle(document.documentElement);
    context.fillStyle = palette.getPropertyValue("--line");
    context.fillRect(0, 9, width, 16);
    for (const item of archive.clips) {
      const from = Math.max(0, (item.start - archive.midnight) / duration * width);
      const end = Math.min(width, (item.end - archive.midnight) / duration * width);
      if (end <= from) continue;
      context.fillStyle = palette.getPropertyValue(item.video_type === 2 ? "--teal" : "--accent");
      context.fillRect(from, 9, Math.max(1, end - from), 16);
    }
    context.font = "11px system-ui";
    context.fillStyle = palette.getPropertyValue("--muted");
    for (let hour = 0; hour <= 24; hour += 6) context.fillText(`${hour}:00`, Math.min(width - 30, hour / 24 * width), 43);
    canvas.onclick = (event) => {
      if (!archive.clips.length) return;
      const at = archive.midnight + event.offsetX / canvas.clientWidth * duration;
      let index = 0;
      archive.clips.forEach((clip, i) => { if (Math.abs(clip.start - at) < Math.abs(archive.clips[index].start - at)) index = i; });
      const row = document.querySelector(`#archive-clip-${index}`);
      row?.focus({preventScroll: true});
      row?.scrollIntoView({block: "nearest"});
    };
  }

  async function telegramApi() {
    const data = await api("telegram/api");
    return section("telegramAPI", `<form data-form="ui-telegram-api">
      <div class="fields"><label class="field">${label("apiMode")}<select name="mode">
        <option value="public" ${data.mode === "public" ? "selected" : ""}>${label("apiPublic")}</option>
        <option value="local" ${data.mode === "local" ? "selected" : ""}>${label("apiLocal")}</option>
      </select></label>
      ${field("address", data.address, {label: "apiAddress", attrs: 'placeholder="http://127.0.0.1:8081" maxlength="240"'})}
      ${field("max_bytes", data.max_bytes, {label: "telegram_bytes", type: "number", required: true,
        attrs: 'min="1048576" max="2000000000"'})}</div>
      <label class="check"><input name="confirmed" type="checkbox"> ${label("apiConfirm")}</label>
      ${data.paused ? `<p class="hint">${label("apiPaused")}</p>` : ""}
      <div class="actions">${button("save", null, "primary")}${button("apiServerCheck", "ui-api-server")}
        ${button("apiIdentify", "ui-api-me")}${button("apiTestVideo", "ui-api-video")}
        ${button("apiLogout", "ui-api-logout", "danger")}</div>
      <p class="hint" id="telegram-api-result" role="status"></p></form>`);
  }

  function transferConfig(fields) {
    return {mode: fields.mode, address: fields.address.trim(), max_bytes: Number(fields.max_bytes),
      confirmed: fields.confirmed === "on"};
  }

  async function action(name, element) {
    const id = Number(element.dataset.id);
    if (name === "ui-live-start") {
      const resolution = slotRoot(id).querySelector("[data-profile]").value;
      const previous = slots.get(id);
      if (previous) await finish(previous, false);
      const slot = {camera: id, resolution};
      slots.set(id, slot);
      maintain(slot);
    } else if (name === "ui-live-stop") {
      const slot = slots.get(id);
      if (slot) { await finish(slot, false); hint(slot, "live_idle"); }
    } else if (name === "ui-snapshot" || name === "ui-capture") {
      const root = slotRoot(id);
      const capture = name === "ui-capture";
      await prepare(`live/${id}/${capture ? "capture" : "snapshot"}`,
        capture ? {seconds: Number(root.querySelector("[data-seconds]").value), resolution: root.querySelector("[data-profile]").value} : undefined,
        root.querySelector("[data-asset-output]"));
    } else if (name === "ui-refresh-camera") {
      await api(`cameras/${id}/profile`, "POST");
      await ui.render();
    } else if (name === "ui-ptz") {
      motionStep = Math.min(150, Math.max(1, Number(document.querySelector("#camera-step").value || 1)));
      const [x, y] = element.dataset.direction.split(",").map((n) => Number(n) * motionStep);
      try {
        await api(`cameras/${id}/ptz`, "POST", {x, y});
        toast("cameraCommand");
        if (element.dataset.verified !== "true") await ui.render();
      } catch (error) {
        await ui.render();
        throw error;
      }
    } else if (name === "ui-preset") {
      try {
        await api(`cameras/${id}/preset`, "POST", {preset: document.querySelector("#camera-preset").value});
        toast("cameraCommand");
      } finally {
        await ui.render();
      }
    } else if (name === "ui-day") {
      archiveDay = element.dataset.day;
      await ui.render();
    } else if (name === "ui-month") {
      const date = new Date(`${month}-01T00:00:00Z`);
      date.setUTCMonth(date.getUTCMonth() + Number(element.dataset.offset));
      const next = date.toISOString().slice(0, 7);
      if (!/^[1-9]\d{3}-\d{2}$/.test(next)) return;
      month = next;
      archiveDay = "";
      await ui.render();
    } else if (name === "ui-export-selected") {
      await startExport({clips: [...checkedClips.values()]});
    } else if (name === "ui-export-day") {
      await startExport({first: archiveDay, last: archiveDay});
    } else if (name === "ui-export-clip") {
      await startExport({clips: [selection(archive.clips[Number(element.dataset.item)])]});
    } else if (name === "ui-export-cancel" || name === "ui-export-remove") {
      const job = exportJob;
      if (job?.id) await api(`viewing/assets/${job.id}`, "DELETE");
      if (exportJob === job) exportJob = name === "ui-export-cancel"
        ? {camera: job.camera, status: "cancelled", phase: "cancelled"} : null;
      exportUI();
    } else if (name === "ui-export-clear" || name === "ui-export-all-shown") {
      if (name === "ui-export-clear") checkedClips.clear();
      else {
        const shown = archive.clips.filter((clip) => clip.settled);
        const combined = new Set([...checkedClips.keys(), ...shown.map(clipKey)]);
        if (combined.size > selectionLimit) throw new Error("archive_selection_limit");
        for (const clip of shown) checkedClips.set(clipKey(clip), selection(clip));
      }
      for (const input of document.querySelectorAll("[data-clip-select]")) {
        input.checked = checkedClips.has(clipKey(archive.clips[Number(input.dataset.clipSelect)]));
      }
      selectionUI();
    } else if (name === "ui-archive-play" || name === "ui-archive-send") {
      const clip = archive.clips[Number(element.dataset.item)];
      if (name === "ui-archive-play") {
        const player = document.querySelector("#archive-player");
        player.scrollIntoView({block: "nearest"});
        await prepare(`archive/${cameraChoice}/prepare`, selection(clip), player);
      } else if (confirm(t("archiveSendConfirm"))) {
        const result = await api(`archive/${cameraChoice}/send`, "POST", selection(clip));
        toast(["failed", "oversize", "uncertain", "discarded"].includes(result.state) ? result.state : "archiveQueued");
      }
    } else {
      const output = document.querySelector("#telegram-api-result");
      const config = transferConfig(Object.fromEntries(new FormData(element.closest("form"))));
      if (name === "ui-api-server") {
        const result = await api("telegram/server", "POST", config);
        output.textContent = `${t("apiReachable")} (HTTP ${result.status})`;
      } else if (name === "ui-api-me") {
        const bot = await api("telegram/me", "POST");
        output.textContent = [bot.first_name, bot.username ? `@${bot.username}` : "", bot.id].filter(Boolean).join(" · ");
      } else if (name === "ui-api-video") {
        const result = await api("telegram/test-video", "POST");
        if (!result.ok) {
          const failed = (result.recipients || []).filter((item) => !item.ok);
          toast(`${t("telegramTestPartial")} ${failed.map((item) => item.chat_id + ": " + t(item.error)).join("; ")}`, true);
        } else {
          toast("testOk");
        }
      } else if (name === "ui-api-logout") {
        if (!confirm(t("apiLogoutConfirm"))) return;
        try {
          await api("telegram/logout-api", "POST", {...config, confirmed: true});
          toast("telegram_api_logged_out");
        } finally {
          await ui.render();
        }
      }
    }
  }

  async function submit(name, fields, id) {
    if (name === "ui-export-period") {
      const span = (Date.parse(fields.last) - Date.parse(fields.first)) / 86400000;
      if (!Number.isFinite(span) || span < 0 || span >= 62) throw new Error("archive_range");
      await startExport({first: fields.first, last: fields.last});
      return;
    }
    if (name === "ui-telegram-api") await api("telegram/api", "PUT", transferConfig(fields));
    if (name === "ui-monitor") await api(`cameras/${id}/monitor`, "PUT", {
      connection: fields.connection === "on", storage: fields.storage === "on",
    });
    await ui.render();
    toast("saved");
  }

  function before(page, id) {
    if (activePage && page !== activePage) leave();
    if (id && id !== cameraChoice) { cameraChoice = id; archiveDay = ""; }
    activePage = page;
  }

  function mounted(page) {
    if (page === "archive") {
      drawTimeline();
      exportUI();
      document.querySelector("#export-file")?.addEventListener("click", () => {
        if (exportJob?.status === "ready") exportJob.saving = true;
      });
    }
    if (page === "live") for (const slot of slots.values()) {
      if (["live_audio", "live_silent"].includes(slot.status)) attach(slot).catch(() => { slot.reconnect = true; });
    }
  }

  function change(event) {
    if (event.target.id === "client-camera") {
      cameraChoice = Number(event.target.value);
      archiveDay = "";
      if (location.hash.includes("/")) history.replaceState(null, "", `#${activePage}`);
    } else if (event.target.id === "archive-month" && /^[1-9]\d{3}-(0[1-9]|1[0-2])$/.test(event.target.value)) {
      month = event.target.value;
      archiveDay = "";
    } else if (event.target.id === "archive-kind") {
      kind = event.target.value;
    } else if (event.target.matches("[data-clip-select]")) {
      const clip = archive.clips[Number(event.target.dataset.clipSelect)];
      const key = clipKey(clip);
      if (!event.target.checked) checkedClips.delete(key);
      else if (checkedClips.size < selectionLimit || checkedClips.has(key)) checkedClips.set(key, selection(clip));
      else { event.target.checked = false; toast("archive_selection_limit", true); }
      selectionUI();
      return;
    } else if (event.target.matches("[data-profile]")) {
      const root = event.target.closest("[data-live-camera]");
      const id = Number(root.dataset.liveCamera);
      if (slots.has(id)) action("ui-live-start", {dataset: {id}}).catch((error) => toast(error.message, true));
      return;
    } else return;
    ui.render();
  }

  window.addEventListener("pagehide", () => {
    leave();
    if (exportActive()) discardExport(exportJob);
  });
  return {live, control, archive: archivePage, telegramApi, action, submit, before, mounted, change, leave, resetExport};
}
