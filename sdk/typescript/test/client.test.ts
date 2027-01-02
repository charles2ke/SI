import assert from 'node:assert/strict';
import { test } from 'node:test';

import { SiClient, SiError } from '../src/index.ts';

function client(handler: (url: URL, init: RequestInit) => Response | Promise<Response>, timeoutMs?: number) {
  return new SiClient({
    baseUrl: 'http://si.test', apiKey: 'secret-key', timeoutMs,
    fetch: async (input, init) => handler(new URL(String(input)), init ?? {}),
  });
}

/** Never answers, but fails like fetch when aborted. */
const hang = (_: URL, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
  init.signal!.addEventListener('abort', () => reject(init.signal!.reason));
});

function chunked(parts: Uint8Array[]): Response {
  return new Response(new ReadableStream({
    start(controller) {
      for (const part of parts) controller.enqueue(part);
      controller.close();
    },
  }));
}

test('removes only trailing slashes from the base URL', async () => {
  for (const [baseUrl, expected] of [
    ['http://si.test', 'http://si.test'],
    ['http://si.test///', 'http://si.test'],
    ['///', ''],
    ['', ''],
    [`http://si.test/${'/'.repeat(100_000)}path///`, `http://si.test/${'/'.repeat(100_000)}path`],
  ]) {
    assert.equal(new SiClient({ baseUrl, apiKey: 'key' }).baseUrl, expected);
  }
  const si = new SiClient({
    baseUrl: 'http://si.test///', apiKey: 'key',
    fetch: async (input) => {
      assert.equal(String(input), 'http://si.test/v1/me');
      return Response.json({});
    },
  });
  await si.me();
});

test('parses streams split at any byte', async () => {
  const bytes = new TextEncoder().encode(
    'data: {"choices":[{"delta":{"content":"hé"}}]}\r\n\r\n: heartbeat\n\n' +
    'data: {"choices":[{"delta":{"content":"llo"}}]}\n\ndata: [DONE]\n\n');
  const si = client(() => chunked(Array.from(bytes, (_, index) => bytes.slice(index, index + 1))));
  let text = '';
  for await (const part of si.stream('x')) text += part;
  assert.equal(text, 'héllo');
});

test('a stream that ends early or reports an error rejects', async () => {
  const consume = async (body: string) => {
    for await (const _ of client(() => new Response(body)).stream('x')) { /* read */ }
  };
  await assert.rejects(consume('data: {"choices":[]}\n\n'), /before it was complete/);
  await assert.rejects(consume('data: {"error":"failed"}\n\n'), /failed/);
});

test('stream deadline includes the first body byte', async () => {
  let cancelled = false;
  const stalled = new ReadableStream({
    start(controller) { controller.enqueue(new Uint8Array()); },
    cancel() { cancelled = true; },
  });
  await assert.rejects(
    (async () => {
      for await (const _ of client(() => new Response(stalled), 10).stream('x')) { /* read */ }
    })(),
    /within 10 ms/,
  );
  assert.equal(cancelled, true);
  assert.equal(stalled.locked, false);
});

test('stream cancellation after the first byte cancels and unlocks the reader', async () => {
  let cancelled = false;
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'));
    },
    cancel() { cancelled = true; },
  });
  const abort = new AbortController();
  const stream = client(() => new Response(body), 10).stream('x', { signal: abort.signal });
  assert.equal((await stream.next()).value, 'hi');
  const next = stream.next();
  await new Promise((resolve) => setTimeout(resolve, 30));
  abort.abort(new Error('user left'));
  await assert.rejects(next, /user left/);
  assert.equal(cancelled, true);
  assert.equal(body.locked, false);
});

test('stopping stream iteration cancels and unlocks the reader', async () => {
  let cancelled = false;
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'));
    },
    cancel() { cancelled = true; },
  });
  for await (const _ of client(() => new Response(body)).stream('x')) break;
  assert.equal(cancelled, true);
  assert.equal(body.locked, false);
});

test('stream rejects tool-enabled requests instead of dropping tool-call deltas', async () => {
  let requests = 0;
  const si = client(() => { requests++; return Response.json({}); });
  await assert.rejects(
    (async () => {
      for await (const _ of si.stream('x', {
        tools: [{ type: 'function', function: { name: 'lookup', parameters: {} } }],
      })) { /* read */ }
    })(),
    /use chat/,
  );
  assert.equal(requests, 0);
});

