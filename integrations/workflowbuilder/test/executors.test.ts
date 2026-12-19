import assert from 'node:assert/strict';
import { afterEach, beforeEach, describe, it } from 'node:test';

import {
  type ExecutionContext,
  PermanentNodeExecutionError,
  TransientNodeExecutionError,
} from '@workflowbuilder/temporal';

import { createSiExecutors } from '../src/executors.ts';
import type { SiNode } from '../src/nodes.ts';

const API_KEY = 'si-test-key-123';
const BASE_URL = 'http://si.test:8000/';

type Recorded = { method: string; url: string; headers: Headers; body: unknown };
type Reply = { status?: number; body?: unknown };

let requests: Recorded[];
let replies: Reply[];
const originalFetch = globalThis.fetch;

beforeEach(() => {
  requests = [];
  replies = [];
  globalThis.fetch = (async (input: string | URL | Request, init?: RequestInit) => {
    const raw = init?.body;
    requests.push({
      method: init?.method ?? 'GET',
      url: String(input),
      headers: new Headers(init?.headers),
      body: typeof raw === 'string' ? JSON.parse(raw) : undefined,
    });
    const reply = replies.shift();
    if (!reply) throw new Error(`unexpected request ${init?.method} ${String(input)}`);
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status ?? 200,
      headers: { 'content-type': 'application/json' },
    });
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
});

function context(nodeOutputs: Record<string, unknown> = {}, triggerPayload: Record<string, unknown> = {}): ExecutionContext {
  return { workflowId: 'wf', executionId: 'ex', triggerPayload, nodeOutputs, variables: {}, global: {} };
}

const executors = createSiExecutors({ baseUrl: BASE_URL, apiKey: API_KEY, pollIntervalMs: 1 });

function node<T extends SiNode['type']>(type: T, config: Extract<SiNode, { type: T }>['config']) {
  return { id: `${type}-1`, type, config } as Extract<SiNode, { type: T }>;
}

describe('si-chat', () => {
  it('sends resolved messages with the API key and returns the reply', async () => {
    replies.push({
      body: {
        id: 'chatcmpl-1',
        model: 'mock',
        choices: [{ message: { role: 'assistant', content: 'Hello Ada' }, finish_reason: 'stop' }],
        usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
      },
    });

    const result = await executors['si-chat'](
      node('si-chat', {
        model: 'mock',
        systemPrompt: 'Be brief',
        prompt: 'Greet {{trigger.name}}',
        temperature: '0.2',
        maxTokens: '',
      }),
      context({}, { name: 'Ada' }),
    );

    assert.equal(requests.length, 1);
    const [request] = requests;
    assert.equal(request?.method, 'POST');
    assert.equal(request?.url, 'http://si.test:8000/v1/chat/completions');
    assert.equal(request?.headers.get('authorization'), ['Bearer', API_KEY].join(' '));
    assert.deepEqual(request?.body, {
      model: 'mock',
      messages: [
        { role: 'system', content: 'Be brief' },
        { role: 'user', content: 'Greet Ada' },
      ],
      temperature: 0.2,
    });
    assert.deepEqual(result, {
      output: {
        content: 'Hello Ada',
        model: 'mock',
        finishReason: 'stop',
        usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 },
        id: 'chatcmpl-1',
      },
    });
  });

  it('maps 429 to a transient error', async () => {
    replies.push({ status: 429, body: { detail: 'Rate limit exceeded' } });
    await assert.rejects(
      async () => executors['si-chat'](node('si-chat', { prompt: 'hi' }), context()),
      (error: unknown) => {
        assert.ok(error instanceof TransientNodeExecutionError);
        assert.equal(error.code, 'si_http_429');
        assert.match(error.message, /Rate limit exceeded/);
        assert.doesNotMatch(error.message, new RegExp(API_KEY));
        return true;
      },
    );
  });

  it('maps a network failure to a transient error', async () => {
    globalThis.fetch = (async () => {
      throw new TypeError('fetch failed');
    }) as typeof fetch;
    await assert.rejects(
      async () => executors['si-chat'](node('si-chat', { prompt: 'hi' }), context()),
      (error: unknown) => error instanceof TransientNodeExecutionError && error.code === 'si_unreachable',
    );
  });

  it('maps a response body read failure to a transient error', async () => {
    globalThis.fetch = (async () => new Response(new ReadableStream({
      start(controller) { controller.error(new TypeError('connection reset')); },
    }))) as typeof fetch;
    await assert.rejects(
      async () => executors['si-chat'](node('si-chat', { prompt: 'hi' }), context()),
      (error: unknown) => error instanceof TransientNodeExecutionError && error.code === 'si_unreachable',
    );
  });

  it('maps other 4xx to a permanent error carrying the SI detail', async () => {
    replies.push({ status: 422, body: { detail: [{ loc: ['body', 'temperature'], msg: 'too large' }] } });
    await assert.rejects(
      async () => executors['si-chat'](node('si-chat', { prompt: 'hi', temperature: '9' }), context()),
      (error: unknown) => {
        assert.ok(error instanceof PermanentNodeExecutionError);
        assert.equal(error.code, 'si_http_422');
        assert.match(error.message, /too large/);
        return true;
      },
    );
  });
});

