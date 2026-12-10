import * as NodeServices from "@effect/platform-node/NodeServices";
import { describe, expect, it } from "@effect/vitest";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Path from "effect/Path";
import * as HostProcess from "@t3tools/shared/HostProcess";

import { makeAntigravityUsageProbe } from "./antigravityUsageLimits.ts";

const USAGE_OUTPUT = {
  status: "SUCCESS",
  command: {
    name: "usage",
    data: {
      groups: [
        {
          name: "Gemini Models",
          buckets: [{ id: "gemini-weekly", window: "weekly", remaining_fraction: 0.4 }],
        },
      ],
    },
  },
};

const shellQuote = (value: string) => `'${value.replaceAll("'", `'\\''`)}'`;

const probeWith = Effect.fn("probeWith")(function* (input: {
  readonly script: string;
  readonly loginAccount?: string;
}) {
  const fs = yield* FileSystem.FileSystem;
  const path = yield* Path.Path;
  const root = yield* fs.makeTempDirectoryScoped({ prefix: "t3-agy-usage-" });
  const profileDirectory = path.join(root, "profile");
  if (input.loginAccount) {
    const logs = path.join(profileDirectory, "antigravity-acp", "log");
    yield* fs.makeDirectory(logs, { recursive: true });
    yield* fs.writeFileString(
      path.join(logs, "acp-login-20261208_230000-123.log"),
      `I1208 23:00:00.000001     1 server_oauth.go:226] OAuth: authenticated successfully as ${input.loginAccount}\n`,
    );
  }
  const executablePath = path.join(root, "agy");
  yield* fs.writeFileString(executablePath, `#!/bin/sh\n${input.script}\n`);
  yield* fs.chmod(executablePath, 0o755);
  const usage = yield* makeAntigravityUsageProbe({
    profileDirectory,
    authMethod: "oauth-personal",
    environment: { PATH: "/usr/bin:/bin" },
    executable: Effect.succeed({
      executablePath,
      version: "1.5.22",
    }),
  });
  return yield* usage.probeAuthenticated;
});

// The fake agy is a POSIX shell script.
describe("Antigravity native OAuth usage limits", () => {
  it.layer(NodeServices.layer)((it) => {
    it.effect.each([
      { cliAccount: "instance@example.com", matches: true },
      { cliAccount: "another@example.com", matches: false },
      { cliAccount: "", matches: false },
    ])(
      "checks the account used by the native usage command ($cliAccount)",
      ({ cliAccount, matches }) =>
        Effect.gen(function* () {
          if (yield* HostProcess.isWindows) return;
          const limits = yield* probeWith({
            loginAccount: "instance@example.com",
            script: [
              '[ "$1" = "--log-file" ] && [ "$3 $4" = "usage --json" ] || exit 8',
              `echo 'I1208 23:00:00.000001     1 server_oauth.go:226] OAuth: authenticated successfully as ${cliAccount}' > "$2"`,
              `printf '%s' ${shellQuote(JSON.stringify(USAGE_OUTPUT))}`,
            ].join("\n"),
          });
          expect(limits.windows.length).toBe(matches ? 1 : 0);
          expect(limits.unavailable?.reason).toBe(matches ? undefined : "unsupported");
        }).pipe(Effect.scoped),
    );
  });
});
