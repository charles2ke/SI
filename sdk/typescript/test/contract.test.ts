import assert from 'node:assert/strict';
import { spawn, type ChildProcess } from 'node:child_process';
import { createInterface } from 'node:readline';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { SiClient, SiError, verifyWebhook } from '../src/index.ts';

// These tests run against the real API, so they fail when the client and server disagree.
let server: ChildProcess;
let si: SiClient;
let info: { url: string; webhook: { timestamp: string; body: string; signature: string } };

before(async () => {
  const api = fileURLToPath(new URL('../../../api', import.meta.url));
  const script = fileURLToPath(new URL('./server.py', import.meta.url));
  server = spawn('uv', ['run', '--frozen', 'python', script], {
    cwd: api, stdio: ['ignore', 'pipe', 'inherit'],
  });
  const line = await new Promise<string>((resolve, reject) => {
    createInterface({ input: server.stdout! }).once('line', resolve);
    server.once('error', reject);
    server.once('exit', (code) => reject(new Error(`The API exited with ${code}`)));
  });
  info = JSON.parse(line);
  si = new SiClient({ baseUrl: `${info.url}/`, apiKey: 'admin' });
}, { timeout: 60_000 });

after(() => { server?.kill(); });

test('identifies the key and reports errors', async () => {
  const me = await si.me();
  assert.equal(me.project_name, 'Contract');
  assert.equal(me.user, null);
  await assert.rejects(new SiClient({ baseUrl: info.url, apiKey: 'wrong' }).me(),
    (error: SiError) => error instanceof SiError && error.status === 401);
  await assert.rejects(si.getAgent('missing'), { name: 'SiError', status: 404 });
  const viewer = new SiClient({ baseUrl: info.url, apiKey: 'viewer' });
  await assert.rejects(viewer.createAgent({ name: 'x' }), { name: 'SiError', status: 403 });
});

test('types members and round-trips an exported bundle', async () => {
  const member = await si.request('post', '/v1/members', {
    body: { email: 'member@example.com', role: 'viewer' },
  });
  assert.equal(member.email, 'member@example.com');
  const updated = await si.request('patch', '/v1/members/{member_id}', {
    params: { member_id: member.id }, body: { role: 'developer' },
  });
  assert.equal(updated.role, 'developer');
  assert.ok((await si.request('get', '/v1/members')).some((item) => item.id === member.id));

  const exported = await si.request('get', '/v1/project/export');
  assert.equal(exported.format, 'si-project');
  const preview = await si.request('post', '/v1/project/import', {
    query: { on_conflict: 'skip', dry_run: true }, body: exported,
  });
  assert.equal(preview.dry_run, true);
  assert.equal(typeof preview.created.agents, 'number');
  assert.ok(Array.isArray(preview.skipped.agents));
  assert.ok(Array.isArray(preview.documents_to_upload));
});

test('chats, and streams the same answer', async () => {
  const answer = await si.chat('héllo wörld');
  const text = answer.choices[0]!.message.content;
  assert.match(text, /héllo wörld/);
  assert.ok(answer.usage.total_tokens > 0);
  const parts: string[] = [];
  for await (const part of si.stream([{ role: 'user', content: 'héllo wörld' }])) parts.push(part);
  assert.equal(parts.join(''), text);
});

