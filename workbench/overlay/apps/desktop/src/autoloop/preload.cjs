const { contextBridge, ipcRenderer } = require("electron");

ipcRenderer.on("autoloop:titlebar-state", (_event, fullscreen, inset) => {
  const root = document.documentElement;
  root.toggleAttribute("data-autoloop-fullscreen", fullscreen);
  root.style.setProperty("--autoloop-controls-inset", inset + "px");
});

contextBridge.exposeInMainWorld("autoLoopDesktop", {
  files: (task) => ipcRenderer.invoke("autoloop:files", task),
  file: (task, index, action) => ipcRenderer.invoke("autoloop:file", task, index, action),
});

contextBridge.exposeInMainWorld("autoLoopReminders", {
  read: () => ipcRenderer.invoke("autoloop:reminders"),
  set: (enabled) => ipcRenderer.invoke("autoloop:reminders", enabled),
  openSettings: () => ipcRenderer.invoke("autoloop:notification-settings"),
  onChange: (listener) => {
    const receive = (_event, state) => listener(state);
    ipcRenderer.on("autoloop:reminders-changed", receive);
    return () => ipcRenderer.removeListener("autoloop:reminders-changed", receive);
  },
});

// Older workbench snapshots still render browser controls. Route those controls to the app
// until the workbench deployed at the stable port supports the native reminders bridge.
if (location.protocol === "http:" && window.top === window) {
  localStorage.removeItem("autoloop-reminders");
  let state;

  function updateLegacyControls() {
    if (!state || location.pathname !== "/autoloop") return;
    const status = !state.supported ? "不可用" : state.enabled ? "已开启" : "未开启";
    function setText(node, value) {
      if (node && node.textContent !== value) node.textContent = value;
    }
    for (const link of document.querySelectorAll(
      '.autoloop-shell a[aria-label^="浏览器提醒"], .autoloop-shell a[data-autoloop-legacy-bell]',
    )) {
      link.setAttribute("data-autoloop-legacy-bell", "");
      link.setAttribute("aria-label", "macOS 通知：" + status);
      setText(link.querySelector("span"), "macOS 通知");
      setText(link.querySelector("small"), status);
    }
    const row = document.querySelector(
      ".autoloop-shell .reminder-row:not([data-autoloop-reminder])",
    );
    if (!row) return;
    setText(row.querySelector("span"), "macOS 通知：" + status);
    const toggle = row.querySelector("button");
    toggle?.setAttribute("data-autoloop-legacy-toggle", "");
    toggle?.removeAttribute("aria-expanded");
    setText(toggle, state.supported ? (state.enabled ? "关闭" : "开启") : "系统通知设置");
    const help = row.parentElement?.querySelector(".reminder-help");
    if (help) help.hidden = true;
  }

  function receive(next) {
    state = next;
    updateLegacyControls();
  }

  const observer = new MutationObserver(updateLegacyControls);
  function updateRoute() {
    observer.disconnect();
    if (location.pathname !== "/autoloop") return;
    observer.observe(document.body, { childList: true, subtree: true });
    void ipcRenderer.invoke("autoloop:reminders").then(receive, () => {});
  }

  window.addEventListener(
    "DOMContentLoaded",
    () => {
      updateRoute();
      window.navigation?.addEventListener("currententrychange", updateRoute);
    },
    { once: true },
  );
  ipcRenderer.on("autoloop:reminders-changed", (_event, next) => receive(next));
  document.addEventListener(
    "click",
    (event) => {
      if (!state || location.pathname !== "/autoloop") return;
      if (
        !(event.target instanceof Element) ||
        !event.target.closest("[data-autoloop-legacy-toggle]")
      )
        return;
      event.preventDefault();
      event.stopImmediatePropagation();
      const request = state.supported
        ? ipcRenderer.invoke("autoloop:reminders", !state.enabled).then(receive)
        : ipcRenderer.invoke("autoloop:notification-settings");
      void request.catch(() => {});
    },
    true,
  );
}
