import { NetworkIcon } from "lucide-react";
import { useEffect, useState } from "react";
import { useConnectedEnvironmentIds, usePrimaryEnvironmentId } from "../../state/environments";
import { autoLoopFetch, autoLoopJson } from "./transport";

export function AutoLoopSidebarIcon() {
  const primary = usePrimaryEnvironmentId();
  const connected = useConnectedEnvironmentIds();
  const id = primary ?? connected[0];
  const [pending, setPending] = useState(0);
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    const fetch = autoLoopFetch(id);
    async function read() {
      if (document.visibilityState !== "visible") return;
      try {
        const data = await autoLoopJson<{ summary: { pending_decisions: number } }>(
          fetch,
          "/overview",
          undefined,
          controller.signal,
        );
        if (!controller.signal.aborted) setPending(data.summary.pending_decisions);
      } catch {
        if (!controller.signal.aborted) setPending(0);
      }
    }
    void read();
    const timer = window.setInterval(() => void read(), 30_000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [id]);
  return (
    <span
      className="relative inline-flex size-4"
      aria-label={pending ? `${pending} 件待拍板` : undefined}
    >
      <NetworkIcon className="size-4" />
      {pending > 0 && (
        <span className="absolute -right-1 -top-1 size-2 rounded-full bg-destructive ring-1 ring-sidebar" />
      )}
    </span>
  );
}
