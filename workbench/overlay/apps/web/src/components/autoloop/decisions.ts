import { useCallback, useEffect, useRef, useState } from "react";
import {
  useAutoLoop,
  forgetDecision,
  prepareDecision,
  RequestError,
  savedDecision,
  type DecisionOutcome,
} from "./api";
import type { Decision, Option, TaskDetail } from "./model";

const approvalText = {
  checking: "已批准，正在确认执行状态",
  waiting: "已批准，待执行",
  unconfirmed: "已批准，尚未确认开始执行",
  unavailable: "已批准，暂时无法确认执行状态",
  started: "已启动执行",
} as const;
type ApprovalStatus = keyof typeof approvalText;

interface Receipt {
  label: string;
  outcome: DecisionOutcome;
  replayed: boolean;
  approval?: { attempt: symbol; status: ApprovalStatus };
}

export function approvalMessage(receipt: Receipt) {
  if (receipt.approval) return approvalText[receipt.approval.status];
  return receipt.replayed && receipt.outcome === "approved" ? "原决定已记录" : "";
}

function approvalStatus(detail: TaskDetail, prior?: TaskDetail): ApprovalStatus {
  if (detail.task.status_label === approvalText.waiting) return "waiting";
  if (
    detail.pending_decisions.length ||
    detail.task.status_label === "待人工确认" ||
    detail.task.status_label === "已暂缓，待重新确认"
  )
    return "unconfirmed";

  // A newly recorded start can have an earlier occurrence time than the gate.
  // Compare against the steps seen while this task was still waiting.
  const lastWait = detail.steps.map((step) => step.type).lastIndexOf("waiting_human");
  const started = detail.steps.some((step, index) => {
    if (step.type !== "started" && step.type !== "running") return false;
    if (!prior) return lastWait >= 0 && index > lastWait;
    return !prior.steps.some(
      (previous) => previous.type === step.type && previous.occurred_at === step.occurred_at,
    );
  });
  return started ? "started" : "unconfirmed";
}

export type Phase =
  | { kind: "submitting" }
  | { kind: "failed"; message: string; retry?: string | undefined; locked?: boolean }
  | { kind: "conflict" }
  | ({ kind: "success" | "leaving" } & Receipt);

export interface DecisionActions {
  phases: Record<string, Phase | undefined>;
  submit: (item: Decision, option: Option, note: string) => Promise<void>;
  retry: (item: Decision, optionKey: string, note: string) => Promise<void>;
  dismiss: (item: Decision) => void;
  isSettling: () => boolean;
}

export function pendingPhase(item: Decision): Phase | undefined {
  try {
    const input = savedDecision(item.gate_id);
    if (input)
      return {
        kind: "failed",
        message: "上次提交结果待确认，请重试原选择。",
        retry: input.option_key,
        locked: true,
      };
  } catch {
    // Storage may be unavailable. A live submission will surface that error.
  }
}

