export type SiClientOptions = {
  /** SI API base URL, e.g. `http://localhost:8000`. A trailing slash is ignored. */
  baseUrl: string;
  /** SI API key, sent as an `Authorization: Bearer <key>` header. Never logged or included in errors. */
  apiKey: string;
  /** Per-request timeout in milliseconds. Default 30 000. */
  timeoutMs?: number;
};

export type SiRequestOptions = {
  /** Overrides the client's per-request timeout. */
  timeoutMs?: number;
  /** Aborts the request early, e.g. when a Temporal activity is cancelled. */
  signal?: AbortSignal;
};

/** An HTTP error response from SI. `message` carries SI's `detail`, never request headers. */
export class SiApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly method: string;
  readonly path: string;

  constructor(status: number, detail: string, method: string, path: string) {
    super(`SI ${method} ${path} failed with HTTP ${status}: ${detail}`);
    this.name = 'SiApiError';
    this.status = status;
    this.detail = detail;
    this.method = method;
    this.path = path;
  }

  /** 408, 425, 429 and 5xx can succeed on a later attempt; other 4xx cannot. */
  get retryable(): boolean {
    return this.status === 408 || this.status === 425 || this.status === 429 || this.status >= 500;
  }
}

/** The request never produced an HTTP response: DNS, connection refused, reset, or timeout. */
export class SiNetworkError extends Error {
  readonly method: string;
  readonly path: string;
  readonly timedOut: boolean;

  constructor(method: string, path: string, cause: unknown) {
    const timedOut = cause instanceof Error && cause.name === 'TimeoutError';
    super(`SI ${method} ${path} ${timedOut ? 'timed out' : `failed: ${describe(cause)}`}`, { cause });
    this.name = 'SiNetworkError';
    this.method = method;
    this.path = path;
    this.timedOut = timedOut;
  }
}

export class SiClient {
  readonly baseUrl: string;
  readonly timeoutMs: number;
  // Private field: keeps the key out of JSON.stringify, console.log and util.inspect output.
  readonly #apiKey: string;

  constructor({ baseUrl, apiKey, timeoutMs = 30_000 }: SiClientOptions) {
    if (!baseUrl) throw new Error('SI baseUrl is required (set SI_API_URL)');
    if (!apiKey) throw new Error('SI apiKey is required (set SI_API_KEY)');
    let end = baseUrl.length;
    while (end > 0 && baseUrl[end - 1] === '/') end -= 1;
    this.baseUrl = baseUrl.slice(0, end);
    this.#apiKey = apiKey;
    this.timeoutMs = timeoutMs;
  }

  get<T>(path: string, options?: SiRequestOptions): Promise<T> {
    return this.request<T>('GET', path, undefined, options);
  }

  post<T>(path: string, body: unknown, options?: SiRequestOptions): Promise<T> {
    return this.request<T>('POST', path, body, options);
  }

  async request<T>(method: string, path: string, body?: unknown, options: SiRequestOptions = {}): Promise<T> {
    const timeout = AbortSignal.timeout(options.timeoutMs ?? this.timeoutMs);
    const signal = options.signal ? AbortSignal.any([timeout, options.signal]) : timeout;
    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.#apiKey}`,
      Accept: 'application/json',
    };
    if (body !== undefined) headers['Content-Type'] = 'application/json';

    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
      });
    } catch (error) {
      if (options.signal?.aborted) throw options.signal.reason ?? error;
      throw new SiNetworkError(method, path, error);
    }

    const text = await response.text();
    if (!response.ok) {
      throw new SiApiError(response.status, errorDetail(text, response.statusText), method, path);
    }
    if (text === '') return undefined as T;
    try {
      return JSON.parse(text) as T;
    } catch {
      throw new SiApiError(response.status, 'Response was not valid JSON', method, path);
    }
  }
}

// FastAPI returns `{"detail": "..."}`, or `{"detail": [{loc, msg}, ...]}` for validation errors.
function errorDetail(text: string, fallback: string): string {
  try {
    const parsed = JSON.parse(text) as { detail?: unknown; error?: { message?: unknown } | unknown };
    const { detail } = parsed;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((item: { loc?: unknown[]; msg?: unknown }) =>
          [Array.isArray(item?.loc) ? item.loc.join('.') : '', String(item?.msg ?? '')].filter(Boolean).join(': '),
        )
        .join('; ');
    }
    const error = parsed.error;
    if (typeof error === 'string') return error;
    if (error && typeof error === 'object' && typeof (error as { message?: unknown }).message === 'string') {
      return (error as { message: string }).message;
    }
  } catch {
    // Not JSON: fall through to a trimmed body.
  }
  return text.trim().slice(0, 500) || fallback || 'Request failed';
}

function describe(cause: unknown): string {
  if (cause instanceof Error) {
    const inner = cause.cause instanceof Error ? ` (${cause.cause.message})` : '';
    return `${cause.message}${inner}`;
  }
  return String(cause);
}
