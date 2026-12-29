import { durableMode, shadowEvidence, noArchiveBindings, evidenceFor, indexEvidence, readReservation, transitionAttempt } from "./evidence.mjs";
import { api, headers, retryAt, timestamp } from "./github.mjs";
import { registry, local, sources } from "./sources.mjs";
import { digest, classify, line, fresh, signatures } from "./ledger.mjs";

const iso = () => new Date().toISOString();
const waitKey = id => "pending:" + id;
const eventKey = id => "event:" + id;
const historyKey = generation => "stories:" + generation;
const generationOf = env => Number(env.GENERATION);

const sha = value => typeof value === "string" && /^[a-f0-9]{40}$/.test(value);
const pinned = value => /^[1-9]\d{0,15}$/.test(value) && Number.isSafeInteger(Number(value));

function configured(env) {
  // Never downgrade a missing bearer implicitly. URL transport has no v1 path.
  const urlOnly = env.ORCA_TRANSPORT === "secret-url";
  if (urlOnly ? (env.RADAR_PROOF_MODE !== durableMode || env.ORCA_PRODUCTION_KEY !== undefined)
    : (env.ORCA_TRANSPORT !== undefined || !env.ORCA_PRODUCTION_KEY)) return false;
  if (env.AUTHORITY !== "cloud" || env.DISPATCH_ENABLED !== "false" ||
      env.RECEIPT_FROM_UTC !== "" || env.RECEIPT_UNTIL_UTC !== "" ||
      !env.ORCA_PRODUCTION_URL ||
      !sha(registry.sha) || env.HANDOFF_SHA !== registry.sha || !Number.isFinite(timestamp(env.ACTIVATE_AT_UTC)) ||
      env.ORCA_PRODUCTION_URL === env.ORCA_RECEIPT_URL) return false;
  if (env.RADAR_PROOF_MODE === durableMode) {
    if (!noArchiveBindings(env)) return false;
  } else if (env.RADAR_PROOF_MODE !== "github-v1" ||
      !pinned(env.RADAR_AUTHOR_ID) || !pinned(env.RADAR_VAULT_ID) || !sha(env.RADAR_SIGNER_COMMIT) ||
      !env.RADAR_ARCHIVE_TOKEN || !/^im-khang\/[a-zA-Z0-9_-]+$/.test(env.RADAR_VAULT_REPOSITORY)) return false;
  const url = new URL(env.ORCA_PRODUCTION_URL);
  if (env.ORCA_RECEIPT_URL && url.href === new URL(env.ORCA_RECEIPT_URL).href) return false;
  return url.protocol === "https:" && !url.username && !url.password && !url.hash;
}

// Changes in authority are explicit, monotonically fenced deployments.
// The operator must first stop and drain the previous external writer.
export async function fence(storage, env) {
  const generation = generationOf(env);
  if (!Number.isSafeInteger(generation) || generation < 0) throw new Error("Bad generation");
  const cloud = configured(env);
  const mode = cloud ? "cloud" : "shadow";
  const from = cloud ? timestamp(env.ACTIVATE_AT_UTC) : 0;
  const revision = env.REVISION.id;
  return storage.transaction(async tx => {
    const current = await tx.get("authority");
    if (current?.generation > generation) throw new Error("Retired generation");
    const invalid = env.AUTHORITY !== mode || (cloud && (generation === 0 ||
      (generation !== current?.generation && from <= Date.now())));
    const changed = current && (current.mode !== mode || current.from !== from ||
      (cloud && (current.base !== env.HANDOFF_SHA || current.revision !== revision || current.proofMode !== env.RADAR_PROOF_MODE)));
    if (invalid || (changed && generation === current.generation)) throw new Error("Invalid transition");
    if (cloud && current?.mode === "cloud" && (changed || generation !== current.generation)) throw new Error("Drain through shadow");
    if (cloud && (await tx.list({ prefix: "unknown:", limit: 1 })).size) {
      if (current?.mode !== "cloud") throw new Error("Unresolved delivery");
    }
    const next = { generation, mode, from, revision, proofMode: cloud ? env.RADAR_PROOF_MODE : null, base: cloud ? env.HANDOFF_SHA : "" };
    if (!current || current.revision !== revision || generation !== current.generation) await tx.put("authority", next);
    return next;
  });
}