test('runs agents, follows events, and pins releases', async () => {
  const collection = await si.createCollection('Docs');
  const ingested = await si.ingest(collection.id, new Blob(['Refunds take five days.']), 'guide.txt');
  assert.equal(ingested.document.name, 'guide.txt');
  assert.ok(Array.isArray(await si.search(collection.id, 'refunds')));

  const agent = await si.createAgent({ name: 'Support', system_prompt: 'First', collection_ids: [collection.id] });
  assert.equal(agent.max_steps, 8);
  const release = await si.releaseAgent(agent.id, 'first');
  await si.setAgentLabel(agent.id, 'production', release.version);
  await si.updateAgent(agent.id, { system_prompt: 'Second' });
  assert.deepEqual((await si.agentReleases(agent.id))[0]!.labels, ['production']);

  const started = await si.startRun(agent.id, 'hello', { release: 'production' });
  assert.equal(started.status, 'queued');
  const events: string[] = [];
  for await (const event of si.runEvents(started.id)) events.push(event.type);
  assert.ok(events.length > 0);
  const rest: string[] = [];
  for await (const event of si.runEvents(started.id, { lastEventId: 0 })) rest.push(event.type);
  assert.deepEqual(rest, events.slice(1));
  // Leaving the loop early must not hang or throw.
  for await (const event of si.runEvents(started.id)) { assert.ok(event.at); break; }

  const run = await si.runAgent(agent.id, 'hello', { release: 'production', intervalMs: 50 });
  assert.equal(run.status, 'completed');
  assert.equal(run.release_version, 1);
  assert.equal((await si.runs({ agent_id: agent.id, limit: 1 }))[0]!.id, run.id);
  assert.equal((await si.addFeedback(run.id, 1, 'Good')).score, 1);
  assert.ok((await si.traces({ run_id: run.id })).every((span) => span.run_id === run.id));

  await si.deleteAgent(agent.id);
  assert.equal(await si.deleteCollection(collection.id), undefined);
});

test('versions prompts and experiments', async () => {
  await assert.rejects(si.promptVersions(''), /Missing path parameter/);
  await si.createPrompt('greet', 'Hello {name}');
  const second = await si.createPrompt('greet', 'Hi {name}');
  await si.setPromptLabel('greet', 'production', 1);
  assert.equal((await si.renderPrompt('greet', 'production', { name: 'Ada' })).rendered, 'Hello Ada');
  assert.equal((await si.renderPrompt('greet', second.version, { name: 'Ada' })).rendered, 'Hi Ada');

  const experiment = await si.request('post', '/v1/experiments', { body: {
    name: 'Tone', prompt_name: 'greet',
    variants: [{ name: 'a', ref: '1', weight: 1 }, { name: 'b', ref: '2', weight: 1 }],
  } });
  const shown = await si.renderExperiment(experiment.id, 'user-1', { name: 'Ada' });
  await si.recordExperimentOutcome(experiment.id, shown.exposure_id, 1);
  const { significance } = await si.experimentResults(experiment.id, { min_samples: 40 });
  assert.equal(significance.status, 'insufficient_data');
  assert.equal(significance.winner, null);
  assert.equal(significance.min_samples, 40);
});

test('evaluates datasets and compares results', async () => {
  await si.createPrompt('echo', '{input}');
  const dataset = await si.createDataset({ name: 'Cases', items: [{ input: 'a', expected: 'a' }] });
  assert.equal((await si.addDatasetItems(dataset.id, [{ input: 'b', expected: 'b' }])).item_count, 2);
  const run = () => si.evaluate({ dataset_id: dataset.id, prompt_name: 'echo', scorer: 'contains' });
  const [baseline, candidate] = [await run(), await run()];
  const comparison = await si.compareEvals(candidate.id, baseline.id);
  assert.equal(comparison.unchanged, 2);
  assert.ok((await si.evaluatorTemplates()).some((item) => item.id === 'rag_faithfulness'));
  assert.deepEqual(await si.webhookDeliveries({ status: 'dead' }), []);
});

test('accepts the server\'s webhook signatures only', async () => {
  const { timestamp, body, signature } = info.webhook;
  assert.equal(await verifyWebhook('contract', timestamp, body, signature), true);
  assert.equal(await verifyWebhook('contract', timestamp, new TextEncoder().encode(body), signature), true);
  assert.equal(await verifyWebhook('other', timestamp, body, signature), false);
  assert.equal(await verifyWebhook('contract', timestamp, `${body} `, signature), false);
  assert.equal(await verifyWebhook('contract', timestamp, body, signature, -1), false);
  assert.equal(await verifyWebhook('contract', null, body, undefined), false);
});
