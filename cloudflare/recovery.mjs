import { digest } from "./ledger.mjs";
import { deferAPI, feeds } from "./github.mjs";

// All application state lives in the SQLite-backed KV API. There are no user
// tables or alarms. Keep a recoverable, immutable copy outside the live object.
export async function snapshot(storage) {
  const bookmark = await storage.getCurrentBookmark();
  const entries = [...await storage.list({ noCache: true })];
  if (!bookmark || !entries.length) throw new Error("No state to protect");
  const data = JSON.stringify(entries);
  if (new TextEncoder().encode(data).length > 6 * 1024 * 1024) throw new Error("Backup needs partitioning");
  return { bookmark, data, hash: await digest(data) };
}

export async function preserve(storage, backup) {
  if (await digest(backup.data) !== backup.hash) throw new Error("Bad recovery input");
  await storage.transaction(async tx => {
    const previous = await tx.get("copy");
    if (!previous) await tx.put("copy", backup);
    else if (previous.hash !== backup.hash) throw new Error("Backup already sealed");
  });
  await storage.sync();
  const saved = await storage.get("copy", { noCache: true });
  const entries = [...new Map(JSON.parse(saved.data))];
  if (await digest(JSON.stringify(entries)) !== backup.hash || !saved.bookmark) throw new Error("Restore mismatch");
  return { entries, hash: saved.hash };
}

export async function prepare(ctx, env, scheduled) {
  const storage = ctx.storage;
  const revision = env.REVISION.id;
  const prior = await storage.get("controller");
  if (scheduled <= prior?.last || Date.now() - scheduled >= 60000 || scheduled > Date.now()) return false;
  if (!prior || revision !== prior.revision) {
    const backup = prior ? await snapshot(storage) : await env.RADAR.getByName("release-observer").snapshot();
    const archive = env.RADAR.getByName("backup:" + revision);
    const { entries, hash } = await archive.preserve(backup);
    if (hash !== backup.hash) throw new Error("Backup not verified");
    if (!prior) {
      const copy = new Map(entries);
      if (!Object.keys(feeds).every(key => copy.get("cursor:" + key)?.baseline) ||
          copy.has("controller") || copy.get("receipt")?.state === "pending") throw new Error("Unsafe import");
      // A crash after copying but before setting controller may leave an
      // exact copy. Verify it below, never overwrite a non-empty destination.
      await storage.transaction(async tx => {
        if (!(await tx.list({ limit: 1 })).size) {
          for (const [k, v] of entries) await tx.put(k, v);
        }
      });
      await storage.sync();
      if ((await snapshot(storage)).hash !== hash) throw new Error("Import mismatch");
    }
    console.log(JSON.stringify({ protected: entries.length, revision, restored: hash, imported: !prior }));
    // Preserve the longest known REST cooldown from earlier revisions.
    const old = new Map(entries);
    const until = Math.max(old.get("feed:anthropics-repos")?.next ?? 0,
      old.get("feed:github-trending")?.apiRetry ?? 0);
    if (until > Date.now()) await deferAPI(storage, until);
  }
  await storage.put("controller", { revision, last: scheduled });
  return true;
}
