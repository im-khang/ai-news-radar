// A private, immutable projection of the controller's delivery attempts.
// Each attempt also lives in the KV snapshot. Only trusted management SQL
// can read this table externally. It is never exposed over HTTP.
const table = "radar_attempt_v2";
const create = "CREATE TABLE radar_attempt_v2 (" +
  "delivery_id TEXT PRIMARY KEY, record TEXT NOT NULL, status TEXT NOT NULL)";

export const durableMode = "durable-v2";

export function noArchiveBindings(env) {
  return !env.RADAR_ARCHIVE_TOKEN && !env.RADAR_VAULT_REPOSITORY && !env.RADAR_SIGNER_COMMIT &&
    !env.RADAR_VAULT_ID && !env.RADAR_AUTHOR_ID;
}

export function shadowEvidence(env) {
  return env.AUTHORITY === "shadow" && env.RADAR_PROOF_MODE === durableMode &&
    env.DISPATCH_ENABLED === "false" && env.RECEIPT_FROM_UTC === "" && env.RECEIPT_UNTIL_UTC === "" &&
    !env.ORCA_PRODUCTION_URL && !env.ORCA_PRODUCTION_KEY && noArchiveBindings(env);
}

export async function prepareEvidence(storage, env) {
  if (!shadowEvidence(env) && !(env.AUTHORITY === "cloud" && env.RADAR_PROOF_MODE === durableMode)) return;
  const controller = await storage.get("controller");
  if (controller?.revision !== env.REVISION.id) throw new Error("Unprotected revision");
  // prepare() has sealed and read back this revision's pre-migration copy.
  const marker = await storage.get("evidence-table");
  if (marker === undefined) {
    await storage.transaction(async tx => {
      // Never adopt an existing table, even if it appears empty.
      storage.sql.exec(create);
      await tx.put("evidence-table", table);
    });
    await storage.sync();
  } else if (marker !== table) throw new Error("Wrong projection");
}

export function evidenceFor(e, payload, owner, id) {
  if (!e.persisted_at || !(e.detected <= Date.parse(e.persisted_at) &&
      Date.parse(e.persisted_at) <= Date.now())) throw new Error("Missing durable observation");
  const envelope = { kind: "radar_cloud_hit_v2", delivery_id: id, hit: payload };
  return { envelope, source_id: e.item.id, published: e.item.published,
    revision: owner.revision, base: owner.base, generation: owner.generation,
    persisted_at: e.persisted_at, sent_at: owner.mode === "shadow" || e.exclude ? null : e.sent_at,
    disposition: owner.mode === "shadow" ? "shadow" : e.exclude ? "archive-only" : "review" };
}

// On SQLite-backed Durable Objects, SQL in the storage.transaction callback
// participates in the same commit as the KV writes. No network I/O here.
export async function indexEvidence(storage, tx, id, entry) {
  if (entry.record.envelope.delivery_id !== id) throw new Error("Wrong reservation");
  storage.sql.exec("INSERT INTO radar_attempt_v2(delivery_id, record, status) VALUES (?, ?, ?)",
    id, JSON.stringify(entry.record), entry.status);
  await tx.put("attempt:" + id, entry);
}

export async function readReservation(storage, id, expected = "unknown") {
  const entry = await storage.get("attempt:" + id, { noCache: true });
  const result = storage.sql.exec("SELECT record, status FROM radar_attempt_v2 WHERE delivery_id = ?", id).toArray();
  if (entry?.record.envelope.delivery_id !== id || result.length !== 1 || entry.status !== expected ||
      result[0].record !== JSON.stringify(entry.record) || result[0].status !== entry.status)
    throw new Error("Evidence readback failed");
  return entry.record;
}

export async function transitionAttempt(storage, tx, e) {
  if (!e.delivery_id) return;
  const key = "attempt:" + e.delivery_id;
  const row = await tx.get(key);
  if (row?.status !== "unknown" || row.record.sent_at !== e.sent_at ||
      row.record.envelope.hit.event_id !== e.event_id) throw new Error("Wrong reservation");
  const rows = storage.sql.exec("UPDATE radar_attempt_v2 SET status = ? WHERE delivery_id = ? " +
    "AND record = ? AND status = 'unknown' RETURNING status", e.state, e.delivery_id, JSON.stringify(row.record)).toArray();
  if (rows.length !== 1 || rows[0].status !== e.state) throw new Error("Outcome not projected");
  await tx.put(key, { ...row, status: e.state });
}

// An incomplete projection blocks migration. Restore only into an empty
// destination by indexing each verified attempt, never by overwriting rows.
export function verifyProjection(storage, entries) {
  const state = new Map(entries);
  const attempts = entries.filter(([key]) => key.startsWith("attempt:"));
  if (!state.has("evidence-table") && !attempts.length) return;
  if (state.get("evidence-table") !== table) throw new Error("Wrong projection");
  const rows = storage.sql.exec("SELECT delivery_id, record, status FROM radar_attempt_v2").toArray();
  if (rows.length !== attempts.length)
    throw new Error("Evidence count mismatch");
  for (const row of rows) {
    const entry = state.get("attempt:" + row.delivery_id);
    if (entry?.status !== row.status || entry.record.envelope.delivery_id !== row.delivery_id ||
        JSON.stringify(entry.record) !== row.record)
      throw new Error("Evidence mismatch");
  }
}

// Recovery rehearsal only. No RPC exposes this helper. A second import or
// an existing SQL table aborts the transaction, even for an empty KV store.
export async function restoreEntries(storage, entries) {
  if (new Map(entries).size !== entries.length) throw new Error("Duplicate recovery key");
  await storage.transaction(async tx => {
    if ((await tx.list({ limit: 1 })).size) throw new Error("Nonempty recovery target");
    if (new Map(entries).has("evidence-table")) storage.sql.exec(create);
    for (const [key, value] of entries) {
      if (key.startsWith("attempt:")) await indexEvidence(storage, tx, key.slice(8), value);
      else await tx.put(key, value);
    }
    verifyProjection(storage, entries);
  });
  await storage.sync();
}