describe('si-agent', () => {
  it('starts a background run and polls it to completion', async () => {
    replies.push(
      { status: 201, body: { id: 'run-1', status: 'queued' } },
      { body: { id: 'run-1', status: 'running' } },
      { body: { id: 'run-1', status: 'waiting_approval' } },
      {
        body: { id: 'run-1', status: 'completed', output: 'done', steps: 3, session_id: 's-1', agent_id: 'agent-1' },
      },
    );

    const result = await executors['si-agent'](
      node('si-agent', { agentId: 'agent-1', input: 'Summarise {{nodes.search-1.context}}', sessionId: '' }),
      context({ 'search-1': { context: 'the docs' } }),
    );

    assert.deepEqual(
      requests.map((request) => `${request.method} ${new URL(request.url).pathname}`),
      ['POST /v1/agents/agent-1/runs', 'GET /v1/runs/run-1', 'GET /v1/runs/run-1', 'GET /v1/runs/run-1'],
    );
    assert.deepEqual(requests[0]?.body, { input: 'Summarise the docs', background: true });
    assert.deepEqual(result, {
      output: { runId: 'run-1', status: 'completed', output: 'done', steps: 3, sessionId: 's-1', agentId: 'agent-1' },
    });
  });

  it('fails permanently with the run error when the run fails', async () => {
    replies.push(
      { status: 201, body: { id: 'run-2', status: 'running' } },
      { body: { id: 'run-2', status: 'failed', error: 'tool exploded' } },
    );
    await assert.rejects(
      async () => executors['si-agent'](node('si-agent', { agentId: 'agent-1', input: 'go' }), context()),
      (error: unknown) => {
        assert.ok(error instanceof PermanentNodeExecutionError);
        assert.equal(error.code, 'si_run_failed');
        assert.match(error.message, /run-2 failed: tool exploded/);
        return true;
      },
    );
  });

  it('keeps polling through a transient poll error', async () => {
    replies.push(
      { status: 201, body: { id: 'run-3', status: 'running' } },
      { status: 503, body: { detail: 'busy' } },
      { body: { id: 'run-3', status: 'completed', output: 'ok' } },
    );
    const result = await executors['si-agent'](node('si-agent', { agentId: 'a', input: 'go' }), context());
    assert.equal((result as { output: { output: string } }).output.output, 'ok');
  });

  it('throws a transient error when the run outlasts runTimeoutMs', async () => {
    const quick = createSiExecutors({ baseUrl: BASE_URL, apiKey: API_KEY, pollIntervalMs: 1, runTimeoutMs: 0 });
    replies.push({ status: 201, body: { id: 'run-4', status: 'waiting_approval' } });
    await assert.rejects(
      async () => quick['si-agent'](node('si-agent', { agentId: 'a', input: 'go' }), context()),
      (error: unknown) => error instanceof TransientNodeExecutionError && error.code === 'si_run_waiting_approval',
    );
  });
});

