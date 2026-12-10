// Local HTTP quota source for a signed-in MiniMax Code Token Plan profile.
import * as NodeFSP from "node:fs/promises";
import * as NodeHttp from "node:http";
import * as NodeOS from "node:os";
import * as NodePath from "node:path";
import * as NodeURL from "node:url";

function quotaWindows(rows) {
  const windows = [];
  for (const row of rows) {
    const model = row.model_name;
    if (typeof model !== "string" || !model) continue;
    for (const period of ["interval", "weekly"]) {
      const prefix = `current_${period}_`;
      const unlimited = row[prefix + "status"] === 3;
      const total = row[prefix + "total_count"];
      const count = row[prefix + "usage_count"];
      const percent = row[prefix + "remaining_percent"];
      const remaining = Number.isFinite(percent)
        ? percent
        : Number.isFinite(count) && total > 0
          ? (100 * count) / total
          : undefined;
      if (!unlimited && !Number.isFinite(remaining)) continue;
      const end = row[period === "interval" ? "end_time" : "weekly_end_time"];
      const start = row[period === "interval" ? "start_time" : "weekly_start_time"];
      const hours = (end - start) / 3600000;
      const duration =
        period === "weekly"
          ? "周额度"
          : hours > 0 && Number.isInteger(hours)
            ? `${hours} 小时额度`
            : "周期额度";
      const name = model === "general" ? "通用" : model === "video" ? "视频" : model;
      windows.push({
        id: `${model}-${period}`,
        label: `${name} · ${duration}${unlimited ? "（不限量）" : ""}`,
        kind: period === "weekly" ? "weekly" : "session",
        usedPercent: unlimited ? 0 : 100 - Math.min(100, Math.max(0, remaining)),
        ...(!unlimited && Number.isFinite(end) && end > 0 && end <= 8.64e15
          ? { resetsAt: new Date(end).toISOString() }
          : {}),
      });
    }
  }
  return windows;
}

const readJson = async (path) => JSON.parse(await NodeFSP.readFile(path, "utf8"));

async function readQuota(instanceId) {
  const root = process.env.MINIMAX_DATA_DIR || NodePath.join(NodeOS.homedir(), ".minimax");
  const { regions } = await readJson(NodePath.join(root, "preferences/mcode-region.json"));
  const region = regions.prod;
  const origin = { cn: "https://www.minimaxi.com", en: "https://platform.minimax.io" }[region];
  if (!origin || typeof origin !== "string") throw Error("Unsupported profile region");
  const dir = NodePath.join(root, "auth/prod", region, "mcode-public");
  const state = await readJson(NodePath.join(dir, "auth-state.json"));
  if (state.status !== "authenticated" || state.storeKind !== "file")
    throw Error("Sign in with MiniMax Code");
  const { records } = await readJson(NodePath.join(dir, "auth.json"));
  const active = Object.values(records).filter(
    (record) =>
      record.clientId === state.clientId &&
      record.generation === state.generation &&
      record.audience === state.audience,
  );
  if (active.length !== 1 || !active[0].accessToken) throw Error("No active MiniMax Code login");
  const response = await fetch(
    origin + "/v1/api/openplatform/coding_plan/remains?business=Agent&device_platform=mcode",
    {
      headers: { Authorization: `Bearer ${active[0].accessToken}` },
      redirect: "error",
      signal: AbortSignal.timeout(7500),
    },
  );
  if (!response.ok) throw Error("Quota unavailable");
  const data = await response.json();
  if (data.base_resp?.status_code !== 0 || !Array.isArray(data.model_remains))
    throw Error("Quota unavailable");
  const windows = quotaWindows(data.model_remains);
  if (!windows.length) throw Error("No quota windows");
  return {
    version: 1,
    accounts: [
      {
        id: "token-plan",
        label: "MiniMax Code · Token Plan",
        providerInstanceId: instanceId,
        windows,
      },
    ],
  };
}

async function readPiGoQuota(authFile) {
  const auth = (await readJson(authFile))["opencode-go"];
  if (auth?.type !== "api_key" || typeof auth.key !== "string" || !auth.key.trim())
    throw Error("No OpenCode Go key in this Pi profile");
  const response = await fetch("https://opencode.ai/zen/go/v1/usage", {
    headers: { Authorization: `Bearer ${auth.key.trim()}` },
    redirect: "error",
    signal: AbortSignal.timeout(7500),
  });
  if (!response.ok) throw Error("Go quota unavailable");
  const { usage } = await response.json();
  const periods = [
    ["rolling", "session", "5 小时额度"],
    ["weekly", "weekly", "周额度"],
    ["monthly", "monthly", "月额度"],
  ];
  const windows = periods.map(([period, kind, label]) => {
    const value = usage?.[period];
    if (!Number.isFinite(value?.percent) || !Number.isFinite(Date.parse(value.resetsAt)))
      throw Error("Invalid Go quota window");
    return {
      id: period,
      kind,
      label,
      usedPercent: Math.max(0, Math.min(100, value.percent)),
      resetsAt: new Date(value.resetsAt).toISOString(),
    };
  });
  return {
    version: 1,
    accounts: [{ id: "go", label: "OpenCode Go · Pi", providerInstanceId: "pi", windows }],
  };
}

if (process.argv[1] && import.meta.url === NodeURL.pathToFileURL(process.argv[1]).href) {
  const [port, tokenFile, instanceId, piAuthFile] = process.argv.slice(2);
  if (!port || !tokenFile || !instanceId)
    throw Error("Expected port, local access token file, and provider instance ID");
  const key = (await NodeFSP.readFile(tokenFile, "utf8")).trim();
  if (!key) throw Error("Missing access token");
  const readers = new Map([["/quota", () => readQuota(instanceId)]]);
  if (piAuthFile) readers.set("/opencode-go", () => readPiGoQuota(piAuthFile));
  const pending = new Map();
  NodeHttp.createServer(async (req, res) => {
    res.setHeader("Cache-Control", "no-store");
    const read = readers.get(req.url);
    if (req.method !== "GET" || !read || req.headers.authorization !== `Bearer ${key}`) {
      res.writeHead(403).end();
      return;
    }
    try {
      if (!pending.has(read))
        pending.set(
          read,
          read().finally(() => pending.delete(read)),
        );
      const payload = await pending.get(read);
      res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(payload));
    } catch {
      res.writeHead(503).end();
    }
  }).listen(Number(port), "127.0.0.1");
}
