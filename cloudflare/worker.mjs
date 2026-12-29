import { DurableObject } from "cloudflare:workers";
import { feeds } from "./github.mjs";
import { runTick } from "./radar.mjs";

// One private object arbitrates the measurement across all feeds. Each feed
// gets an independent RPC, CPU budget and retry state.
export class Radar extends DurableObject {
  busy = new Set();

  async tick(key, scheduled) {
    if (this.busy.has(key)) return "busy";
    this.busy.add(key);
    try {
      return await runTick(key, scheduled, this.ctx.storage, this.env);
    } finally {
      this.busy.delete(key);
    }
  }
}

export default {
  async scheduled(controller, env) {
    const radar = env.RADAR.getByName("release-observer");
    const keys = [...Object.keys(feeds), "dispatch", "receipt"];
    const results = await Promise.allSettled(keys.map(key => radar.tick(key, controller.scheduledTime)));
    const status = Object.fromEntries(keys.map((key, i) => [key, results[i].value ?? "failed"]));
    console.log(JSON.stringify({ tick: new Date(controller.scheduledTime).toISOString(), status }));
    if (results.some(r => r.status === "rejected")) throw new Error("Radar tick failed");
  },
};