function permits(owner, env, e) {
  return owner?.generation === e.generation && owner.generation === generationOf(env) &&
    (!e.revision || e.revision === env.REVISION.id) && owner.revision === env.REVISION.id && owner.mode === "cloud" &&
    owner.proofMode === env.RADAR_PROOF_MODE && configured(env) &&
    e.detected >= owner.from && Date.now() >= e.detected && !e.item.unverified &&
    (sources[e.source].freshness === "date" || Date.parse(e.item.published) <= Date.now()) &&
    Date.now() - e.detected <= 86400000 && fresh(sources[e.source], e.item, Date.now()) &&
    !Object.hasOwn(registry.seen[e.source], e.item.id);
}

function encode(text) {
  const bytes = new TextEncoder().encode(text);
  let value = "";
  for (let i = 0; i < bytes.length; i += 8192) value += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(value);
}

// Only a fixed, independently configured private repository is writable.
// Never accept a repository, path, callback or branch from an event.
export function dailyPath(e) {
  return "00-inbox/bots/daily/" + local(e.detected).slice(0, 10) + "-radar.md";
}

function archiveAPI(env) {
  const base = api + env.RADAR_VAULT_REPOSITORY;
  const options = { redirect: "manual", headers: { ...headers, Authorization: "Bearer " + env.RADAR_ARCHIVE_TOKEN,
    "Content-Type": "application/json" } };
  async function call(path, body) {
    const r = await fetch(base + path, { ...options, signal: AbortSignal.timeout(6000),
      ...(body ? { method: "PUT", body: JSON.stringify(body) } : {}) });
    if (r.status === 404 && path.endsWith("?ref=main")) {
      await r.body?.cancel();
      return null;
    }
    if (!r.ok) {
      await r.body?.cancel();
      throw Object.assign(new Error("Archive unavailable"), { response: r });
    }
    return r.json();
  }
  return call;
}

function signed(change, env, expected) {
  if (!sha(change?.sha) || (expected && change.sha !== expected) ||
      change.author?.id !== Number(env.RADAR_AUTHOR_ID) ||
      change.commit?.verification?.verified !== true || change.commit.verification.reason !== "valid")
    throw new Error("Unconfirmed signer");
  return change.sha;
}

async function trustedArchive(env) {
  if (!/^im-khang\/[a-zA-Z0-9_-]+$/.test(env.RADAR_VAULT_REPOSITORY) ||
      !pinned(env.RADAR_VAULT_ID) || !pinned(env.RADAR_AUTHOR_ID) || !sha(env.RADAR_SIGNER_COMMIT) ||
      !env.RADAR_ARCHIVE_TOKEN) throw new Error("Missing archive policy");
  const call = archiveAPI(env);
  const repo = await call("");
  if (repo.id !== Number(env.RADAR_VAULT_ID) || repo.private !== true ||
      repo.default_branch !== "main" || repo.full_name !== env.RADAR_VAULT_REPOSITORY)
    throw new Error("Wrong archive");
  signed(await call("/commits/" + env.RADAR_SIGNER_COMMIT), env, env.RADAR_SIGNER_COMMIT);
  return call;
}

function decode(file, path) {
  if (!sha(file?.sha) || file.path !== path || file.type !== "file" || file.encoding !== "base64")
    throw new Error("Unknown archive");
  const bytes = Uint8Array.from(atob(file.content), c => c.charCodeAt(0));
  const value = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  if (encode(value) !== file.content.replace(/\s/g, "")) throw new Error("Invalid encoding");
  return value;
}

