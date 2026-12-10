const { app, BrowserWindow, Menu, Notification, dialog, ipcMain, shell } = require("electron");
const fs = require("node:fs");
const files = require("node:fs/promises");
const path = require("node:path");
const { createHash } = require("node:crypto");
const macosTitleBar = require("../window/macos-titlebar.json");
const titleBarCss = fs.readFileSync(path.join(__dirname, "titlebar.css"), "utf8");

const name = "AutoLoop";
app.setName(name);
app.setPath("userData", path.join(app.getPath("appData"), name));

const formal = { workbench: "http://127.0.0.1:8770", engine: "http://127.0.0.1:8765" };
const preview = /^--autoloop-preview=(\d{4,5}),(\d{4,5})$/;
const previewPorts = process.argv.map((arg) => preview.exec(arg)).find(Boolean);
const origins = previewPorts
  ? {
      workbench: "http://127.0.0.1:" + previewPorts[1],
      engine: "http://127.0.0.1:" + previewPorts[2],
    }
  : formal;
if (previewPorts) {
  app.setPath("userData", path.join(app.getPath("appData"), name, "preview", previewPorts[1]));
}

const home = new URL("/autoloop", origins.workbench);
const stateFile = path.join(app.getPath("userData"), "workspace.json");
const key = /^[\w-]{1,128}$/;
const route = /^\/[\w-]+\/[\w-]+$/;
const imageTypes = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
};
const activeNotifications = new Map();
const approved = new Set();
let window;
let polling = false;
let lastFailure;
let state = {};
try {
  state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
} catch (error) {
  if (error.code !== "ENOENT") console.warn("AutoLoop workspace state:", error.message);
}
const seen = new Set(Array.isArray(state.seen) ? state.seen : []);

function persist() {
  try {
    fs.mkdirSync(path.dirname(stateFile), { recursive: true, mode: 0o700 });
    fs.writeFileSync(
      stateFile + ".tmp",
      JSON.stringify({ ...state, seen: [...seen].slice(-2000) }),
      { mode: 0o600 },
    );
    fs.renameSync(stateFile + ".tmp", stateFile);
  } catch (error) {
    console.warn("AutoLoop workspace state:", error.message);
  }
}

function localUrl(value) {
  try {
    const url = new URL(value);
    return url.origin === home.origin && !url.username && !url.password ? url : undefined;
  } catch {
    return undefined;
  }
}

function remember(value) {
  const url = localUrl(value);
  if (!url || (url.pathname !== "/autoloop" && !route.test(url.pathname))) return;
  state.location = url.pathname + url.search + url.hash;
  if (url.pathname === "/autoloop") state.board = state.location;
  persist();
}

function show(destination) {
  if (window) {
    if (destination) void load(destination);
    window.show();
    window.focus();
    return;
  }
  window = new BrowserWindow({
    title: name,
    width: 1400,
    height: 930,
    minWidth: 820,
    minHeight: 600,
    titleBarStyle: "hiddenInset",
    trafficLightPosition: {
      x: macosTitleBar.buttonLeft,
      y: macosTitleBar.height / 2 - macosTitleBar.buttonRadius,
    },
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  window.on("page-title-updated", (event) => event.preventDefault());
  const current = window;
  const contents = current.webContents;
  const syncTitleBar = () => {
    const zoom = contents.getZoomFactor();
    const fullscreen = current.isFullScreen();
    if (!fullscreen) {
      current.setWindowButtonPosition({
        x: macosTitleBar.buttonLeft,
        y: Math.round((macosTitleBar.height * zoom) / 2 - macosTitleBar.buttonRadius),
      });
    }
    contents.send("autoloop:titlebar-state", fullscreen, macosTitleBar.controlsInset / zoom);
  };
  contents.on("dom-ready", () => {
    void contents.insertCSS(titleBarCss).catch((error) => {
      console.warn("AutoLoop window appearance:", error.message);
    });
    syncTitleBar();
  });
  contents.on("zoom-changed", syncTitleBar);
  current.on("enter-full-screen", syncTitleBar);
  current.on("leave-full-screen", syncTitleBar);
  const permitsNotification = (sender, permission, details, requestingOrigin) =>
    sender === contents &&
    permission === "notifications" &&
    details.isMainFrame &&
    localUrl(details.requestingUrl || requestingOrigin) !== undefined;
  contents.session.setPermissionRequestHandler((sender, permission, callback, details) =>
    callback(permitsNotification(sender, permission, details)),
  );
  contents.session.setPermissionCheckHandler((sender, permission, origin, details) =>
    permitsNotification(sender, permission, details, origin),
  );
  contents.setWindowOpenHandler(({ url }) => {
    if (localUrl(url)) void load(url);
    else if (url.startsWith("https://") || url.startsWith("http://")) void shell.openExternal(url);
    return { action: "deny" };
  });
  contents.on("will-navigate", (event, url) => {
    if (!localUrl(url)) event.preventDefault();
  });
  contents.on("will-redirect", (event, url) => {
    if (!localUrl(url)) event.preventDefault();
  });
  contents.on("did-navigate", (_event, url) => remember(url));
  contents.on("did-navigate-in-page", (_event, url, mainFrame) => {
    if (mainFrame) remember(url);
  });
  window.on("closed", () => {
    window = undefined;
  });
  void load(destination ?? new URL(state.location || home.pathname, home).href);
}

async function load(value) {
  const target = localUrl(value);
  const current = window;
  if (!target || !current) return;
  try {
    await pair(current.webContents.session);
    await current.loadURL(target.href);
    lastFailure = undefined;
  } catch (error) {
    if (current.isDestroyed() || error.code === "ERR_ABORTED") return;
    lastFailure = target.href;
    const html =
      '<meta charset="utf-8"><title>AutoLoop</title><main style="font:16px system-ui;margin:5rem"><h1>暂时无法打开 AutoLoop 工作台</h1><p>请确认本机工作台服务已恢复。恢复后从菜单选择「重新连接工作台」。</p></main>';
    await current
      .loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html))
      .catch(() => {});
  }
}

