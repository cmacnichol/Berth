// The management API, which is all this page uses. The browser sends the session's cookie itself.

const ROOT = "/api/v1/";

export class Refused extends Error {
  constructor(status, data) {
    super(data?.error?.message ?? `Berth answered with status ${status}.`);
    this.status = status;
    this.code = data?.error?.code ?? null;
    this.data = data ?? {};
  }
  get reasons() {
    return this.data.reasons ?? [];
  }
}

export class NoAnswer extends Error {}

let onSignedOut = () => {};
export function whenSignedOut(action) {
  onSignedOut = action;
}

// Names are the user's, and `constructor` is a valid one. These objects inherit nothing, so looking a
// name up finds only what Berth sent.
const bare = (_key, value) =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? Object.assign(Object.create(null), value)
    : value;

async function read(answer) {
  try {
    return JSON.parse(await answer.text(), bare);
  } catch {
    return null;
  }
}

export async function call(method, path, { body, query, key } = {}) {
  const asked = new URLSearchParams(query);
  const headers = {};
  if (key !== undefined) headers.Authorization = `Bearer ${key}`;
  let answer;
  let data;
  try {
    answer = await fetch(ROOT + path + (asked.size ? `?${asked}` : ""), {
      method,
      headers,
      body: body === undefined ? undefined : typeof body === "string" ? body : JSON.stringify(body),
      cache: "no-store",
    });
    data = await read(answer);
  } catch {
    throw new NoAnswer("Berth does not answer.");
  }
  if (answer.ok) return data;
  const refused = new Refused(answer.status, data);
  if (answer.status === 401 && key === undefined) onSignedOut();
  throw refused;
}

export const entryPath = (kind, name) => `${kind}/${encodeURIComponent(name)}`;
