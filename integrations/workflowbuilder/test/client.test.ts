import assert from 'node:assert/strict';
import { afterEach, it } from 'node:test';

import { SiApiError, SiClient, SiNetworkError } from '../src/client.ts';

const originalFetch = globalThis.fetch;
const client = new SiClient({ baseUrl: 'http://si.test', apiKey: 'key' });

afterEach(() => { globalThis.fetch = originalFetch; });

it('wraps body read errors, including timeouts, for successful and error responses', async () => {
  for (const status of [200, 503]) {
    for (const cause of [new TypeError('reset'), new DOMException('timed out', 'TimeoutError')]) {
      globalThis.fetch = (async () => new Response(new ReadableStream({
        start(controller) { controller.error(cause); },
      }), { status })) as typeof fetch;
      await assert.rejects(client.get('/test'), (error: unknown) => {
        assert.ok(error instanceof SiNetworkError);
        assert.equal(error.cause, cause);
        assert.equal(error.method, 'GET');
        assert.equal(error.path, '/test');
        assert.equal(error.timedOut, cause.name === 'TimeoutError');
        return true;
      });
    }
  }
});

it('preserves caller cancellation during body reading', async () => {
  const controller = new AbortController();
  const reason = new Error('cancelled');
  globalThis.fetch = (async () => new Response(new ReadableStream({
    start(stream) {
      controller.abort(reason);
      stream.error(new DOMException('aborted', 'AbortError'));
    },
  }))) as typeof fetch;
  await assert.rejects(client.get('/test', { signal: controller.signal }), (error: unknown) => error === reason);
});

it('still reports invalid JSON as an API error', async () => {
  globalThis.fetch = (async () => new Response('not json')) as typeof fetch;
  await assert.rejects(client.get('/test'), (error: unknown) =>
    error instanceof SiApiError && error.detail === 'Response was not valid JSON');
});