async function append(call, e) {
  const file = "/contents/" + dailyPath(e);
  const old = await call(file + "?ref=main");
  const content = old ? decode(old, dailyPath(e)) : "";
  const fields = line(e).split(" | ");
  if (content.split("\n").some(row => {
    const parts = row.split(" | ");
    return parts[1] === fields[1] && parts[3] === fields[3];
  })) return "duplicate";
  const appended = content + (content && !content.endsWith("\n") ? "\n" : "") + line(e) + "\n";
  const result = await call(file, { message: "radar: append verified observation", branch: "main",
    content: encode(appended), ...(old && { sha: old.sha }) });
  if (!sha(result.content?.sha)) throw new Error("No archive proof");
  return result.content.sha;
}

export async function archive(env, e) {
  return append(await trustedArchive(env), e);
}

async function remember(tx, e) {
  const key = historyKey(e.generation);
  const history = await tx.get(key) ?? {};
  const cutoff = Date.now() - registry.window * 60000;
  for (const [k, v] of Object.entries(history)) if (Date.parse(v) < cutoff) delete history[k];
  for (const k of e.signatures) history[k] = iso();
  await tx.put(key, history);
}

async function finish(tx, e, state) {
  e.state = state;
  await tx.put(eventKey(e.event_id), e);
  await tx.delete(waitKey(e.event_id));
  return state;
}

export function bodyFor(e) {
  return { kind: "radar_cloud_hit_v1", event_id: e.event_id, source: e.source, generation: e.generation,
    detected_at: new Date(e.detected).toISOString(), radar_file: dailyPath(e), lines: [line(e)] };
}

// Create only. The receiver independently reads this path at the authorizing
// commit, then verifies the exact daily blob at that same commit.
export async function authorize(env, e) {
  if (e.revision !== env.REVISION.id) throw new Error("Retired proof");
  const call = await trustedArchive(env);
  const key = await digest(e.event_id);
  const proof = "radar-evidence/v1/" + e.generation + "/" + key + ".json";
  const path = "/contents/" + proof;
  const payload = bodyFor(e);
  const record = { kind: "radar_send_authorization_v1", generation: e.generation, revision: e.revision,
    event_id: e.event_id, source: e.source, source_id: e.item.id, detected_at: payload.detected_at,
    published: e.item.published, sha256: await digest(JSON.stringify(payload)) };
  const history = () => call("/commits?sha=main&per_page=2&path=" + encodeURIComponent(proof));
  let changes = await history(), expected;
  if (!Array.isArray(changes)) throw new Error("Unknown history");
  if (!changes.length) {
    const blob = await append(call, e);
    // An old line or a lost response to the first write is ambiguous.
    // Only resume from a complete, independently verifiable proof.
    if (blob === "duplicate" || e.exclude) return blob;
    const result = await call(path, { message: "radar: authorize one review event", branch: "main",
      content: encode(JSON.stringify({ ...record, blob })) });
    expected = result.commit?.sha;
    if (!sha(expected)) throw new Error("Unconfirmed proof");
    changes = await history();
  }
  if (!Array.isArray(changes) || changes.length !== 1 || e.exclude) throw new Error("Conflicting proof");
  const change = changes[0], commit = signed(change, env, expected);
  const at = timestamp(change.commit.committer?.date);
  if (!(at >= Math.floor(e.detected / 1000) * 1000 && at <= Date.now())) throw new Error("Invalid proof time");
  const ref = "?ref=" + commit;
  const raw = decode(await call(path + ref), proof);
  const daily = await call("/contents/" + dailyPath(e) + ref);
  const text = decode(daily, dailyPath(e));
  if (raw !== JSON.stringify({ ...record, blob: daily.sha }) ||
      text.split(/\r?\n/).filter(row => row === line(e)).length !== 1) throw new Error("Mismatched evidence");
  e.authorized_commit = commit;
  return daily.sha;
}

// A write-once stop marker lives outside the changing ledger. A higher
// shadow generation can revoke a writer even when its snapshot cannot fit.
export async function stopped(env, generation) {
  return env.RADAR.getByName("stopped:" + generation).isStopped();
}

