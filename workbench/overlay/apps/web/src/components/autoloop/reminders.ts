import { useEffect, useState } from "react";
import { poll } from "./activityFeed";
import { activityStorageKey, useAutoLoop, RequestError } from "./api";

interface DesktopReminderState {
  enabled: boolean;
  supported: boolean;
}

declare global {
  interface Window {
    autoLoopReminders?: {
      read(): Promise<DesktopReminderState>;
      set(enabled: boolean): Promise<DesktopReminderState>;
      openSettings(): Promise<void>;
      onChange(listener: (state: DesktopReminderState) => void): () => void;
    };
  }
}

type ReminderStatus = "off" | "on" | "blocked" | "unsupported";
const preference = "autoloop-reminders";

function openNotificationHistory(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("autoloop-reminders", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("sent");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

// The unique key is reserved in one transaction across tabs of this browser origin.
async function reserveNotification(root: string, id: string) {
  const store = await openNotificationHistory();
  try {
    return await new Promise<boolean>((resolve, reject) => {
      const tx = store.transaction("sent", "readwrite");
      const add = tx.objectStore("sent").add(true, activityStorageKey(root, id));
      tx.oncomplete = () => resolve(true);
      tx.onabort = () =>
        add.error?.name === "ConstraintError" ? resolve(false) : reject(tx.error);
    });
  } finally {
    store.close();
  }
}

function allowed() {
  return (
    typeof Notification !== "undefined" &&
    Notification.permission === "granted" &&
    localStorage.getItem(preference) === "true"
  );
}

export function useReminders(
  demo: boolean,
  confirm: (message: string) => void,
  connected: boolean,
) {
  const { apiRoot, api } = useAutoLoop();
  const desktop = demo ? undefined : window.autoLoopReminders;
  const [desktopState, setDesktopState] = useState<DesktopReminderState>();
  const watermark = activityStorageKey(apiRoot, "reminder-watermark");
  const [enabled, setEnabled] = useState(
    () => !demo && localStorage.getItem(preference) === "true",
  );
  const [permission, setPermission] = useState(() =>
    typeof Notification === "undefined" ? undefined : Notification.permission,
  );
  const [help, setHelp] = useState(false);

  // oxlint-disable-next-line t3code/no-unreasoned-state-sync -- syncs the app-owned notification preference
  useEffect(() => {
    if (!desktop) return;
    let active = true;
    const unsubscribe = desktop.onChange(setDesktopState);
    void desktop.read().then(
      (state) => {
        if (active) setDesktopState(state);
      },
      () => {
        if (active) setDesktopState({ enabled: false, supported: false });
      },
    );
    return () => {
      active = false;
      unsubscribe();
    };
  }, [desktop]);

  useEffect(() => {
    if (demo || desktop) return;
    let active = true;
    let permissionState: PermissionStatus;
    function update() {
      if (!active) return;
      setEnabled(localStorage.getItem(preference) === "true");
      if (typeof Notification !== "undefined") setPermission(Notification.permission);
    }
    window.addEventListener("focus", update);
    window.addEventListener("storage", update);
    navigator.permissions
      ?.query({ name: "notifications" })
      .then((state) => {
        if (!active) return;
        permissionState = state;
        state.addEventListener("change", update);
        update();
      })
      .catch(() => {});
    return () => {
      active = false;
      window.removeEventListener("focus", update);
      window.removeEventListener("storage", update);
      permissionState?.removeEventListener("change", update);
    };
  }, [demo, desktop]);

  useEffect(() => {
    if (demo || desktop || !connected) return;
    const ctrl = new AbortController();
    let busy = false;
    async function refresh() {
      if (busy || ctrl.signal.aborted) return;
      busy = true;
      try {
        let after = sessionStorage.getItem(watermark) || undefined;
        let more: boolean;
        do {
          const page = await api.activity("", after === undefined ? {} : { after }, ctrl.signal);
          if (ctrl.signal.aborted || !page.next_after) return;
          if (after && allowed()) {
            for (const event of page.events) {
              if (ctrl.signal.aborted || !allowed()) break;
              if (!event.notify_eligible || event.urgency !== "urgent") continue;
              const claimed = await reserveNotification(apiRoot, event.event_id);
              if (!claimed || ctrl.signal.aborted || !allowed()) continue;
              const title = event.title || "项目需要关注";
              const body = [event.project_name, event.task_title].filter(Boolean).join(" · ");
              void new Notification(title, { body, tag: event.event_id });
            }
          }
          more = Boolean(after && page.has_more);
          after = page.next_after;
          sessionStorage.setItem(watermark, after);
        } while (more && !ctrl.signal.aborted);
      } catch (error) {
        if (!ctrl.signal.aborted && error instanceof RequestError && error.status === 410) {
          sessionStorage.removeItem(watermark);
        }
      } finally {
        busy = false;
      }
    }
    const stop = poll(() => {
      void refresh();
    });
    void refresh();
    return () => {
      ctrl.abort();
      stop();
    };
  }, [api, apiRoot, connected, demo, desktop, watermark]);

  const status: ReminderStatus = desktop
    ? desktopState?.supported === false
      ? "unsupported"
      : desktopState?.enabled
        ? "on"
        : "off"
    : demo
      ? enabled
        ? "on"
        : "off"
      : permission === undefined
        ? "unsupported"
        : permission === "denied"
          ? "blocked"
          : permission === "granted" && enabled
            ? "on"
            : "off";

  function openSettings() {
    void desktop?.openSettings().catch(() => confirm("请在 macOS 系统设置中打开 AutoLoop 通知。"));
  }

  async function toggle() {
    if (desktop) {
      if (status === "unsupported") {
        openSettings();
        return;
      }
      const state = await desktop.set(status !== "on").catch(() => undefined);
      if (state) {
        setDesktopState(state);
        confirm(state.enabled ? "AutoLoop 的 macOS 任务通知已开启" : "AutoLoop 的任务通知已关闭");
      } else {
        confirm("暂时无法保存 AutoLoop 的通知设置");
      }
      return;
    }
    if (status === "blocked" || status === "unsupported") {
      setHelp(!help);
      return;
    }
    if (status === "on") {
      if (!demo) localStorage.setItem(preference, "false");
      setEnabled(false);
      return;
    }
    if (!demo) {
      try {
        const granted = await Notification.requestPermission();
        setPermission(granted);
        if (granted !== "granted") return;
        localStorage.setItem(preference, "true");
      } catch {
        setPermission("denied");
        return;
      }
    }
    setEnabled(true);
    confirm(demo ? "演示提醒已开启" : "浏览器提醒已开启，只提醒紧急事项");
  }
  return { status, help, toggle, native: desktop !== undefined, openSettings };
}

export type Reminders = ReturnType<typeof useReminders>;