export function useDecisions(
  demo: boolean,
  onSettled: (item: Decision, outcome?: DecisionOutcome) => void,
  onSuccess: (item: Decision, receipt: Receipt) => void,
  onApprovalUpdate: (receipt: Receipt) => void,
): DecisionActions {
  const { api } = useAutoLoop();
  const [phases, setPhases] = useState<Record<string, Phase | undefined>>({});
  const active = useRef(new Map<string, symbol>());
  const isSettling = useCallback(() => active.current.size > 0, []);
  const timers = useRef(new Set<number>());
  const statusReads = useRef(new Set<AbortController>());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      timers.current.forEach((timer) => window.clearTimeout(timer));
      timers.current.clear();
      statusReads.current.forEach((request) => request.abort());
      statusReads.current.clear();
    };
  }, []);
  function after(delay: number, callback: () => void) {
    if (!mounted.current) return;
    const timer = window.setTimeout(() => {
      timers.current.delete(timer);
      callback();
    }, delay);
    timers.current.add(timer);
  }
  function set(gate: string, phase: Phase) {
    if (mounted.current) setPhases((previous) => ({ ...previous, [gate]: phase }));
  }
  function finish(item: Decision, outcome?: DecisionOutcome) {
    if (!active.current.delete(item.gate_id)) return;
    setPhases(({ [item.gate_id]: _settled, ...remaining }) => remaining);
    onSettled(item, outcome);
  }

  async function submit(item: Decision, optionKey: string, note: string) {
    const gate = item.gate_id;
    if (active.current.has(gate)) return;
    const attempt = Symbol();
    active.current.set(gate, attempt);
    let submittedKey = optionKey;
    let settling = false;
    try {
      const retry = !demo && Boolean(savedDecision(gate));
      const input = demo ? null : prepareDecision(gate, optionKey, note);
      submittedKey = input?.option_key ?? optionKey;
      const label = item.options.find((choice) => choice.key === submittedKey)?.label ?? "原选择";
      set(gate, { kind: "submitting" });
      let outcome: DecisionOutcome;
      let replayed = false;
      let prior: TaskDetail | undefined;
      if (input) {
        if (!retry && submittedKey !== "defer") {
          const before = await api
            .task(item.project_slug, item.task_key, AbortSignal.timeout(350))
            .catch(() => undefined);
          if (before?.pending_decisions.some((decision) => decision.gate_id === gate))
            prior = before;
        }
        if (!mounted.current) return;
        ({ outcome, replayed } = await api.decide(gate, input));
        forgetDecision(gate);
      } else {
        await new Promise<void>((resolve) => window.setTimeout(resolve, 200));
        outcome = submittedKey === "defer" ? "deferred" : "approved";
      }
      if (!mounted.current) return;
      settling = true;
      let receipt: Receipt = { label, outcome, replayed };
      if (!demo && outcome === "approved" && !replayed) {
        receipt.approval = { attempt, status: "checking" };
        const ctrl = new AbortController();
        statusReads.current.add(ctrl);
        const stop = () => {
          ctrl.abort();
          statusReads.current.delete(ctrl);
        };
        async function readStatus() {
          if (ctrl.signal.aborted) return;
          let status: ApprovalStatus;
          try {
            const signal = AbortSignal.any([ctrl.signal, AbortSignal.timeout(750)]);
            const detail = await api.task(item.project_slug, item.task_key, signal);
            status = approvalStatus(detail, prior);
            if (status === "waiting") prior = detail;
          } catch {
            status = "unavailable";
          }
          if (ctrl.signal.aborted) return;
          receipt = { ...receipt, approval: { attempt, status } };
          const observed = receipt;
          setPhases((previous) => {
            const phase = previous[gate];
            if (
              (phase?.kind !== "success" && phase?.kind !== "leaving") ||
              phase.approval?.attempt !== attempt
            )
              return previous;
            return { ...previous, [gate]: { ...observed, kind: phase.kind } };
          });
          onApprovalUpdate(observed);
          if (status === "started") stop();
          else after(350, () => void readStatus());
        }
        void readStatus();
        after(3900, stop);
      }
      set(gate, { ...receipt, kind: "success" });
      after(900, () => {
        set(gate, { ...receipt, kind: "leaving" });
        onSuccess(item, receipt);
      });
      after(1220, () => finish(item, outcome));
    } catch (error) {
      const status = error instanceof RequestError ? error.status : 0;
      if (status === 400 || status === 404 || status === 409 || status === 422) {
        try {
          const latest = await api.inbox(AbortSignal.timeout(5000));
          forgetDecision(gate);
          if (latest.some((candidate) => candidate.gate_id === gate)) {
            set(gate, {
              kind: "failed",
              message: "提交未被接受，请检查选项与补充说明后重试。",
              retry: item.options.some((choice) => choice.key === submittedKey)
                ? submittedKey
                : undefined,
            });
          } else {
            settling = true;
            set(gate, { kind: "conflict" });
            after(3000, () => {
              if (active.current.get(gate) === attempt) finish(item);
            });
          }
        } catch {
          set(gate, {
            kind: "failed",
            message: "暂时无法确认这件事的最新状态，请重试原选择。",
            retry: submittedKey,
            locked: true,
          });
        }
      } else if (status === 401 || status === 403) {
        const pending = pendingPhase(item);
        set(gate, {
          kind: "failed",
          message: "当前设备无法提交，请检查拍板身份设置后重试。",
          retry: submittedKey,
          locked: Boolean(pending),
        });
      } else if (status === 412) {
        set(gate, {
          kind: "failed",
          message: "这件事还有其他身份的提交待确认，请检查拍板身份设置。",
          locked: true,
        });
      } else {
        const locked = !demo && Boolean(pendingPhase(item));
        set(gate, {
          kind: "failed",
          message: "提交结果待确认，网络或服务未响应。",
          retry: submittedKey,
          locked,
        });
      }
    } finally {
      if (!settling) active.current.delete(gate);
    }
  }

  return {
    phases,
    submit: (item, option, note) => submit(item, option.key, note),
    retry: submit,
    dismiss: (item) => finish(item),
    isSettling,
  };
}