test('errors carry the status and Retry-After but not the key', async () => {
  const si = client(() => new Response('{"detail":"Rate limit"}', {
    status: 429, headers: { 'retry-after': '30' },
  }));
  await assert.rejects(si.me(), (error: SiError) => {
    assert.equal(error.status, 429);
    assert.equal(error.retryAfter, 30);
    assert.doesNotMatch(error.message + JSON.stringify(si), /secret-key/);
    return true;
  });
  await assert.rejects(client(() => { throw new TypeError('offline'); }).me(), /offline/);
});

test('times out and honours the caller\'s signal', async () => {
  await assert.rejects(client(hang, 10).me(), /within 10 ms/);
  const controller = new AbortController();
  const call = client(hang).getRun('r', { signal: controller.signal });
  controller.abort(new Error('user left'));
  await assert.rejects(call, /user left/);
});

test('path values stay one segment and unset filters are omitted', async () => {
  const urls: string[] = [];
  const si = client((url) => { urls.push(url.pathname + url.search); return Response.json([]); });
  await si.promptVersions('a/b?c');
  await si.promptVersions('a..b');
  await si.promptVersions('%2e%2e');
  await si.runs({ agent_id: undefined, limit: 5 });
  assert.deepEqual(urls, [
    '/v1/prompts/a%2Fb%3Fc/versions', '/v1/prompts/a..b/versions',
    '/v1/prompts/%252e%252e/versions', '/v1/runs?limit=5',
  ]);
});

test('rejects dot path segments before sending a request', async () => {
  let requests = 0;
  const si = client(() => { requests++; return Response.json({}); });
  for (const label of ['.', '..']) {
    await assert.rejects(
      si.request('delete', '/v1/agents/{agent_id}/labels/{label}', {
        params: { agent_id: 'a1', label },
      }), (error: SiError) => error instanceof SiError && /path parameters/i.test(error.message));
    await assert.rejects(si.promptVersions(label), /path parameters/i);
  }
  assert.equal(requests, 0);
});

test('rejects streaming chat through request before sending', async () => {
  let requests = 0;
  const si = client(() => { requests++; return Response.json({}); });
  await assert.rejects(
    si.request('post', '/v1/chat/completions', {
      body: { messages: [{ role: 'assistant', tool_calls: [] }], stream: true },
    }),
    /must use stream/,
  );
  assert.equal(requests, 0);
});

if (false) {
  const si = new SiClient({ apiKey: 'key' });
  // @ts-expect-error POST /v1/agents requires a request body.
  void si.request('post', '/v1/agents');
  // @ts-expect-error A run path requires its path parameter.
  void si.request('get', '/v1/runs/{run_id}');
  // @ts-expect-error Path parameter names come from the operation schema.
  void si.request('get', '/v1/runs/{run_id}', { params: { run_id: 'r1', misspelled: 'x' } });
  // @ts-expect-error Tool-call messages can omit content, but still require role.
  void si.request('post', '/v1/chat/completions', { body: { messages: [{ tool_calls: [] }] } });
}

test('runAgent rejects failed runs and waitForRun times out', async () => {
  const run = (status: string) => client(() => Response.json({ id: 'r1', status, error: 'boom' }));
  await assert.rejects(run('failed').runAgent('a', 'x'), /Run r1 failed: boom/);
  await assert.rejects(run('running').waitForRun('r1', { waitMs: 0 }), /still running/);
});

test('waitForRun bounds polling and aborts its delay', async () => {
  let requests = 0;
  const si = client((_url, init) => {
    requests++;
    if (requests === 1) return Response.json({ id: 'r1', status: 'running' });
    return hang(_url, init);
  });
  await assert.rejects(si.waitForRun('r1', { waitMs: 30, intervalMs: 1 }), /within \d+ ms/);

  const controller = new AbortController();
  const pending = client(() => Response.json({ id: 'r1', status: 'running' }))
    .waitForRun('r1', { waitMs: 60_000, intervalMs: 30_000, signal: controller.signal });
  setTimeout(() => controller.abort(new Error('stop waiting')), 10);
  await assert.rejects(pending, /stop waiting/);
});
