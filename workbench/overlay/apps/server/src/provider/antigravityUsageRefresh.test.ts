import * as NodeCrypto from "@effect/platform-node/NodeCrypto";
import * as NodeServices from "@effect/platform-node/NodeServices";
import { expect, it } from "@effect/vitest";
import {
  AntigravitySettings,
  ProviderDriverKind,
  ProviderInstanceId,
  type ServerProviderUsageLimits,
} from "@t3tools/contracts";
import * as Effect from "effect/Effect";
import * as Layer from "effect/Layer";
import * as Ref from "effect/Ref";
import * as Schema from "effect/Schema";

import * as ServerSecretStore from "../auth/ServerSecretStore.ts";
import * as BackgroundPolicy from "../background/BackgroundPolicy.ts";
import * as ServerConfig from "../config.ts";
import * as ServerSettings from "../serverSettings.ts";
import { makeAntigravityProvider } from "./AntigravityProvider.ts";
import * as ProviderHostLive from "./ProviderHostLive.ts";

const decodeSettings = Schema.decodeSync(AntigravitySettings);

const host = ProviderHostLive.layer.pipe(
  Layer.provideMerge(
    Layer.mock(BackgroundPolicy.BackgroundPolicy)({
      shouldRunScopeWork: () => Effect.succeed(false),
    }),
  ),
  Layer.provideMerge(ServerSettings.layerTest()),
  Layer.provideMerge(ServerSecretStore.layer),
  Layer.provide(
    ServerConfig.layerTest(process.cwd(), { prefix: "t3-antigravity-usage-refresh-" }).pipe(
      Layer.provideMerge(Layer.mergeAll(NodeServices.layer, NodeCrypto.layer)),
    ),
  ),
);

it.layer(host)((it) => {
  it.effect("refreshes limits from the limits page after an unsupported result", () =>
    Effect.gen(function* () {
      const first = {
        checkedAt: "2026-10-09T12:00:00Z",
        windows: [],
        unavailable: { reason: "unsupported" },
      } satisfies ServerProviderUsageLimits;
      const next = {
        checkedAt: "2026-10-09T12:01:00Z",
        windows: [{ id: "weekly", kind: "weekly", label: "Weekly", usedPercent: 42 }],
      } satisfies ServerProviderUsageLimits;
      const usage = yield* Ref.make<ServerProviderUsageLimits>(first);
      const provider = yield* makeAntigravityProvider(decodeSettings({ enabled: true }), {
        stampIdentity: (snapshot) =>
          Effect.succeed({
            ...snapshot,
            instanceId: ProviderInstanceId.make("antigravity-test"),
            driver: ProviderDriverKind.make("antigravity"),
          }),
        probe: Effect.never,
        probeUsage: Ref.get(usage),
        usageAccess: Effect.succeed(true),
        supportsTextGeneration: Effect.succeed(false),
      });

      const waitForUsage = (checkedAt: string) =>
        Effect.yieldNow.pipe(
          Effect.andThen(provider.snapshot.getSnapshot),
          Effect.flatMap((snapshot) =>
            snapshot.usageLimits?.checkedAt === checkedAt
              ? Effect.succeed(snapshot.usageLimits)
              : Effect.fail("Usage refresh has not published"),
          ),
          Effect.retry({ times: 30 }),
        );

      yield* provider.snapshot.refreshUsage({ fresh: true });
      expect(yield* waitForUsage(first.checkedAt)).toEqual(first);
      yield* Ref.set(usage, next);
      yield* provider.snapshot.refreshUsage({ fresh: true });
      expect(yield* waitForUsage(next.checkedAt)).toEqual(next);
    }),
  );
});
