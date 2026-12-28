export class ApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string) {
    super(code);
    this.status = status;
    this.code = code;
  }
}

let sessionToken = "";

export async function bootstrapSession(): Promise<boolean> {
  const hash = window.location.hash;
  const match = /^#token=([A-Za-z0-9_-]+)$/.exec(hash);
  // Immediately clear one-time launch token from URL history before any network call.
  history.replaceState(null, "", "/");
  if (!match) {
    return false;
  }
  const resp = await fetch("/api/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: match[1] }),
  });
  if (!resp.ok) {
    return false;
  }
  const data = (await resp.json()) as { session?: string };
  if (!data.session) {
    return false;
  }
  sessionToken = data.session;
  return true;
}

export async function apiPost<T>(
  route: string,
  body: Record<string, unknown> = {},
  options?: { poll?: boolean }
): Promise<T> {
  if (!sessionToken) {
    throw new ApiError(403, "not_authenticated");
  }
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-MemCore-Session": sessionToken,
  };
  if (options?.poll) {
    headers["X-MemCore-Poll"] = "1";
  }
  const resp = await fetch(`/api/${route}`, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
  let payload: Record<string, unknown> = {};
  try {
    payload = (await resp.json()) as Record<string, unknown>;
  } catch {
    payload = {};
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, typeof payload.code === "string" ? payload.code : "operation_failed");
  }
  return payload as T;
}

export function clearSessionToken(): void {
  sessionToken = "";
}
