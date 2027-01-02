import type { components, paths } from './openapi.ts';

export type Schemas = components['schemas'];

type Method = 'get' | 'post' | 'patch' | 'delete';
/** Paths of the SI API that support a method. */
export type PathOf<M extends Method> = {
  [P in keyof paths]: paths[P] extends Record<M, { responses: unknown }> ? P : never;
}[keyof paths];
type Operation<M extends Method, P extends PathOf<M>> = NonNullable<paths[P][M]>;
type Json<T> = T extends { content: { 'application/json': infer Body } } ? Body : never;

/** The JSON a route answers with; `undefined` for 204 and `unknown` when undocumented. */
export type ResponseOf<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { responses: infer R }
    ? R extends { 200: infer T }
      ? Json<T>
      : R extends { 201: infer T }
        ? Json<T>
        : undefined
    : never;
export type BodyOf<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { requestBody?: infer B } ? Json<NonNullable<B>> : never;
type RequestBodyOf<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { requestBody?: infer B } ? NonNullable<B> : never;
type FormBodyOf<M extends Method, P extends PathOf<M>> =
  RequestBodyOf<M, P> extends { content: { 'multipart/form-data': unknown } } ? FormData : never;
export type QueryOf<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { parameters: { query?: infer Q } } ? NonNullable<Q> : never;
type PathParamsOf<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { parameters: { path: infer Params } } ? Params : never;
type HasBody<M extends Method, P extends PathOf<M>> =
  [RequestBodyOf<M, P>] extends [never] ? false : true;
type RequiredBody<M extends Method, P extends PathOf<M>> =
  Operation<M, P> extends { requestBody: unknown } ? true : false;
type RequiresOptions<M extends Method, P extends PathOf<M>> =
  [PathParamsOf<M, P>] extends [never] ? RequiredBody<M, P> : true;

export type CallOptions = {
  /** Aborts the request, or stops reading a stream. */
  signal?: AbortSignal;
  /** Overrides the client's timeout. For streams it limits the wait for the first byte. */
  timeoutMs?: number;
};

export type RequestOptions<M extends Method, P extends PathOf<M>> = CallOptions
  & ([PathParamsOf<M, P>] extends [never] ? { params?: never } : { params: PathParamsOf<M, P> })
  & (HasBody<M, P> extends true
    ? RequiredBody<M, P> extends true
      ? { body: BodyOf<M, P> | FormBodyOf<M, P> }
      : { body?: BodyOf<M, P> | FormBodyOf<M, P> }
    : { body?: never })
  & {
  query?: QueryOf<M, P>;
};

export type SiClientOptions = {
  /** Default: `SI_API_URL`, then `http://localhost:8000`. */
  baseUrl?: string;
  /** Default: `SI_API_KEY`. Keep keys on the server; never ship one to a browser. */
  apiKey?: string;
  /** Per-request timeout in milliseconds. Default 60 000. */
  timeoutMs?: number;
  /** Replaces the global `fetch`, for tests or a proxy. */
  fetch?: typeof fetch;
};

export type WaitOptions = CallOptions & {
  /** How long to wait for the run, in milliseconds. Default 120 000. */
  waitMs?: number;
  /** Time between polls, in milliseconds. Default 250. */
  intervalMs?: number;
};

/** Values for a prompt's `{placeholders}`. */
export type Variables = NonNullable<BodyOf<'post', '/v1/prompts/{name}/{version}/render'>['variables']>;
export type ChatInput = string | BodyOf<'post', '/v1/chat/completions'>['messages'];
export type ChatOptions = Omit<
  BodyOf<'post', '/v1/chat/completions'>,
  'messages' | 'stream'
>;

type RawOptions = {
  params?: Record<string, string | number>;
  query?: unknown;
  body?: unknown;
  headers?: Record<string, string>;
};

/** An SI failure. HTTP errors carry the status and any `Retry-After` seconds. */
export class SiError extends Error {
  readonly status: number | undefined;
  readonly retryAfter: number | undefined;

  constructor(message: string, options: { status?: number; retryAfter?: number; cause?: unknown } = {}) {
    super(message, { cause: options.cause });
    this.name = 'SiError';
    this.status = options.status;
    this.retryAfter = options.retryAfter;
  }
}

const PENDING = new Set(['queued', 'running', 'cancelling']);

function environment(name: string): string | undefined {
  return typeof process === 'undefined' ? undefined : process.env?.[name];
}

/** Quote a value so it stays one path segment; `.` and `..` would change the endpoint. */
function segment(value: string | number): string {
  const text = String(value);
  if (text === '.' || text === '..') throw new SiError('Path parameters cannot be . or ..');
  return encodeURIComponent(text);
}