describe('si-experiment', () => {
  it('renders the assigned variant for the subject', async () => {
    replies.push({
      body: {
        experiment_id: 'exp-1',
        exposure_id: 'expo-9',
        variant: 'B',
        ref: 'candidate',
        version: 4,
        rendered: 'Hi Ada!',
      },
    });

    const result = await executors['si-experiment'](
      node('si-experiment', {
        experimentId: 'exp-1',
        subject: '{{trigger.userId}}',
        variables: '{"name": "{{trigger.name}}", "tone": "warm"}',
      }),
      context({}, { userId: 'user-7', name: 'Ada "the first"' }),
    );

    assert.equal(requests[0]?.url, 'http://si.test:8000/v1/experiments/exp-1/render');
    assert.deepEqual(requests[0]?.body, {
      subject: 'user-7',
      variables: { name: 'Ada "the first"', tone: 'warm' },
    });
    assert.deepEqual(result, {
      output: {
        experimentId: 'exp-1',
        exposureId: 'expo-9',
        variant: 'B',
        ref: 'candidate',
        version: 4,
        rendered: 'Hi Ada!',
      },
    });
  });

  it('rejects variables that are not a JSON object without calling SI', async () => {
    await assert.rejects(
      async () =>
        executors['si-experiment'](
          node('si-experiment', { experimentId: 'exp-1', subject: 'u', variables: '[1]' }),
          context(),
        ),
      (error: unknown) => error instanceof PermanentNodeExecutionError && error.code === 'si_invalid_config',
    );
    assert.equal(requests.length, 0);
  });
});

describe('other nodes', () => {
  it('si-eval reports passed against the threshold', async () => {
    replies.push({ status: 201, body: { id: 'eval-1', score: 0.75, status: 'completed', results: [] } });
    const result = await executors['si-eval'](
      node('si-eval', { datasetId: 'ds-1', scorer: 'contains', threshold: '0.8', target: 'agent', agentId: 'agent-1' }),
      context(),
    );
    assert.deepEqual(requests[0]?.body, { dataset_id: 'ds-1', scorer: 'contains', threshold: 0.8, agent_id: 'agent-1' });
    assert.equal((result as { output: { passed: boolean } }).output.passed, false);
    assert.equal('nextPort' in result, false);
  });

  it('si-eval sends the resolved judge model for agent LLM judging', async () => {
    replies.push({ body: { score: 1 } });
    await executors['si-eval'](
      node('si-eval', { datasetId: 'ds', scorer: 'llm_judge', target: 'agent', agentId: 'a', model: '{{trigger.model}}' }),
      context({}, { model: 'judge-model' }),
    );
    assert.deepEqual(requests[0]?.body, {
      dataset_id: 'ds', scorer: 'llm_judge', threshold: 1, agent_id: 'a', model: 'judge-model',
    });
  });

  it('si-eval omits blank or irrelevant agent models and retains the prompt model', async () => {
    for (const config of [
      { target: 'agent', agentId: 'a', scorer: 'llm_judge', model: ' ' },
      { target: 'agent', agentId: 'a', scorer: 'contains', model: 'unused' },
      { target: 'prompt', promptName: 'p', scorer: 'contains', model: 'prompt-model' },
    ]) {
      replies.push({ body: { score: 1 } });
      await executors['si-eval'](node('si-eval', { datasetId: 'ds', ...config }), context());
    }
    assert.deepEqual(requests.map((request) => request.body), [
      { dataset_id: 'ds', scorer: 'llm_judge', threshold: 1, agent_id: 'a' },
      { dataset_id: 'ds', scorer: 'contains', threshold: 1, agent_id: 'a' },
      { dataset_id: 'ds', scorer: 'contains', threshold: 1, prompt_name: 'p', model: 'prompt-model' },
    ]);
  });

  it('si-annotate enqueues run ids produced upstream', async () => {
    replies.push({ status: 201, body: { added: 1, skipped: 1 } });
    const result = await executors['si-annotate'](
      node('si-annotate', { queueId: 'q-1', runIds: '{{nodes.agent-1.runId}}, run-0' }),
      context({ 'agent-1': { runId: 'run-1' } }),
    );
    assert.equal(requests[0]?.url, 'http://si.test:8000/v1/annotation-queues/q-1/items');
    assert.deepEqual(requests[0]?.body, { run_ids: ['run-1', 'run-0'] });
    assert.deepEqual(result, { output: { queueId: 'q-1', runIds: ['run-1', 'run-0'], added: 1, skipped: 1 } });
  });

  it('si-feedback validates the score range', async () => {
    await assert.rejects(
      async () => executors['si-feedback'](node('si-feedback', { runId: 'run-1', score: '1.5' }), context()),
      (error: unknown) => error instanceof PermanentNodeExecutionError,
    );
    assert.equal(requests.length, 0);
  });
});
