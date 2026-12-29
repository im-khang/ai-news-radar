import { DurableObject } from "cloudflare:workers";
import { releases, runTick } from "./radar.mjs";
import { groups } from "./collect.mjs";
import { captureRelease, scan } from "./ledger.mjs";
import { fence, flush, reconcile, stopped } from "./delivery.mjs";
import { prepareEvidence } from "./evidence.mjs";
import { snapshot, preserve, prepare } from "./recovery.mjs";
import { diagnostic } from "./receipt.mjs";
import { registry } from "./sources.mjs";

// No HTTP entry point. Only the scheduled handler addresses the controller.
// The original and recovery instances never poll.
export class Radar extends DurableObject {
  busy = new Set();

  isStopped() { return this.ctx.storage.get("stopped").then(value => value === true); }

  async stop() {
    await this.ctx.storage.transaction(async tx => {
      if (await tx.get("stopped") === true) return;
      if ((await tx.list({ limit: 1 })).size) throw new Error("Stop marker collision");
      await tx.put("stopped", true);
    });
    await this.ctx.storage.sync();
  }

  snapshot() { return snapshot(this.ctx.storage); }
  preserve(backup) { return preserve(this.ctx.storage, backup); }

  begin(scheduled) {
    return this.ctx.blockConcurrencyWhile(async () => {
      if (!await prepare(this.ctx, this.env, scheduled)) return false;
      if (this.env.AUTHORITY === "cloud" && await stopped(this.env, Number(this.env.GENERATION)))
        throw new Error("Retired authority");
      const owner = await fence(this.ctx.storage, this.env);
      await prepareEvidence(this.ctx.storage, this.env);
      await reconcile(this.ctx.storage, this.env);
      if (this.env.DIAGNOSTIC_ID) {
        try {
          const result = await diagnostic(this.ctx.storage, this.env, owner);
          if (result) console.log(JSON.stringify({ diagnostic: result }));
        } catch { console.log(JSON.stringify({ diagnostic: "held" })); }
      }
      return owner;
    });
  }

  async batch(keys, scheduled, owner) {
    const storage = this.ctx.storage;
    const controller = await storage.get("controller");
    if (controller?.last !== scheduled || owner.revision !== this.env.REVISION.id) return "superseded";
    const out = {};
    await Promise.all(keys.map(async key => {
      if (this.busy.has(key)) {
        out[key] = { status: "busy" };
        return;
      }
      this.busy.add(key);
      const start = Date.now();
      try {
        if (releases[key] || key === "dispatch" || key === "receipt") {
          const m = { requests: 0 };
          m.status = await runTick(key, scheduled, storage, this.env, m,
            data => captureRelease(storage, key, data, owner.generation));
          out[key] = m;
        } else {
          out[key] = await scan(storage, key, scheduled, owner.generation, this.env);
        }
      } catch {
        out[key] = { status: "failed" };
      } finally {
        this.busy.delete(key);
        out[key].ms = Date.now() - start;
      }
    }));
    return out;
  }

  async process(owner, priorityOnly) {
    const storage = this.ctx.storage;
    if (this.busy.has("outbox")) return "busy";
    this.busy.add("outbox");
    try {
      if ((await storage.get("authority"))?.revision !== owner.revision) return "retired";
      return { outbox: await flush(storage, this.env, owner, priorityOnly), bytes: storage.sql.databaseSize,
        unknown: (await storage.list({ prefix: "unknown:", limit: 100 })).size };
    } finally {
      this.busy.delete("outbox");
    }
  }
}

export default {
  async scheduled(controller, env) {
    controller.noRetry();
    const scheduled = controller.scheduledTime;
    const radar = env.RADAR.getByName("registry-75");
    const owner = await radar.begin(scheduled);
    if (!owner) return;
    const priority = [...Object.keys(releases).map(k => [k]), ["dispatch", "receipt"]];
    const broad = groups(scheduled);
    const run = batch => radar.batch(batch, scheduled, owner);
    const fast = Promise.allSettled(priority.map(run));
    const early = await fast;
    const other = Promise.allSettled(broad.map(run));
    const releasesDone = await radar.process(owner, true);
    const batches = [...early, ...await other];
    const rest = await radar.process(owner, false);
    // A live tail can sample individual RPCs. Retain an auditable result for
    // every due source in the cron event, including rejected batches.
    const results = {};
    [...priority, ...broad].forEach((group, index) => {
      for (const key of group) results[key] = batches[index].value?.[key] ?? { status: "failed", ms: 0 };
    });
    console.log(JSON.stringify({ tick: scheduled, results }));
    const values = Object.values(results);
    const errors = values.filter(m => m.status === "failed").length;
    const deferred = values.filter(m => /backoff|held|busy|forbidden|error|timeout|http|network|limited|parse/.test(m.status)).length;
    const unverified = values.reduce((n, m) => n + (m.unverified ?? 0), 0);
    console.log(JSON.stringify({ tick: scheduled, coverage: broad.flat().length + Object.keys(releases).length,
      mode: owner.mode, generation: owner.generation, base: registry.sha.slice(0, 12),
      errors, deferred, unverified, releasesDone, rest }));
    if (errors) throw new Error("Incomplete radar batch");
  },
};