/**
 * Project-scoped SI client. Failures always reject with {@link SiError}.
 *
 * `request` reaches every endpoint, typed from the OpenAPI document. The other methods are
 * shorthands for common ones.
 */
export class SiClient {
  readonly baseUrl: string;
  readonly timeoutMs: number;
  // Private fields stay out of JSON.stringify and console.log.
  readonly #apiKey: string;
  readonly #fetch: typeof fetch;

  constructor(options: SiClientOptions = {}) {
    const key = options.apiKey ?? environment('SI_API_KEY');
    if (!key) throw new TypeError('Set SI_API_KEY or pass apiKey');
    this.#apiKey = key;
    const baseUrl = options.baseUrl ?? environment('SI_API_URL') ?? 'http://localhost:8000';
    let end = baseUrl.length;
    while (end > 0 && baseUrl[end - 1] === '/') end--;
    this.baseUrl = baseUrl.slice(0, end);
    this.timeoutMs = options.timeoutMs ?? 60_000;
    this.#fetch = options.fetch ?? ((input, init) => fetch(input, init));
  }

  // Requests

  /** Call any endpoint: `si.request('get', '/v1/runs/{run_id}', { params: { run_id } })`. */
  async request<M extends Method, P extends PathOf<M>>(
    method: M, path: P,
    ...args: RequiresOptions<M, P> extends true
      ? [options: RequestOptions<M, P>]
      : [options?: RequestOptions<M, P>]
  ): Promise<ResponseOf<M, P>> {
    const options = (args[0] ?? {}) as RequestOptions<M, P>;
    const body = options.body as unknown;
    if (method === 'post' && path === '/v1/chat/completions'
        && body !== undefined && !(body instanceof FormData)
        && typeof body === 'object' && body !== null
        && 'stream' in body && body.stream === true) {
      throw new SiError('Streaming chat requests must use stream()');
    }
    const controller = new AbortController();
    const stop = this.#deadline(controller, options);
    try {
      const response = await this.#send(method, path, options as RawOptions, controller.signal);
      const text = await response.text();
      return (text ? JSON.parse(text) : undefined) as ResponseOf<M, P>;
    } catch (error) {
      throw this.#failure(error, controller, method, path);
    } finally {
      stop();
    }
  }

