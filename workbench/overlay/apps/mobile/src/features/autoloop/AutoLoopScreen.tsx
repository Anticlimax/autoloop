import { createEnvironmentCommand } from "@t3tools/client-runtime/state/runtime";
import { executeAutoLoopRequest } from "@t3tools/client-runtime/state/autoloop";
import { AuthOrchestrationOperateScope, type EnvironmentId } from "@t3tools/contracts";
import { AsyncResult } from "effect/reactivity";
import { useEffect, useState } from "react";
import { Pressable, ScrollView, View } from "react-native";

import { AppText as Text } from "../../components/ui/AppText";
import { connectionAtomRuntime } from "../../connection/runtime";
import { useEnvironments } from "../../state/environments";
import { useEnvironmentScope } from "../../state/session";
import { useAtomCommand } from "../../state/use-atom-command";

interface Project {
  slug: string;
  name: string;
  running: number;
  pending_decisions: number;
}
interface Choice {
  key: string;
  label: string;
}
interface Card {
  gate_id: string;
  task_title: string;
  project_name: string;
  summary: string;
  options: Choice[];
}
interface Column {
  key: string;
  label: string;
  tasks: { task_key: string; title: string; status_label: string }[];
}

const request = createEnvironmentCommand(connectionAtomRuntime, {
  label: "autoloop:request",
  execute: executeAutoLoopRequest,
});

export function AutoLoopScreen() {
  const { environments } = useEnvironments();
  const [selected, setSelected] = useState<EnvironmentId>();
  const current = environments.find((item) => item.environmentId === selected) ?? environments[0];
  return (
    <ScrollView className="flex-1 bg-screen" contentContainerClassName="gap-4 p-5">
      {environments.length > 1 && (
        <View className="flex-row flex-wrap gap-2">
          {environments.map((host) => (
            <Action
              key={host.environmentId}
              label={host.label}
              selected={host.environmentId === current?.environmentId}
              onPress={() => setSelected(host.environmentId)}
            />
          ))}
        </View>
      )}
      {current ? (
        <HostPanel key={current.environmentId} id={current.environmentId} />
      ) : (
        <Text>先连接运行 AutoLoop 的主机。</Text>
      )}
    </ScrollView>
  );
}

function HostPanel({ id }: { id: EnvironmentId }) {
  const canOperate = useEnvironmentScope(id, AuthOrchestrationOperateScope);
  const run = useAtomCommand(request, { reportFailure: false });
  const [projects, setProjects] = useState<Project[]>([]);
  const [cards, setCards] = useState<Card[]>([]);
  const [board, setBoard] = useState<{ project: Project; columns: Column[] }>();
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [keys, setKeys] = useState<Record<string, string>>({});

  async function json<A>(path: string, body?: object, signal?: AbortSignal): Promise<A> {
    const response = await run(
      {
        environmentId: id,
        input: {
          path,
          ...(body === undefined ? {} : { body: JSON.stringify(body) }),
        },
      },
      signal ? { signal } : undefined,
    );
    if (!AsyncResult.isSuccess(response)) throw new Error("AutoLoop 暂时无法连接。");
    const value = await response.value.json();
    if (!response.value.ok) throw new Error(value.error ?? "暂时无法读取 AutoLoop。");
    return value as A;
  }

  useEffect(() => {
    const controller = new AbortController();
    void Promise.all([
      json<{ projects: Project[] }>("/overview", undefined, controller.signal),
      json<{ items: Card[] }>("/inbox", undefined, controller.signal),
    ])
      .then(([overview, inbox]) => {
        if (controller.signal.aborted) return;
        setProjects(overview.projects);
        setCards(inbox.items);
        setLoaded(true);
        setError("");
      })
      .catch((cause: unknown) => {
        if (!controller.signal.aborted) {
          setError(cause instanceof Error ? cause.message : "AutoLoop 暂时无法连接。");
          setLoaded(true);
        }
      });
    return () => controller.abort();
  }, [id, revision]);

  async function decide(card: Card, choice: Choice) {
    if (busy) return;
    setBusy(true);
    const keyId = card.gate_id + ":" + choice.key;
    // @effect-diagnostics-next-line cryptoRandomUUID:off - Native UI event, outside Effect.
    const key = keys[keyId] ?? crypto.randomUUID();
    setKeys((current) => ({ ...current, [keyId]: key }));
    try {
      await json("/inbox/" + card.gate_id + "/decide", {
        option_key: choice.key,
        approver_id: "local-owner",
        device_id: "t3-mobile",
        idempotency_key: key,
      });
      setCards((items) => items.filter((item) => item.gate_id !== card.gate_id));
      setRevision((value) => value + 1);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "决定暂时无法提交。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <View className="flex-row items-center justify-between">
        <Text className="text-2xl font-semibold">AutoLoop</Text>
        <Action label="刷新" onPress={() => setRevision((value) => value + 1)} />
      </View>
      {error ? <Text accessibilityRole="alert">{error}</Text> : null}
      {!loaded && <Text>正在读取任务…</Text>}
      {loaded && !error && (
        <>
          <Text className="text-lg font-semibold">待我拍板</Text>
          {cards.length === 0 && <Text>没有需要你拍板的事。</Text>}
          {cards.map((card) => (
            <View className="gap-2 rounded-xl border border-border p-3" key={card.gate_id}>
              <Text className="font-semibold">{card.task_title}</Text>
              <Text>
                {card.project_name} · {card.summary}
              </Text>
              {canOperate && (
                <View className="flex-row flex-wrap gap-2">
                  {card.options.map((choice) => (
                    <Action
                      key={choice.key}
                      label={choice.label}
                      disabled={busy}
                      onPress={() => void decide(card, choice)}
                    />
                  ))}
                </View>
              )}
            </View>
          ))}
          <Text className="text-lg font-semibold">项目</Text>
          {projects.map((project) => (
            <Action
              key={project.slug}
              label={`${project.name} · ${project.running} 项进行中`}
              selected={board?.project.slug === project.slug}
              onPress={() =>
                void json<{ project: Project; columns: Column[] }>(
                  "/projects/" + project.slug + "/board",
                )
                  .then(setBoard)
                  .catch(() => setError("暂时无法读取项目看板。"))
              }
            />
          ))}
          {board?.columns.map((column) => (
            <View key={column.key} className="gap-2">
              <Text className="font-semibold">
                {column.label} · {column.tasks.length}
              </Text>
              {column.tasks.slice(0, 12).map((task) => (
                <Text key={task.task_key}>
                  {task.title} · {task.status_label}
                </Text>
              ))}
            </View>
          ))}
        </>
      )}
    </>
  );
}

function Action({
  label,
  onPress,
  selected,
  disabled,
}: {
  label: string;
  onPress: () => void;
  selected?: boolean;
  disabled?: boolean;
}) {
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityState={{ selected: selected ?? false, disabled: disabled ?? false }}
      disabled={disabled ?? false}
      onPress={onPress}
      className={
        selected
          ? "rounded-lg border border-border bg-muted px-3 py-2"
          : "rounded-lg border border-border px-3 py-2"
      }
    >
      <Text>{label}</Text>
    </Pressable>
  );
}
