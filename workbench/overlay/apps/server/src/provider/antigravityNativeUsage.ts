import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Path from "effect/Path";

import { antigravityUsageEnvironment } from "./antigravityAuthSupport.ts";

export const makeAntigravityUsageAccountCheck = Effect.fn("makeAntigravityUsageAccountCheck")(
  function* (profileDirectory: string) {
    const fs = yield* FileSystem.FileSystem;
    const path = yield* Path.Path;
    const loginDirectory = path.join(profileDirectory, "antigravity-acp", "log");
    const accountFromLog = Effect.fn("AntigravityUsage.accountFromLog")(function* (file: string) {
      const stat = yield* fs.stat(file);
      if (stat.size > 256 * 1024) return undefined;
      const log = yield* fs.readFileString(file);
      const accounts = new Set(
        Array.from(
          log.matchAll(
            /^I\d{4} [\d:.]+\s+\d+ server_oauth\.go:\d+\] OAuth: authenticated successfully as ([^\s@]+@[^\s@]+)\r?$/gm,
          ),
          (match) => match[1]?.toLowerCase(),
        ),
      );
      return accounts.size === 1 ? accounts.values().next().value : undefined;
    });
    const instanceAccount = Effect.gen(function* () {
      const files = yield* fs.readDirectory(loginDirectory);
      const latest = files
        .filter((name) => /^acp-login-\d{8}_\d{6}-\d+\.log$/.test(name))
        .sort()
        .at(-1);
      return latest ? yield* accountFromLog(path.join(loginDirectory, latest)) : undefined;
    }).pipe(Effect.orElseSucceed(() => undefined));

    return {
      instanceAccount,
      accountFromLog: (file: string) =>
        accountFromLog(file).pipe(Effect.orElseSucceed(() => undefined)),
    };
  },
);

export function nativeAntigravityUsageEnvironment(
  baseEnv: NodeJS.ProcessEnv,
  tempDirectory: string,
  caBundlePath: string | undefined,
): NodeJS.ProcessEnv {
  const {
    HOME: _home,
    USERPROFILE: _userProfile,
    ...environment
  } = antigravityUsageEnvironment(baseEnv, tempDirectory, caBundlePath);
  return { ...environment, HOME: baseEnv.HOME, USERPROFILE: baseEnv.USERPROFILE };
}
