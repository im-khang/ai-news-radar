import { verifyProjection } from "./evidence.mjs";
import { digest } from "./ledger.mjs";
import { deferAPI, feeds } from "./github.mjs";

// KV contains the source records. Compare the derived query table before
// sealing a recoverable copy outside the live controller.
export async function snapshot(storage) {
  const bookmark = await storage.getCurrentBookmark();
  const entries = [...await storage.list({ noCache: true })];
  if (!bookmark || !entries.length) throw new Error("No state to protect");
  verifyProjection(storage, entries);
  const data = JSON.stringify(entries);
  if (new TextEncoder().encode(data).length > 6 * 1024 * 1024) throw new Error("Backup needs partitioning");
  return { bookmark, data, hash: await digest(data) };
}

export async function preserve(storage, backup) {
  if (await digest(backup.data) !== backup.hash) throw new Error("Bad recovery input");
  await storage.transaction(async tx => {
    const previous = await tx.get("copy");
    if (!previous) {
      await tx.put("copy", backup);
      // Only the new backup object gets a read-only management projection.
      if (storage.sql) {
        storage.sql.exec("CREATE TABLE radar_seal_v1 (part INTEGER PRIMARY KEY, chunk TEXT NOT NULL, hash TEXT NOT NULL, bookmark TEXT NOT NULL)");
        const chunks = backup.data.match(/[\s\S]{1,32000}/gu);
        chunks.forEach((chunk, i) => storage.sql.exec("INSERT INTO radar_seal_v1 VALUES (?, ?, ?, ?)",
          i, chunk, backup.hash, backup.bookmark));
      }
    }
    else if (previous.hash !== backup.hash) throw new Error("Backup already sealed");
  });
  await storage.sync();
  const saved = await storage.get("copy", { noCache: true });
  if (storage.sql) {
    const rows = storage.sql.exec("SELECT chunk, hash, bookmark FROM radar_seal_v1 ORDER BY part").toArray();
    if (rows.some(r => r.hash !== saved.hash || r.bookmark !== saved.bookmark) ||
        rows.map(r => r.chunk).join("") !== saved.data) throw new Error("Sealed projection mismatch");
  }
  const entries = [...new Map(JSON.parse(saved.data))];
  if (await digest(JSON.stringify(entries)) !== backup.hash || !saved.bookmark) throw new Error("Restore mismatch");
  return { entries, hash: saved.hash };
}

export async function retire(storage, env) {
  const prior = await storage.get("authority");
  if (env.AUTHORITY !== "shadow" || prior?.mode !== "cloud" ||
      !Number.isSafeInteger(Number(env.GENERATION)) || Number(env.GENERATION) <= prior.generation) return;
  const marker = env.RADAR.getByName("stopped:" + prior.generation);
  await marker.stop();
  if (!(await marker.isStopped())) throw new Error("Stop not confirmed");
  console.log(JSON.stringify({ stopped: prior.generation }));
}

export async function prepare(ctx, env, scheduled) {
  const storage = ctx.storage;
  const revision = env.REVISION.id;
  const prior = await storage.get("controller");
  if (scheduled <= prior?.last || Date.now() - scheduled >= 60000 || scheduled > Date.now()) return false;
  await retire(storage, env);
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
    console.log(JSON.stringify({ protected: entries.length, revision, snapshot_bytes: new TextEncoder().encode(backup.data).length, restored: hash, imported: !prior }));
    // Corroborate the most recent shadow record after a restart without
    // replaying a message or revealing a title, URL, or private archive path.
    const last = entries.filter(([key, value]) => key.startsWith("event:") && value.state === "shadow")
      .map(([, value]) => value).sort((a, b) => b.detected - a.detected)[0];
    if (last) console.log(JSON.stringify({ state: "restored", event_id: last.event_id,
      source: last.source, source_at: last.item.published, detected_at: new Date(last.detected).toISOString(),
      persisted_at: last.persisted_at ?? null }));
    // Preserve the longest known REST cooldown from earlier revisions.
    const old = new Map(entries);
    const until = Math.max(old.get("feed:anthropics-repos")?.next ?? 0,
      old.get("feed:github-trending")?.apiRetry ?? 0);
    if (until > Date.now()) await deferAPI(storage, until);
  }
  await storage.put("controller", { revision, last: scheduled });
  return true;
}
