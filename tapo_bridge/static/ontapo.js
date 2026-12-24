export function ontapoSettings({api, t, html, section, button, badge, dateTime, toast}) {
  const running = new Set(["staging", "draining", "switching"]);
  let catalog = null;
  let selected = "";
  let notes = null;
  let current = null;
  let timer;
  const root = () => document.querySelector("#ontapo-settings");
  const code = (key) => html(t(key));
  const status = (key) => badge(`ontapo_${key}`);

  function draw() {
    const target = root();
    if (!target || !current) return;
    const job = current.job;
    const busy = running.has(job?.state);
    const chosen = catalog?.releases.find((row) => row.version === selected);
    const history = current.history || [];
    const detail = `<div class="line"><span>${code("ontapoInstalled")}</span><strong>${html(current.installed)}</strong></div>
      ${current.selected ? `<div class="line"><span>${code("ontapoSelected")}</span><strong>${html(current.selected)}</strong></div>` : ""}
      <div class="line"><span>${code("ontapoBridge")}</span><span>${html(current.bridge)}</span></div>
      ${!current.helper ? `<p class="hint">${code("ontapo_helper_unavailable")}</p>` : ""}
      ${job ? `<div class="line"><span>${html(job.from)} → ${html(job.to)}</span>
        <span class="inline">${status(job.state)} ${job.reason ? code(job.reason) : ""}</span></div>` : ""}`;
    const options = [["manual", "ontapoManual"], ["patch", "ontapoPatches"], ["stable", "ontapoStable"]];
    const policy = `<form data-form="ontapo-policy"><div class="fields">
      <label class="field">${code("ontapoPolicy")}<select name="mode">
        ${options.map(([value, name]) => `<option value="${value}" ${value === current.mode ? "selected" : ""}>${code(name)}</option>`).join("")}</select></label>
      <label class="check"><input type="checkbox" name="prereleases" ${current.prereleases ? "checked" : ""}> ${code("ontapoPreviews")}</label>
      </div><div>${button("save", null, "primary")}</div></form>`;
    const releases = catalog ? `<div class="line"><span class="hint">${code("ontapoChecked")} ${html(dateTime(catalog.checked))}</span>
      <span class="inline">${catalog.available ? `${code("ontapoUpdateAvailable")} <strong>${html(catalog.available)}</strong>` : code("ontapoUpToDate")}</span></div>
      <div class="fields"><label class="field">${code("ontapoVersion")}<select id="ontapo-version">
        ${catalog.releases.map((row) => `<option value="${html(row.version)}" ${row.version === selected ? "selected" : ""}>${html(row.version)}
          ${row.prerelease ? " · " + code("ontapoPreview") : ""}${row.reason ? " · " + code(row.reason) : ""}</option>`).join("")}
        </select></label><div class="actions">
        ${button("ontapoChanges", "ontapo-notes", "", chosen ? "" : "disabled")}
        ${button("ontapoInstall", "ontapo-install", "primary", chosen?.eligible && !busy && current.helper ? "" : "disabled")}
        </div></div>` : "";
    const details = notes && notes.version === selected ? `<details class="camera-reading" open>
      <summary>${code("ontapoChanges")} · ${html(notes.version)}</summary>
      <p class="hint">${code(notes.eligible ? "ontapoCompatibilityPreliminary" : "ontapo_incompatible")}
        ${notes.conflicts.length ? html(notes.conflicts.join(", ")) : ""}</p>
      ${notes.notes ? `<pre>${html(notes.notes)}</pre>` : `<p class="hint">${code("ontapoNoChangelog")}</p>
        ${notes.description ? `<pre>${html(notes.description)}</pre>` : ""}`}
      <div class="actions"><a class="btn" target="_blank" rel="noopener noreferrer" href="${html(notes.pypi)}">PyPI</a>
      ${notes.compare ? `<a class="btn" target="_blank" rel="noopener noreferrer" href="${html(notes.compare)}">${code("ontapoCompare")}</a>` : ""}</div></details>` : "";
    const log = `<details class="camera-reading"><summary>${code("ontapoHistory")}</summary>
      ${history.length ? `<ul class="timeline">${history.map((item) => `<li><span>
        ${html(dateTime(item.at))} · ${html(item.from)} → ${html(item.to)}
        ${item.reason ? `<span class="small">${code(item.reason)}</span>` : ""}</span>${status(item.state)}</li>`).join("")}</ul>`
        : `<p class="hint">${code("ontapoNoHistory")}</p>`}</details>`;
    target.innerHTML = section("ontapoManager", `<div class="stack">${detail}${policy}
      <div><p class="hint">${code("ontapoPolicyHint")}</p></div>
      <div class="actions">${button("ontapoCheck", "ontapo-check")}</div>
      ${releases}${details}${log}</div>`);
  }

  async function panel() {
    current = await api("ontapo");
    return '<div id="ontapo-settings"></div>';
  }

  function watch() {
    clearTimeout(timer);
    if (!running.has(current?.job?.state)) return;
    timer = setTimeout(async () => {
      if (!root()) return;
      try {
        current = await api("ontapo");
        draw();
      } catch {
        // The helper restarts the HTTP process. Retry while this panel exists.
      }
      watch();
    }, 3500);
  }

  function mount() {
    draw();
    watch();
  }

  async function check() {
    catalog = await api("ontapo/releases?refresh=true");
    if (!catalog.releases.some((row) => row.version === selected)) {
      selected = catalog.available || catalog.releases[0]?.version || "";
    }
    draw();
  }

  async function action(name) {
    if (name === "ontapo-check") {
      await check();
    } else if (name === "ontapo-notes") {
      notes = await api(`ontapo/notes?version=${encodeURIComponent(selected)}`);
      draw();
    } else if (name === "ontapo-install") {
      if (!confirm(`${t("ontapoConfirm")} ${current.installed} → ${selected}`)) return;
      await api("ontapo/install", "POST", {version: selected, confirmed: true});
      current = await api("ontapo");
      toast("ontapo_update_requested");
      mount();
    }
  }

  async function save(fields) {
    current = await api("ontapo/policy", "PUT", {mode: fields.mode, prereleases: fields.prereleases === "on"});
    catalog = null;
    notes = null;
    toast("saved");
    mount();
  }

  function change(event) {
    if (event.target.id !== "ontapo-version") return false;
    selected = event.target.value;
    notes = null;
    draw();
    document.querySelector("#ontapo-version")?.focus();
    return true;
  }

  return {panel, mount, action, save, change};
}
