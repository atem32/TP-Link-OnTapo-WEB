export function browserApp({t, html, button, section}) {
  let prompt;
  let update = false;
  const standalone = () => matchMedia("(display-mode: standalone)").matches || navigator.standalone;

  function mount() {
    const install = document.querySelector("#pwa-install");
    const hint = document.querySelector("#pwa-install-hint");
    if (install && hint) {
      install.hidden = !prompt || standalone();
      hint.textContent = t(standalone() ? "pwaInstalled" : !window.isSecureContext ? "pwaSecure" : "pwaHelp");
    }
    const notice = document.querySelector("#pwa-update");
    notice.hidden = !update;
    if (update) notice.innerHTML = `<span>${html(t("pwaUpdate"))}</span>${button("reloadApp", "pwa-reload")}`;
  }

  function start() {
    window.addEventListener("beforeinstallprompt", (event) => {
      event.preventDefault();
      prompt = event;
      mount();
    });
    window.addEventListener("appinstalled", () => { prompt = undefined; mount(); });
    if (!window.isSecureContext || !("serviceWorker" in navigator)) return;
    let controlled = Boolean(navigator.serviceWorker.controller);
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      if (controlled) { update = true; mount(); }
      controlled = true;
    });
    navigator.serviceWorker.register("/sw.js", {updateViaCache: "none"}).then((registration) => {
      let checked = Date.now();
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden && Date.now() - checked > 60_000) {
          checked = Date.now();
          registration.update().catch(() => {});
        }
      });
    }).catch(() => {});
  }

  async function action(name) {
    if (name === "pwa-reload") location.reload();
    if (name === "pwa-install" && prompt) {
      const event = prompt;
      prompt = undefined;
      try { await event.prompt(); } finally { mount(); }
    }
  }

  return {
    start, mount, action,
    panel: () => section("pwa", `<p class="hint" id="pwa-install-hint"></p>
      ${button("installApp", "pwa-install", "primary", 'id="pwa-install" hidden')}`),
  };
}