export async function deliver(storage, env, id, save = authorize) {
  const e = await storage.transaction(async tx => {
    const item = await tx.get(eventKey(id));
    if (!item || !["ready", "retry"].includes(item.state) || item.next > Date.now()) return null;
    if (!permits(await tx.get("authority"), env, item)) {
      await finish(tx, item, "held");
      return null;
    }
    item.state = "archiving";
    item.revision ??= env.REVISION.id;
    item.started = Date.now();
    await tx.put(eventKey(id), item);
    return item;
  });
  if (!e) return "idle";
  let blob;
  try {
    if (await stopped(env, e.generation)) return storage.transaction(tx => finish(tx, e, "held"));
    if (env.RADAR_PROOF_MODE === durableMode) {
      if (!e.persisted_at || !await storage.get("evidence-table")) throw new Error("Missing evidence storage");
    } else blob = await save(env, e);
  } catch (err) {
    e.archive_attempts = (e.archive_attempts ?? 0) + 1;
    e.next = retryAt(err.response, Date.now(), e.archive_attempts);
    e.state = e.archive_attempts >= 3 ? "archive-held" : "retry";
    await storage.transaction(async tx => {
      const current = await tx.get(eventKey(id));
      if (current?.state !== "archiving" || current.started !== e.started) return;
      if (e.state === "archive-held") return finish(tx, e, e.state);
      await tx.put(eventKey(id), e);
    });
    return "archive-error";
  }
  const payload = bodyFor(e);
  const delivery = env.RADAR_PROOF_MODE === durableMode ? crypto.randomUUID() : null;
  const proof = await digest(JSON.stringify(payload));
  const status = await storage.transaction(async tx => {
    const active = await tx.get(eventKey(id));
    if (active.state !== "archiving" || active.started !== e.started) return "idle";
    const owner = await tx.get("authority");
    if (!permits(owner, env, e)) return finish(tx, e, "held");
    if (delivery) {
      if (await tx.get("attempt:" + delivery)) throw new Error("Duplicate attempt");
      e.delivery_id = delivery;
      if (!e.exclude) e.sent_at = iso();
      const record = evidenceFor(e, payload, owner, delivery);
      await indexEvidence(storage, tx, delivery, { record, status: e.exclude ? "archive-only" : "unknown" });
    } else e.blob = blob;
    if (blob === "duplicate" || e.exclude) return finish(tx, e, blob === "duplicate" ? "duplicate" : "archive-only");
    e.proof = proof;
    e.attempts = (e.attempts ?? 0) + 1;
    if (!delivery) e.sent_at = iso();
    await tx.put("unknown:" + id, e.sent_at);
    await remember(tx, e);
    return finish(tx, e, "unknown");
  });
  if (status !== "unknown" && !(delivery && status === "archive-only")) return status;
  await storage.sync();
  const wire = delivery ? (await readReservation(storage, delivery, status)).envelope : payload;
  if (status === "archive-only") return status;
  if (JSON.stringify(delivery ? wire.hit : wire) !== JSON.stringify(payload)) throw new Error("Mismatched reservation");
  if (await stopped(env, e.generation) || !permits(await storage.get("authority"), env, e)) return "unknown";
  console.log(JSON.stringify({ state: "attempt", event_id: id, proof, generation: e.generation, sent_at: e.sent_at, blob }));
  let r;
  try {
    r = await fetch(env.ORCA_PRODUCTION_URL, { method: "POST", redirect: "manual", signal: AbortSignal.timeout(5000),
      headers: { "Content-Type": "application/json",
        ...(env.ORCA_TRANSPORT === "secret-url" ? {} : { Authorization: "Bearer " + env.ORCA_PRODUCTION_KEY }),
        "Idempotency-Key": id }, body: JSON.stringify(wire) });
    await r.body?.cancel();
  } catch { return "unknown"; }
  e.http = r.status;
  e.responded_at = iso();
  await storage.transaction(async tx => {
    const current = await tx.get(eventKey(id));
    if (current?.state !== "unknown" || current.sent_at !== e.sent_at) return;
    if (r.ok) e.state = "accepted";
    else if (r.status === 429 && e.attempts < 3 && permits(await tx.get("authority"), env, e)) {
      e.state = "retry";
      e.next = retryAt(r, Date.now(), e.attempts);
      await tx.put(waitKey(id), true);
    } else if (r.status >= 400 && r.status < 500 && r.status !== 408) e.state = "error";
    if (e.state !== "unknown") {
      await transitionAttempt(storage, tx, e);
      await tx.delete("unknown:" + id);
    }
    await tx.put(eventKey(id), e);
  });
  console.log(JSON.stringify({ event_id: id, state: e.state, http: e.http, responded_at: e.responded_at }));
  return e.state;
}

