export class Refused extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function refusal(response: Response): Promise<Refused> {
  const body: unknown = await response.json().catch(() => null);
  const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
  return new Refused(response.status, typeof detail === "string" ? detail : response.statusText);
}

/**
 * Long polling: hands every new state to `show` until `signal` aborts. Pauses
 * after errors, longer each time, and stops for good when the server says that
 * this caller has no access (401, 404).
 */
export async function follow<T extends { version: string }>(
  load: (query: string, signal: AbortSignal) => Promise<Response>,
  show: (state: T) => void,
  trouble: (error: Refused | null) => void,
  signal: AbortSignal,
  pause: (ms: number) => Promise<void> = (ms) => new Promise((done) => setTimeout(done, ms)),
): Promise<void> {
  let version = "";
  let failures = 0;
  while (!signal.aborted) {
    try {
      const response = await load(version ? `version=${version}&wait=25` : "", signal);
      if (response.status !== 204) {
        if (!response.ok) throw await refusal(response);
        const state = (await response.json()) as T;
        if (signal.aborted) return;
        version = state.version;
        show(state);
      }
      if (failures) trouble(null);
      failures = 0;
    } catch (error) {
      if (signal.aborted) return;
      const refused = error instanceof Refused ? error : new Refused(0, String(error));
      trouble(refused);
      if (refused.status === 401 || refused.status === 404) return;
      await pause(Math.min(1000 * 2 ** failures++, 30_000));
    }
  }
}

/** crypto.randomUUID is missing on plain-HTTP pages. */
export function newKey(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
}