async function pair(session) {
  const provision = path.join(app.getPath("userData"), "pairing.json");
  let info;
  try {
    info = await files.lstat(provision);
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw error;
  }
  if (!info.isFile() || info.mode & 0o077 || info.uid !== process.getuid() || info.size > 16384) {
    throw Error("AutoLoop 配对文件须由当前用户独占");
  }
  const { credential } = JSON.parse(await files.readFile(provision, "utf8"));
  const response = await session.fetch(home.origin + "/api/auth/browser-session", {
    method: "POST",
    credentials: "include",
    redirect: "error",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ credential }),
    signal: AbortSignal.timeout(6000),
  });
  if (response.ok) await files.unlink(provision);
  else if (response.status >= 400 && response.status < 500) {
    await files.unlink(provision);
  }
}

async function engine(endpoint) {
  const response = await fetch(origins.engine + "/api/" + endpoint, {
    redirect: "error",
    signal: AbortSignal.timeout(6000),
  });
  if (!response.ok) throw Error("Engine HTTP " + response.status);
  return response.json();
}

function reminderState() {
  return { enabled: state.taskNotifications !== false, supported: Notification.isSupported() };
}

function setReminders(enabled) {
  if (reminderState().enabled !== enabled) {
    state.taskNotifications = enabled;
    if (enabled) state.activitySince = Date.now();
    persist();
    if (!enabled) {
      for (const [id, notification] of activeNotifications) {
        if (id.startsWith("test:")) continue;
        activeNotifications.delete(id);
        notification.close();
      }
    } else {
      void poll();
    }
  }
  const result = reminderState();
  const toggle = Menu.getApplicationMenu()?.getMenuItemById("task-notifications");
  if (toggle) toggle.checked = result.enabled;
  window?.webContents.send("autoloop:reminders-changed", result);
  return result;
}

function openNotificationSettings() {
  return shell.openExternal("x-apple.systempreferences:com.apple.Notifications-Settings.extension");
}

function showNotification(id, destination, title, body) {
  if (!Notification.isSupported() || seen.has(id) || activeNotifications.has(id)) return;
  const notification = new Notification({ title, body: String(body || "").slice(0, 220) });
  notification.on("click", () => show(destination));
  notification.on("close", () => activeNotifications.delete(id));
  notification.on("failed", () => activeNotifications.delete(id));
  notification.on("show", () => {
    if (!id.startsWith("test:")) {
      seen.add(id);
      persist();
    }
  });
  activeNotifications.set(id, notification);
  notification.show();
}

function notify(id, slug, task, title, body) {
  if (!key.test(slug ?? "") || !key.test(task ?? "")) return;
  showNotification(id, new URL("#/projects/" + slug + "/" + task, home).href, title, body);
}