// A reviewed deployment may reconcile exactly one unknown attempt. The
// receiver operator must attest absence or receipt against the attempt time.
export async function reconcile(storage, env) {
  if (!env.RECONCILE_ID || !env.RECONCILE_SENT_AT) return;
  return storage.transaction(async tx => {
    const e = await tx.get(eventKey(env.RECONCILE_ID));
    if (e?.state !== "unknown" || e.sent_at !== env.RECONCILE_SENT_AT || (await tx.get("unknown:" + e.event_id)) !== e.sent_at) return;
    if (env.RECONCILE_RESULT === "received") e.state = "confirmed";
    else if (env.RECONCILE_RESULT === "absent") {
      const active = permits(await tx.get("authority"), env, e);
      e.state = active && e.attempts < 3 ? "retry" : "absent";
      if (e.state === "retry") await tx.put(waitKey(e.event_id), true);
    } else return;
    await tx.put(eventKey(e.event_id), e);
    await transitionAttempt(storage, tx, e);
    await tx.delete("unknown:" + e.event_id);
  });
}

export async function flush(storage, env, owner, priorityOnly = false) {
  const queued = [...(await storage.list({ prefix: "pending:", limit: 64 })).keys()].map(k => k.slice(8));
  if (!queued.length) return {};
  const events = [...(await storage.get(queued.map(eventKey))).values()]
    .filter(e => !priorityOnly || e.event_id.startsWith("github:"));
  const history = await storage.get(historyKey(owner.generation)) ?? {};
  const at = Date.now();
  const candidates = events.filter(e => !e.state && e.generation === owner.generation);
  classify(candidates, history, at);
  const stats = {};
  const count = k => { stats[k] = (stats[k] ?? 0) + 1; };
  let attempts = 0;
  for (const e of events) {
    if (e.generation !== owner.generation) {
      count(await storage.transaction(tx => finish(tx, e, "held")));
      continue;
    }
    if (!e.state) {
      if (["daily_cap", "before_cutover"].includes(e.item.webhook_exclude)) {
        count(await storage.transaction(tx => finish(tx, e, "held")));
        continue;
      }
      // Ranking is a discovery signal. It cannot renew publication time.
      if (env.RADAR_PROOF_MODE === durableMode && sources[e.source].freshness === "none" &&
          at - Date.parse(e.item.published) > 86400000) e.exclude ||= "old-publication";
      e.signatures = signatures(e.item);
      if (owner.mode === "shadow" || e.detected < owner.from) {
        await storage.transaction(async tx => {
          if (owner.mode === "shadow" && shadowEvidence(env) && e.persisted_at &&
              e.generation === owner.generation && !await tx.get("sample:" + owner.revision)) {
            const id = crypto.randomUUID();
            const record = evidenceFor(e, bodyFor(e), { ...owner, base: registry.sha }, id);
            await indexEvidence(storage, tx, id, { record, status: "shadow" });
            await tx.put("sample:" + owner.revision, id);
          }
          if (!e.exclude && owner.mode === "shadow") await remember(tx, e);
          await finish(tx, e, "shadow");
        });
        count(e.exclude || "observed");
        continue;
      }
      e.state = "ready";
      await storage.put(eventKey(e.event_id), e);
    }
    if (e.state === "archiving" && at - e.started > 60000) {
      e.state = "retry";
      await storage.put(eventKey(e.event_id), e);
    }
    if (attempts < 3 && !(e.next > at)) {
      attempts++;
      count(await deliver(storage, env, e.event_id));
    }
  }
  return stats;
}