  #deadline(controller: AbortController, options: CallOptions): () => void {
    const abort = () => controller.abort(options.signal?.reason);
    if (options.signal?.aborted) abort();
    options.signal?.addEventListener('abort', abort, { once: true });
    const wait = options.timeoutMs ?? this.timeoutMs;
    const timer = setTimeout(
      () => controller.abort(new SiError(`SI did not answer within ${wait} ms`)), wait);
    return () => {
      clearTimeout(timer);
      options.signal?.removeEventListener('abort', abort);
    };
  }

  #failure(error: unknown, controller: AbortController, method: string, path: string): unknown {
    if (error instanceof SiError) return error;
    // The caller's own abort reason passes through, as with fetch.
    if (controller.signal.aborted) return controller.signal.reason;
    const reason = error instanceof Error ? error.message : String(error);
    return new SiError(`SI ${method.toUpperCase()} ${path} failed: ${reason}`, { cause: error });
  }

  async #send(
    method: string,
    path: string,
    options: RawOptions,
    signal: AbortSignal,
  ): Promise<Response> {
    const url = new URL(this.baseUrl + path.replace(/\{(\w+)\}/g, (_, name: string) => {
      const value = options.params?.[name];
      if (value === undefined || value === '') throw new SiError(`Missing path parameter ${name}`);
      return segment(value);
    }));
    for (const [name, value] of Object.entries(options.query ?? {})) {
      if (value !== undefined && value !== null) url.searchParams.set(name, String(value));
    }
    const form = options.body instanceof FormData;
    const response = await this.#fetch(url, {
      method: method.toUpperCase(),
      headers: {
        Authorization: ['Bearer', this.#apiKey].join(' '),
        ...(options.body !== undefined && !form ? { 'Content-Type': 'application/json' } : {}),
        ...options.headers,
      },
      body: form ? (options.body as FormData)
        : options.body === undefined ? undefined : JSON.stringify(options.body),
      signal,
    });
    if (!response.ok) {
      const header = response.headers.get('retry-after') ?? '';
      const retryAfter = /^\d+$/.test(header) ? Number(header) : undefined;
      const hint = retryAfter === undefined ? '' : ` (retry after ${retryAfter}s)`;
      const text = (await response.text()).slice(0, 1000);
      throw new SiError(`SI returned HTTP ${response.status}: ${text}${hint}`,
        { status: response.status, retryAfter });
    }
    return response;
  }

  /** Server-sent JSON events until the `[DONE]` sentinel. */
  async *#events<T>(
    method: string, path: string,
    options: CallOptions & RawOptions,
  ): AsyncGenerator<T, void, undefined> {
    const controller = new AbortController();
    let stop = this.#deadline(controller, options);
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    try {
      const response = await this.#send(method, path, options, controller.signal);
      if (!response.body) throw new SiError('SI returned an empty stream');
      const decoder = new TextDecoder();
      reader = response.body.getReader();
      const bodyReader = reader;
      let buffer = '';
      let firstRead = true;
      const read = () => new Promise<ReadableStreamReadResult<Uint8Array>>((resolve, reject) => {
        if (controller.signal.aborted) {
          reject(controller.signal.reason);
          return;
        }
        const abort = () => reject(controller.signal.reason);
        controller.signal.addEventListener('abort', abort, { once: true });
        bodyReader.read().then(
          (value) => {
            controller.signal.removeEventListener('abort', abort);
            resolve(value);
          },
          (error) => {
            controller.signal.removeEventListener('abort', abort);
            reject(error);
          },
        );
      });
      for (;;) {
        const { done, value } = await read();
        if (firstRead && !done && value.byteLength > 0) {
          firstRead = false;
          // The deadline covers response headers and the first body byte, but not the stream lifetime.
          stop();
          const abort = () => controller.abort(options.signal?.reason);
          options.signal?.addEventListener('abort', abort, { once: true });
          stop = () => options.signal?.removeEventListener('abort', abort);
          if (options.signal?.aborted) abort();
        }
        buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() ?? '';
        for (const line of lines) {
          if (!line.startsWith('data:')) continue;
          const data = line.slice(5).trim();
          if (data === '[DONE]') return;
          yield JSON.parse(data) as T;
        }
        if (done) throw new SiError('SI closed the stream before it was complete');
      }
    } catch (error) {
      throw this.#failure(error, controller, method, path);
    } finally {
      stop();
      // Also releases the connection when the caller stops iterating early.
      controller.abort();
      if (reader) {
        void reader.cancel().catch(() => {});
        reader.releaseLock();
      }
    }
  }

  // Account

  /** The calling key's name, role, project and user. */
  me() { return this.request('get', '/v1/me'); }

  // Chat

  chat(input: ChatInput, options: ChatOptions & CallOptions = {}) {
    const { signal, timeoutMs, ...body } = options;
    return this.request('post', '/v1/chat/completions', {
      signal, timeoutMs, body: { ...body, messages: messages(input) },
    });
  }

  /** Yields the answer's text as it arrives. */
  async *stream(input: ChatInput, options: ChatOptions & CallOptions = {}):
      AsyncGenerator<string, void, undefined> {
    const { signal, timeoutMs, ...body } = options;
    if (body.tools?.length) {
      throw new SiError('SI streaming does not support tool calls; use chat() and execute the returned tool calls');
    }
    type Chunk = { error?: unknown; choices?: { delta?: { content?: string } }[] };
    for await (const chunk of this.#events<Chunk>('post', '/v1/chat/completions', {
      signal, timeoutMs, body: { ...body, messages: messages(input), stream: true },
    })) {
      if (chunk.error !== undefined) throw new SiError(JSON.stringify(chunk.error));
      for (const choice of chunk.choices ?? []) {
        if (choice.delta?.content) yield choice.delta.content;
      }
    }
  }

  // Knowledge

  collections() { return this.request('get', '/v1/collections'); }

  createCollection(name: string) {
    return this.request('post', '/v1/collections', { body: { name } });
  }

  deleteCollection(id: string) {
    return this.request('delete', '/v1/collections/{collection_id}', { params: { collection_id: id } });
  }

  /** Index a file: `si.ingest(id, new Blob([text]), 'guide.md')`. */
  ingest(collectionId: string, file: Blob, name: string) {
    const body = new FormData();
    body.set('file', file, name);
    return this.request('post', '/v1/collections/{collection_id}/documents', {
      params: { collection_id: collectionId }, body,
    });
  }

  search(collectionId: string, query: string, limit = 5) {
    return this.request('post', '/v1/collections/{collection_id}/search', {
      params: { collection_id: collectionId }, body: { query, limit },
    });
  }

  // Agents

  agents() { return this.request('get', '/v1/agents'); }

  getAgent(id: string) {
    return this.request('get', '/v1/agents/{agent_id}', { params: { agent_id: id } });
  }

  createAgent(definition: Schemas['AgentCreate']) {
    return this.request('post', '/v1/agents', { body: definition });
  }

  updateAgent(id: string, changes: Schemas['AgentPatch']) {
    return this.request('patch', '/v1/agents/{agent_id}', { params: { agent_id: id }, body: changes });
  }

  /** Delete an agent with its run history; fails while it has active runs. */
  deleteAgent(id: string) {
    return this.request('delete', '/v1/agents/{agent_id}', { params: { agent_id: id } });
  }

  agentReleases(id: string) {
    return this.request('get', '/v1/agents/{agent_id}/releases', { params: { agent_id: id } });
  }

  /** Freeze the agent's current configuration as its next release. */
  releaseAgent(id: string, notes = '') {
    return this.request('post', '/v1/agents/{agent_id}/releases', {
      params: { agent_id: id }, body: { notes },
    });
  }

  /** Point a label such as `production` at a release; an earlier one is a rollback. */
  setAgentLabel(id: string, label: string, version: number) {
    return this.request('post', '/v1/agents/{agent_id}/labels', {
      params: { agent_id: id }, body: { label, version },
    });
  }

  // Runs

  /** Queue a run and return at once; `release` picks a version, `latest` or a label. */
  startRun(agentId: string, input: string, options: Omit<Schemas['RunCreate'], 'input'> & CallOptions = {}) {
    const { signal, timeoutMs, ...body } = options;
    return this.request('post', '/v1/agents/{agent_id}/runs', {
      signal, timeoutMs, params: { agent_id: agentId }, body: { ...body, input },
    });
  }

  /** Start a run and wait until it completes or needs approval; other outcomes reject. */
  async runAgent(
    agentId: string, input: string,
    options: Omit<Schemas['RunCreate'], 'input' | 'background'> & WaitOptions = {},
  ) {
    const { waitMs, intervalMs, ...start } = options;
    const run = await this.startRun(agentId, input, start);
    return settled(await this.waitForRun(run, {
      waitMs, intervalMs, signal: options.signal, timeoutMs: options.timeoutMs,
    }));
  }

  /** Newest first, without transcripts or events; use `getRun` for details. */
  runs(query: QueryOf<'get', '/v1/runs'> = {}) { return this.request('get', '/v1/runs', { query }); }

  getRun(id: string, options: CallOptions = {}) {
    return this.request('get', '/v1/runs/{run_id}', { ...options, params: { run_id: id } });
  }

  /** Poll until the run stops progressing on its own; the outcome is not judged. */
  async waitForRun(run: string | Schemas['Run'], options: WaitOptions = {}): Promise<Schemas['Run']> {
    const { waitMs = 120_000, intervalMs = 250, ...call } = options;
    const deadline = Date.now() + waitMs;
    const request = (id: string) => {
      const remaining = Math.max(1, deadline - Date.now());
      const timeoutMs = Math.min(call.timeoutMs ?? this.timeoutMs, remaining);
      return this.getRun(id, { ...call, timeoutMs });
    };
    let current = typeof run === 'string' ? await request(run) : run;
    while (PENDING.has(current.status)) {
      const remaining = deadline - Date.now();
      if (remaining <= 0) throw new SiError(`Run ${current.id} is still ${current.status}`);
      await sleep(Math.min(intervalMs, remaining), call.signal);
      if (Date.now() >= deadline) throw new SiError(`Run ${current.id} is still ${current.status}`);
      current = await request(current.id);
    }
    return current;
  }

  /** Persisted run events, until the run completes, pauses or stops. */
  runEvents(id: string, options: CallOptions & { lastEventId?: number } = {}) {
    const { lastEventId, ...call } = options;
    return this.#events<Schemas['RunEvent']>('get', '/v1/runs/{run_id}/events', {
      ...call, params: { run_id: id },
      headers: lastEventId === undefined ? {} : { 'Last-Event-ID': String(lastEventId) },
    });
  }

  approveRun(id: string, approved = true) {
    return this.request('post', '/v1/runs/{run_id}/approve', { params: { run_id: id }, body: { approved } });
  }

  cancelRun(id: string) {
    return this.request('post', '/v1/runs/{run_id}/cancel', { params: { run_id: id } });
  }

  /** Requeue an interrupted run. */
  resumeRun(id: string) {
    return this.request('post', '/v1/runs/{run_id}/resume', {
      params: { run_id: id }, body: { background: true },
    });
  }

  /** Score a finished run from 0 (bad) to 1 (good). */
  addFeedback(runId: string, score: number, comment?: string) {
    return this.request('post', '/v1/runs/{run_id}/feedback', {
      params: { run_id: runId }, body: { score, comment },
    });
  }

  // Prompts

  prompts() { return this.request('get', '/v1/prompts'); }

  promptVersions(name: string) {
    return this.request('get', '/v1/prompts/{name}/versions', { params: { name } });
  }

  /** Save the next version of a prompt. */
  createPrompt(name: string, template: string) {
    return this.request('post', '/v1/prompts', { body: { name, template } });
  }

  /** `ref` is a version number, `latest` or a label such as `production`. */
  renderPrompt(name: string, ref: string | number, variables: Variables = {}) {
    return this.request('post', '/v1/prompts/{name}/{version}/render', {
      params: { name, version: String(ref) }, body: { variables },
    });
  }

  setPromptLabel(name: string, label: string, version: number) {
    return this.request('post', '/v1/prompts/{name}/labels', { params: { name }, body: { label, version } });
  }

  // Evaluations and datasets

  evals() { return this.request('get', '/v1/evals'); }

  getEval(id: string) { return this.request('get', '/v1/evals/{eval_id}', { params: { eval_id: id } }); }

  /** Run an evaluation with exactly one `scorer` or `template`, on `dataset` or `dataset_id`. */
  evaluate(definition: Schemas['EvalCreate'], options: CallOptions = {}) {
    return this.request('post', '/v1/evals', { ...options, body: definition });
  }

  evaluatorTemplates() { return this.request('get', '/v1/evaluator-templates'); }

  /** Score changes per case from a baseline evaluation. */
  compareEvals(id: string, baselineId: string) {
    return this.request('get', '/v1/evals/{eval_id}/compare/{baseline_id}', {
      params: { eval_id: id, baseline_id: baselineId },
    });
  }

  datasets() { return this.request('get', '/v1/datasets'); }

  getDataset(id: string) {
    return this.request('get', '/v1/datasets/{dataset_id}', { params: { dataset_id: id } });
  }

  createDataset(definition: Schemas['DatasetCreate']) {
    return this.request('post', '/v1/datasets', { body: definition });
  }

  addDatasetItems(id: string, items: Schemas['DatasetAppend']['items']) {
    return this.request('post', '/v1/datasets/{dataset_id}/items', {
      params: { dataset_id: id }, body: { items },
    });
  }

  // Experiments

  /** Render the subject's variant; the same subject always gets the same variant. */
  renderExperiment(id: string, subject: string, variables: Variables = {}) {
    return this.request('post', '/v1/experiments/{experiment_id}/render', {
      params: { experiment_id: id }, body: { subject, variables },
    });
  }

  recordExperimentOutcome(id: string, exposureId: string, score: number) {
    return this.request('post', '/v1/experiments/{experiment_id}/exposures/{exposure_id}/outcome', {
      params: { experiment_id: id, exposure_id: exposureId }, body: { score },
    });
  }

  /** Averages, intervals and significance. No winner is named below `min_samples`. */
  experimentResults(id: string, query: QueryOf<'get', '/v1/experiments/{experiment_id}/results'> = {}) {
    return this.request('get', '/v1/experiments/{experiment_id}/results', {
      params: { experiment_id: id }, query,
    });
  }

  // Traces

  /** Newest first, up to 500 spans; pass the last span's id as `before` for older ones. */
  traces(query: QueryOf<'get', '/v1/traces'> = {}) { return this.request('get', '/v1/traces', { query }); }

  // Webhook deliveries (admin keys)

  /** Newest first; `status: 'dead'` lists the deliveries SI gave up on. */
  webhookDeliveries(query: QueryOf<'get', '/v1/webhook-deliveries'> = {}) {
    return this.request('get', '/v1/webhook-deliveries', { query });
  }

  /** Send a finished delivery again, with its original event ID. */
  replayDelivery(id: string) {
    return this.request('post', '/v1/webhook-deliveries/{delivery_id}/replay', {
      params: { delivery_id: id },
    });
  }
}

function messages(input: ChatInput): Exclude<ChatInput, string> {
  return typeof input === 'string' ? [{ role: 'user', content: input }] : input;
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason);
      return;
    }
    const finish = () => {
      signal?.removeEventListener('abort', abort);
      resolve();
    };
    const timer = setTimeout(finish, ms);
    const abort = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      reject(signal?.reason);
    };
    signal?.addEventListener('abort', abort, { once: true });
  });
}

function settled(run: Schemas['Run']): Schemas['Run'] {
  if (run.status !== 'completed' && run.status !== 'waiting_approval') {
    throw new SiError(`Run ${run.id} ${run.status}: ${run.error}`);
  }
  return run;
}