let engineStatus = "正在连接 AutoLoop Engine…";

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const [activity, inbox] = await Promise.all([engine("activity?limit=100"), engine("inbox")]);
    if (!Array.isArray(activity.events) || !Array.isArray(inbox.items)) {
      throw Error("Engine 响应与当前 AutoLoop.app 不兼容，请检查工作台与 Engine 的发布版本。");
    }
    engineStatus = "AutoLoop Engine 已连接";
    const now = Date.now();
    const since = state.activitySince ?? now;
    const titles = { failed: "任务失败", merge_failed: "任务失败", review_pending: "任务待验收" };
    const remindersEnabled = reminderState().enabled;
    for (const row of remindersEnabled ? activity.events.slice().reverse() : []) {
      if (row.event_id && titles[row.type] && Date.parse(row.occurred_at) >= since) {
        notify(
          "event:" + row.event_id,
          row.project_slug,
          row.task_key,
          titles[row.type],
          row.task_title || row.title,
        );
      }
    }
    for (const item of remindersEnabled ? inbox.items : []) {
      if (item.gate_id)
        notify(
          "gate:" + item.gate_id,
          item.project_slug,
          item.task_key,
          "任务待批准",
          item.task_title || item.title,
        );
    }
    if (!state.activitySince || !state.engineConnected) {
      state.activitySince ??= now;
      state.engineConnected = true;
      persist();
    }
  } catch (error) {
    if (state.engineConnected !== false)
      console.warn("AutoLoop Engine 暂不可用，将自动重连。", error.message);
    engineStatus = error.message.includes("不兼容")
      ? error.message
      : "AutoLoop Engine 暂不可用。服务恢复后会自动重连。";
    state.engineConnected = false;
  } finally {
    polling = false;
  }
}

function safeFrame(event) {
  return (
    window &&
    event.sender === window.webContents &&
    event.senderFrame === event.sender.mainFrame &&
    localUrl(event.senderFrame.url)?.pathname === "/autoloop"
  );
}

ipcMain.handle("autoloop:reminders", (event, enabled) => {
  if (!safeFrame(event)) throw Error("当前页面无权配置桌面通知");
  if (enabled === undefined) return reminderState();
  if (typeof enabled !== "boolean") throw Error("无效的通知设置");
  return setReminders(enabled);
});

ipcMain.handle("autoloop:notification-settings", (event) => {
  if (!safeFrame(event)) throw Error("当前页面无权打开通知设置");
  return openNotificationSettings();
});

async function taskFiles(event, task) {
  if (!safeFrame(event) || typeof task !== "string" || !key.test(task))
    throw Error("当前页面无权读取交付文件");
  const response = await event.sender.session.fetch(home.origin + "/api/autoloop/tasks/" + task, {
    credentials: "include",
    redirect: "error",
    signal: AbortSignal.timeout(6000),
  });
  if (!response.ok) throw Error("无法读取任务交付记录（HTTP " + response.status + "）");
  const data = await response.json();
  if (data.task?.task_key !== task && data.task?.task_number !== task)
    throw Error("任务记录已变化，请刷新");
  const execution = data.execution;
  if (!execution) return [];
  const output = execution.message?.preview;
  const candidates = [execution.evidence];
  if (typeof output === "string") {
    for (const match of output.matchAll(
      /\]\(<?(file:\/\/\/[^)>\n]+|\/[^)>\n]+)>?(?:\s+"[^"]*")?\)|`(\/[^\n`]+)`/g,
    )) {
      candidates.push(match[1] || match[2]);
    }
  }
  const unique = new Set();
  for (const candidate of candidates) {
    if (typeof candidate !== "string" || candidate.length > 4096) continue;
    let value = candidate.trim();
    try {
      if (value.startsWith("file://")) value = require("node:url").fileURLToPath(value);
      else if (value.startsWith("/")) value = decodeURIComponent(value);
    } catch {
      continue;
    }
    if (path.isAbsolute(value)) unique.add(path.normalize(value));
  }
  return [...unique].slice(0, 30).map((filename) => ({
    id: createHash("sha256").update(filename).digest("hex"),
    filename,
    image: imageTypes[path.extname(filename).toLowerCase()],
  }));
}

