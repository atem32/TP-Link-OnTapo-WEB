export function bridgeUpdates({api, t, html, section, button, toast}) {
  const panel = () => document.querySelector("#bridge-update");
  const code = (key) => html(t(key));
  let current = null;
  let timer;
  let watchingSince = 0;

  function draw() {
    const target = panel();
    if (!target || !current) return;
    const busy = current.state === "running";
    const line = (name, value) => `<div class="line"><span>${code(name)}</span><strong>${html(value || "—")}</strong></div>`;
    const status = code("bridgeUpdate_" + current.state);
    target.innerHTML = section("bridgeUpdateManager", `<div class="stack">
      ${line("bridgeUpdateInstalled", current.current)}
      ${line("bridgeUpdatePrevious", current.previous)}
      ${line("bridgeUpdateAvailable", current.available)}
      <p class="hint" role="status">${status}${current.error ? " · " + html(t(current.error)) : ""}</p>
      ${current.source ? line("bridgeUpdateSource", t("bridgeUpdateSource_" + current.source)) : ""}
      ${current.notes ? `<details class="camera-reading" open><summary>${code("bridgeUpdateNotes")}</summary><pre>${html(current.notes)}</pre></details>` : ""}
      ${current.helper === false ? `<p class="hint">${code("bridgeUpdate_unavailable")}</p>` : ""}
      <p class="hint">${code("bridgeUpdateWarning")}</p>
      <details class="camera-reading"><summary>${code("bridgeUpdateOffline")}</summary><p class="hint">${code("bridgeUpdateOfflineHelp")}</p></details>
      <div class="actions">
        ${button("bridgeUpdateCheck", "bridge-check", "", busy || current.helper === false ? "disabled" : "")}
        ${button("bridgeUpdateInstall", "bridge-update", "primary", busy || current.helper === false || !current.available || !current.nonce ? "disabled" : "")}
        ${button("bridgeUpdateRollback", "bridge-rollback", "danger", busy || current.helper === false || !current.previous || !current.nonce ? "disabled" : "")}
      </div>
      </div>`);
  }

  async function status() {
    current = await api("bridge/update");
  }
  async function content() {
    try { await status(); }
    catch {
      current = {state: "unavailable"};
    }
    return '<div id="bridge-update"></div>';
  }

  function watch() {
    clearTimeout(timer);
    if (current?.state !== "running" || !panel()) { watchingSince = 0; return; }
    if (!watchingSince) watchingSince = Date.now();
    const mounted = panel();
    timer = setTimeout(async () => {
      if (panel() !== mounted) return;
      try {
        const result = await api("bridge/update");
        if (panel() !== mounted) return;
        // The socket may briefly be unavailable during the app restart.
        if (result.helper !== false && result.state !== "unavailable") current = result;
      } catch { /* Retry without repeating any update action. */ }
      if (panel() !== mounted) return;
      if (current?.state === "running" && Date.now() - watchingSince > 15 * 60 * 1000) {
        current = {...current, state: "unavailable", helper: false};
      }
      draw();
      watch();
    }, 3500);
  }

  function mount() {
    draw();
    watch();
  }

  async function action(name) {
    if (name === "bridge-check") {
      const result = await api("bridge/update/check", "POST", {});
      current = result;
      mount();
      return;
    }
    if (!["bridge-update", "bridge-rollback"].includes(name) || !current) return;
    const action = name === "bridge-update" ? "update" : "rollback";
    const version = action === "update" ? current.available : current.previous;
    if (!version || !current.nonce || current.helper === false || current.state === "running") return;
    if (!confirm(`${t(action === "update" ? "bridgeUpdateConfirm" : "bridgeRollbackConfirm")} ${current.current} → ${version}`)) return;
    try {
      current = await api("bridge/update/action", "POST", {
        action, version, confirmed: true, nonce: current.nonce,
      });
      toast("bridgeUpdateRequested");
      mount();
    } catch (error) {
      // The service may have shut down immediately after accepting the job.
      // Poll the root-owned durable status rather than repeating the request.
      if (error.message !== "network") throw error;
      current = {...current, state: "running"};
      mount();
    }
  }

  return {content, mount, action};
}
