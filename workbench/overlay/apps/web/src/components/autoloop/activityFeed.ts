import { useEffect, useRef, useState } from "react";
import { activityStorageKey, useAutoLoop, RequestError } from "./api";
import type { ActivityEvent } from "./model";

const pollInterval = 3000;

export function poll(refresh: () => void) {
  const timer = window.setInterval(refresh, pollInterval);
  window.addEventListener("focus", refresh);
  document.addEventListener("visibilitychange", refresh);
  return () => {
    window.clearInterval(timer);
    window.removeEventListener("focus", refresh);
    document.removeEventListener("visibilitychange", refresh);
  };
}

function compareTime(a: ActivityEvent, b: ActivityEvent) {
  const remainder = (date: string) => Number("0." + (date.match(/\.\d{3}(\d+)/)?.[1] ?? "0"));
  return (
    Date.parse(b.occurred_at) - Date.parse(a.occurred_at) ||
    remainder(b.occurred_at) - remainder(a.occurred_at)
  );
}

function combine(events: ActivityEvent[]) {
  const ordered = new Map<string, ActivityEvent>();
  for (const event of events) if (!ordered.has(event.event_id)) ordered.set(event.event_id, event);
  return [...ordered.values()].sort(compareTime);
}

export type ActivityRound = { latest: ActivityEvent; steps: ActivityEvent[] };

export function activityRounds(events: readonly ActivityEvent[]): ActivityRound[] {
  const byTask = new Map<string, ActivityRound>();
  const rounds: ActivityRound[] = [];
  // The activity API sends task identity and stages, without a run identifier.
  // A queue or resume event marks a round; older history can begin at a later stage.
  for (const event of events.toReversed()) {
    const key = JSON.stringify([event.project_slug, event.task_key]);
    const current = event.task_key ? byTask.get(key) : undefined;
    const restarted =
      (event.type === "claimed" || event.type === "started" || event.type === "running") &&
      (current?.latest.type === "failed" ||
        current?.latest.type === "merge_failed" ||
        current?.latest.type === "completed");
    if (!current || event.type === "queued" || event.type === "resumed" || restarted) {
      const round = { latest: event, steps: [event] };
      rounds.push(round);
      if (event.task_key) byTask.set(key, round);
    } else {
      current.latest = event;
      current.steps.push(event);
    }
  }
  return rounds.sort((a, b) => compareTime(a.latest, b.latest));
}

interface Feed {
  slug: string;
  events: ActivityEvent[];
  unread: Set<string>;
  before: string | null;
}

export function useActivityFeed(slug: string, enabled: boolean) {
  const { apiRoot, api } = useAutoLoop();
  const [feed, setFeed] = useState<Feed>();
  const [problem, setProblem] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const readKey = activityStorageKey(apiRoot, "read");
  const [read, setRead] = useState<Set<string>>(() => {
    try {
      return new Set(JSON.parse(sessionStorage.getItem(readKey) ?? "[]"));
    } catch {
      return new Set();
    }
  });
  const controls = useRef<{ refresh: () => void; earlier: () => void }>(undefined);

  useEffect(() => {
    if (!enabled) return;
    setFeed(undefined);
    setProblem(false);
    setLoadingMore(false);
    const ctrl = new AbortController();
    let current: Feed | undefined;
    let after: string | undefined;
    let busy = false;
    let queuedEarlier = false;

    function publish(next: Feed) {
      if (ctrl.signal.aborted) return;
      current = next;
      setFeed(next);
    }

    async function initialize() {
      const initial = await api.activity(slug, {}, ctrl.signal);
      if (!initial.next_after) throw new RequestError(0);
      after = initial.next_after;
      publish({
        slug,
        events: combine(initial.events),
        before: initial.next_before,
        unread: new Set(),
      });
    }

    async function load(earlier: boolean) {
      if (ctrl.signal.aborted || (earlier && !current?.before)) return;
      if (earlier) setLoadingMore(true);
      if (busy) {
        if (earlier) queuedEarlier = true;
        return;
      }
      busy = true;
      try {
        if (!current || !after) await initialize();
        else if (earlier && current.before) {
          const page = await api.activity(slug, { before: current.before }, ctrl.signal);
          const events = combine([...current.events, ...page.events]);
          publish({ ...current, events, before: page.next_before });
        } else {
          let more: boolean;
          do {
            const page = await api.activity(slug, { after }, ctrl.signal);
            if (ctrl.signal.aborted) return;
            if (!page.next_after) throw new RequestError(0);
            after = page.next_after;
            more = page.has_more;
            const next: Feed = current;
            if (!page.events.length) continue;
            const existing = new Set(next.events.map((event) => event.event_id));
            const incoming = page.events.filter((event) => !existing.has(event.event_id));
            publish({
              ...next,
              events: combine([...incoming.reverse(), ...next.events]),
              unread: new Set([...next.unread, ...incoming.map((event) => event.event_id)]),
            });
          } while (more && !ctrl.signal.aborted);
        }
        if (!ctrl.signal.aborted) setProblem(false);
      } catch (error) {
        if (ctrl.signal.aborted) return;
        if (error instanceof RequestError && error.status === 410) {
          // The current snapshot belongs to a different cursor scope or ledger.
          after = undefined;
          try {
            await initialize();
          } catch {
            if (!ctrl.signal.aborted) setProblem(true);
            return;
          }
          if (!ctrl.signal.aborted) setProblem(false);
        } else {
          setProblem(true);
        }
      } finally {
        busy = false;
        const pending = queuedEarlier;
        queuedEarlier = false;
        if (!ctrl.signal.aborted) {
          if (pending && current?.before) void load(true);
          else if (earlier || pending) setLoadingMore(false);
        }
      }
    }

    const refresh = () => {
      void load(false);
    };
    controls.current = {
      refresh,
      earlier: () => {
        void load(true);
      },
    };
    const stop = poll(refresh);
    refresh();
    return () => {
      ctrl.abort();
      stop();
      controls.current = undefined;
    };
  }, [slug, enabled]);

  function mark(ids: string[]) {
    const next = new Set([...read, ...ids]);
    setRead(next);
    sessionStorage.setItem(readKey, JSON.stringify([...next]));
  }
  return {
    feed: feed?.slug === slug ? feed : undefined,
    read,
    mark,
    problem,
    loadingMore,
    earlier: () => controls.current?.earlier(),
    refresh: () => controls.current?.refresh(),
  };
}