async function regularFile(filename) {
  try {
    const real = await files.realpath(filename);
    if (real !== filename) return { reason: "路径指向其他位置，请使用原文件路径" };
    const stat = await files.stat(real);
    if (!stat.isFile()) return { reason: "路径指向目录或其他非普通文件" };
    return { size: stat.size };
  } catch (error) {
    return {
      reason:
        error.code === "ENOENT" ? "文件不存在，可能已移动或工作树已清理" : "本机无法访问该文件",
    };
  }
}

ipcMain.handle("autoloop:files", async (event, task) =>
  Promise.all(
    (await taskFiles(event, task)).map(async ({ id, filename, image }) => ({
      id,
      name: path.basename(filename),
      image: Boolean(image),
      reason: (await regularFile(filename)).reason,
    })),
  ),
);
ipcMain.handle("autoloop:file", async (event, task, id, action) => {
  if (
    typeof id !== "string" ||
    !/^[a-f0-9]{64}$/.test(id) ||
    !["preview", "open", "reveal"].includes(action)
  )
    throw Error("无效的文件操作");
  const file = (await taskFiles(event, task)).find((item) => item.id === id);
  if (!file) throw Error("交付文件记录已变化，请刷新");
  const { filename, image } = file;
  const checked = await regularFile(filename);
  if (checked.reason) throw Error(checked.reason);
  if (!approved.has(filename)) {
    const { response } = await dialog.showMessageBox(window, {
      type: "question",
      message: "允许 AutoLoop 访问这个交付文件？",
      detail: filename,
      buttons: ["取消", "允许"],
      defaultId: 1,
      cancelId: 0,
      noLink: true,
    });
    if (response !== 1) return null;
    approved.add(filename);
  }
  if (!safeFrame(event)) throw Error("当前页面已离开工作台");
  const rechecked = await regularFile(filename);
  if (rechecked.reason) throw Error(rechecked.reason);
  if (action === "preview") {
    if (!image || rechecked.size > 20 * 1024 * 1024) throw Error("仅可预览 20 MB 以内的截图");
    const handle = await files.open(
      filename,
      fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK,
    );
    try {
      const bytes = Buffer.alloc(rechecked.size);
      const { bytesRead } = await handle.read(bytes);
      return "data:" + image + ";base64," + bytes.subarray(0, bytesRead).toString("base64");
    } finally {
      await handle.close();
    }
  }
  if (action === "reveal") shell.showItemInFolder(filename);
  else {
    const error = await shell.openPath(filename);
    if (error) throw Error(error);
  }
  return null;
});

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => show());
  app.on("activate", () => show());
  app.on("window-all-closed", () => {});
  void app.whenReady().then(() => {
    Menu.setApplicationMenu(
      Menu.buildFromTemplate([
        { role: "appMenu" },
        { role: "editMenu" },
        {
          label: "工作台",
          submenu: [
            {
              label: "返回工作台",
              accelerator: "Command+[",
              click: () => {
                const history = window?.webContents.navigationHistory;
                if (history?.canGoBack()) history.goBack();
                else show(new URL(state.board || home.pathname, home).href);
              },
            },
            {
              label: "打开工作台",
              accelerator: "Command+Shift+L",
              click: () => show(new URL(state.board || home.pathname, home).href),
            },
            {
              label: "重新连接工作台",
              accelerator: "Command+R",
              click: () => {
                show(lastFailure || window?.webContents.getURL() || home.href);
                void poll();
              },
            },
            {
              label: "连接状态",
              click: () => {
                void dialog.showMessageBox({
                  type: "info",
                  message: engineStatus,
                  detail: home.origin,
                });
              },
            },
            { role: "close" },
          ],
        },
        {
          label: "通知",
          submenu: [
            {
              id: "task-notifications",
              label: "任务通知",
              type: "checkbox",
              checked: reminderState().enabled,
              enabled: reminderState().supported,
              click: (item) => setReminders(item.checked),
            },
            {
              label: "发送测试通知",
              enabled: reminderState().supported,
              click: () =>
                showNotification(
                  "test:" + Date.now(),
                  new URL(state.board || home.pathname, home).href,
                  "AutoLoop 测试通知",
                  "点击此通知，回到 AutoLoop 工作台。",
                ),
            },
            {
              label: "打开系统通知设置…",
              click: () => void openNotificationSettings().catch(console.warn),
            },
          ],
        },
        { role: "windowMenu" },
      ]),
    );
    show();
    void poll();
    setInterval(() => void poll(), 12000);
  });
}
