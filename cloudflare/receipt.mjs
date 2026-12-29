import { request, retryAt, timestamp } from "./github.mjs";

const iso = () => new Date().toISOString();

function windowFor(env, event) {
  const start = timestamp(env.RECEIPT_FROM_UTC);
  const end = timestamp(env.RECEIPT_UNTIL_UTC);
  if (!(start <= timestamp(event.published_at) && start <= timestamp(event.detected_at) &&
        start <= Date.now() && Date.now() < end)) return null;
  let url;
  try {
    url = new URL(env.ORCA_RECEIPT_URL);
  } catch {
    return null;
  }
  if (url.protocol !== "https:" || url.username || url.password || url.hash) return null;
  return { start, end };
}

export async function record(storage, env, event, eligible) {
  const window = eligible && windowFor(env, event);
  const result = await storage.transaction(async tx => {
    const alias = "tag:" + event.repo + ":" + event.tag;
    const known = await tx.get(event.event_id);
    const mapped = await tx.get(alias);
    if (!mapped) await tx.put(alias, event.event_id);
    if (known || mapped) return "duplicate";
    await tx.put(event.event_id, event);
    if (!eligible) return "excluded";
    if (!window) return "observed";
    const previous = await tx.get("receipt");
    if (previous && (previous.end > window.start || previous.state === "unknown")) return "already-claimed";
    await tx.put("receipt", { ...window, event, state: "pending", attempts: 0 });
    return "pending";
  });
  if (result === "duplicate") return result;
  await storage.sync();
  const persisted_at = iso();
  console.log(JSON.stringify({ ...event, persisted_at, state: result }));
  if (result === "pending") return sendPending(storage, env);
  return result;
}

export async function sendPending(storage, env) {
  // Reserve before any network I/O. A crash from this point on must never
  // cause an automatic resend, even if no response was committed.
  const claim = await storage.transaction(async tx => {
    const item = await tx.get("receipt");
    if (!item || item.state !== "pending") return null;
    const window = windowFor(env, item.event);
    if (!window || window.start !== item.start || window.end !== item.end ||
        Date.now() - timestamp(item.event.published_at) > 86400000) {
      await tx.put("receipt", { ...item, state: "expired" });
      return null;
    }
    if (item.next > Date.now()) return null;
    item.state = "unknown";
    item.attempts++;
    delete item.http;
    delete item.responded_at;
    delete item.next;
    item.sent_at = iso();
    await tx.put("receipt", item);
    return item;
  });
  if (!claim) return "idle";
  await storage.sync();
  const payload = { ...claim.event, sent_at: claim.sent_at };
  try {
    if (Date.now() >= claim.end) {
      claim.state = "expired";
    } else {
      console.log(JSON.stringify({ ...payload, state: "attempt", attempt: claim.attempts }));
      const { response } = await request(env.ORCA_RECEIPT_URL, {
        method: "POST", headers: { "Content-Type": "application/json", "Idempotency-Key": payload.event_id },
        body: JSON.stringify(payload),
      }, "status");
      claim.http = response.status;
      claim.responded_at = iso();
      if (response.ok) claim.state = "sent";
      else if (response.status === 429 && claim.attempts < 3) {
        claim.next = retryAt(response, Date.now(), claim.attempts);
        claim.state = claim.next < claim.end ? "pending" : "expired";
      } else if (response.status >= 400 && response.status < 500 && response.status !== 408) {
        claim.state = "error";
      }
    }
  } catch {
    // No response, redirects, HTTP 408 and server failures remain ambiguous.
    claim.state = "unknown";
  }
  await storage.put("receipt", claim);
  console.log(JSON.stringify(claim));
  return claim.state;
}
