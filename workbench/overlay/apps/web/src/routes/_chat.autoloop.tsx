import { createFileRoute, useNavigate } from "@tanstack/react-router";
import { useMemo } from "react";
import { AuthOrchestrationOperateScope, type EnvironmentId, ThreadId } from "@t3tools/contracts";

import { AutoLoopContext, createApi } from "../components/autoloop/api";
import { AutoLoopWorkspace } from "../components/autoloop/App";
import { SelectMenu } from "../components/autoloop/ui";
import { autoLoopFetch } from "../components/autoloop/transport";
import {
  useEnvironment,
  useEnvironmentHttpBaseUrl,
  useEnvironments,
  usePrimaryEnvironmentId,
} from "../state/environments";
import { useEnvironmentScope } from "../state/session";

export const Route = createFileRoute("/_chat/autoloop")({
  validateSearch: (search): { host?: string; sourceThread?: string } => ({
    ...(typeof search.host === "string" ? { host: search.host } : {}),
    ...(typeof search.sourceThread === "string" ? { sourceThread: search.sourceThread } : {}),
  }),
  component: AutoLoopPage,
});

function AutoLoopPage() {
  const { host, sourceThread } = Route.useSearch();
  const { environments, isReady } = useEnvironments();
  const primary = usePrimaryEnvironmentId();
  const navigate = useNavigate();
  const id =
    environments.find((environment) => environment.environmentId === host)?.environmentId ??
    primary ??
    environments[0]?.environmentId;
  if (!id)
    return (
      <p className="p-6">
        {isReady ? "连接到运行 AutoLoop 的主机后即可使用工作台。" : "正在连接工作台…"}
      </p>
    );
  return (
    <HostWorkspace
      key={id}
      id={id}
      sourceThreadId={host === id && sourceThread ? ThreadId.make(sourceThread) : undefined}
      hostSelector={
        environments.length > 1 ? (
          <SelectMenu
            label="AutoLoop 主机"
            value={id}
            options={environments.map((environment) => ({
              value: environment.environmentId,
              label: environment.label,
            }))}
            onChange={(value) => void navigate({ to: "/autoloop", search: { host: value } })}
          />
        ) : null
      }
    />
  );
}

function HostWorkspace({
  id,
  sourceThreadId,
  hostSelector,
}: {
  id: EnvironmentId;
  sourceThreadId: ThreadId | undefined;
  hostSelector: React.ReactNode;
}) {
  const httpBase = useEnvironmentHttpBaseUrl(id);
  const connection = useEnvironment(id)?.connection;
  const connectionIssue =
    !httpBase && connection && ["offline", "unsupported", "error"].includes(connection.phase)
      ? (connection.error ?? "当前主机无法连接。")
      : undefined;
  const binding = useMemo(() => {
    const fetch = autoLoopFetch(id);
    return {
      apiRoot: "autoloop:" + id,
      environmentId: id,
      sourceThreadId,
      fetch,
      api: createApi(fetch),
    };
  }, [id, sourceThreadId]);
  const canOperate = useEnvironmentScope(id, AuthOrchestrationOperateScope);
  return (
    <AutoLoopContext.Provider value={binding}>
      <AutoLoopWorkspace
        hostSelector={hostSelector}
        canOperate={canOperate}
        httpBase={httpBase}
        connectionIssue={connectionIssue}
      />
    </AutoLoopContext.Provider>
  );
}
