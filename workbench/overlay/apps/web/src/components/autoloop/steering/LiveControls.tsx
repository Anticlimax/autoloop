import { useEffect, useState } from "react";
import { Square } from "lucide-react";
import { Button } from "../../ui/button";
import { newRequestId } from "../requestId";
import { useAutoLoop } from "../api";

type Run = {
  run: string;
  version: number;
  epoch: number;
  title: string;
  stopping: boolean;
  task?: string;
  can_steer?: boolean;
};

export function LiveControls({ taskKey }: { taskKey?: string } = {}) {
  const { fetch } = useAutoLoop();
  const [runs, setRuns] = useState<Run[]>([]);
  const [messages, setMessages] = useState<Record<string, string>>({});
  const [pending, setPending] = useState<string>();
  const [confirmStop, setConfirmStop] = useState<string>();
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const control = new AbortController();
    async function load() {
      try {
        const response = await fetch("/live-runs", { signal: control.signal, cache: "no-store" });
        if (response.ok) {
          const active: Run[] = await response.json();
          if (!control.signal.aborted)
            setRuns(taskKey ? active.filter((run) => run.task === taskKey) : active);
        }
      } catch {
        // Keep the existing list while the console reconnects.
      }
    }
    void load();
    const timer = window.setInterval(load, 2000);
    return () => {
      control.abort();
      window.clearInterval(timer);
    };
  }, [fetch, taskKey]);

  async function send(run: Run, action: "steer" | "stop") {
    if (pending || run.stopping || (action === "steer" && !messages[run.run]?.trim())) return;
    setPending(run.run);
    try {
      const response = await fetch("/live-runs/" + encodeURIComponent(run.run), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          version: run.version,
          epoch: run.epoch,
          action,
          key: newRequestId().replaceAll("-", ""),
          message: action === "steer" ? messages[run.run] : "",
        }),
      });
      if (!response.ok) throw new Error();
      if (action === "stop") {
        setConfirmStop(undefined);
        setRuns((items) =>
          items.map((item) => (item.run === run.run ? { ...item, stopping: true } : item)),
        );
      } else setMessages((items) => ({ ...items, [run.run]: "" }));
      setNotice(action === "steer" ? "已提交补充说明" : "已请求急停，请查看任务的执行状态。");
    } catch {
      setNotice("未能提交。请以当前执行状态为准。");
    } finally {
      setPending(undefined);
    }
  }

  if (!runs.length && !notice) return null;
  return (
    <section aria-label="执行控制">
      {runs.map((run) => (
        <form
          className="surface decision-card"
          key={run.run}
          onSubmit={(event) => {
            event.preventDefault();
            void send(run, "steer");
          }}
        >
          <h2>{run.title}</h2>
          {run.can_steer !== false && (
            <>
              <label>
                补充给执行者
                <input
                  value={messages[run.run] ?? ""}
                  maxLength={3000}
                  disabled={run.stopping}
                  onChange={(event) => setMessages({ ...messages, [run.run]: event.target.value })}
                />
              </label>
              <button
                className="outline-button"
                disabled={run.stopping || !!pending || !messages[run.run]?.trim()}
              >
                提交
              </button>
            </>
          )}
          {run.stopping ? (
            <p role="status">正在停止</p>
          ) : confirmStop === run.run ? (
            <div className="live-stop-confirm">
              <p>确认急停本次执行？</p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!!pending}
                onClick={() => setConfirmStop(undefined)}
              >
                返回
              </Button>
              <Button
                type="button"
                variant="destructive"
                data-autoloop-stop="confirm"
                size="sm"
                disabled={!!pending}
                onClick={() => void send(run, "stop")}
              >
                确认急停本次执行
              </Button>
            </div>
          ) : (
            <Button
              type="button"
              variant="destructive-outline"
              data-autoloop-stop="trigger"
              size="sm"
              disabled={!!pending}
              onClick={() => setConfirmStop(run.run)}
            >
              <Square aria-hidden="true" /> 急停本次执行
            </Button>
          )}
        </form>
      ))}
      {notice && <p role="status">{notice}</p>}
    </section>
  );
}
