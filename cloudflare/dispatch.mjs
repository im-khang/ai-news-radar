import { api, headers, request, retryAt, timestamp } from "./github.mjs";

const workflow = api + "im-khang/ai-news-radar/actions/workflows/radar.yml";
const active = ["queued", "in_progress", "waiting", "pending", "requested"];

export async function dispatch(storage, env) {
  if (env.DISPATCH_ENABLED !== "true") return "disabled";
  if (!env.GITHUB_ACTIONS_TOKEN) return "unconfigured";
  const state = await storage.get("dispatch") ?? {};
  if (state.next > Date.now()) return "cooldown";
  const auth = { ...headers, Authorization: "Bearer " + env.GITHUB_ACTIONS_TOKEN };
  let posting = false;
  let failure;
  try {
    // Check all active statuses, including older queued runs outside page one.
    for (const query of [...active.map(status => "status=" + status), "branch=main"]) {
      const { response, data } = await request(workflow + "/runs?per_page=1&" + query, { headers: auth });
      if (response.status !== 200 || !Number.isSafeInteger(data.total_count) ||
          data.total_count < 0 || !Array.isArray(data.workflow_runs)) {
        failure = response;
        throw new Error("Bad run list");
      }
      if (query.startsWith("status=")) {
        if (data.total_count || data.workflow_runs.length) return "active";
        continue;
      }
      const run = data.workflow_runs[0];
      if (!run || !Number.isSafeInteger(run.id) || run.status !== "completed" ||
          run.head_branch !== "main") return "not-ready";
      if (state.reserved === run.id) return "awaiting-run";
      const start = timestamp(run.run_started_at);
      if (!Number.isFinite(start) || Date.now() - start < 90000) return "recent";
      state.reserved = run.id;
    }
    // Reserve even if the response gets lost or the listing lags.
    state.next = Date.now() + 90000;
    await storage.put("dispatch", state);
    await storage.sync();
    posting = true;
    const { response } = await request(workflow + "/dispatches", {
      method: "POST", headers: { ...auth, "Content-Type": "application/json" },
      body: JSON.stringify({ ref: "main" }),
    }, "status");
    if ([200, 204].includes(response.status)) {
      await storage.put("dispatch", { reserved: state.reserved, next: state.next });
      return "dispatched";
    }
    failure = response;
  } catch {
    // Errors never include response bodies, request URLs or credentials.
  }
  const failures = (state.failures ?? 0) + 1;
  const next = Math.max(state.next ?? 0, retryAt(failure, Date.now(), failures));
  const uncertain = posting && (!failure || failure.status >= 500 || failure.status === 408);
  await storage.put("dispatch", { failures, next, reserved: !posting || uncertain ? state.reserved : null });
  return uncertain ? "dispatch-unknown" : "github-error";
}
