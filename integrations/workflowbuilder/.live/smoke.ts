import { createSiExecutors } from '../src/executors.ts';
const baseUrl = 'http://localhost:8765';
const apiKey = process.env.K!;
const h = { 'content-type': 'application/json', 'x-api-key': apiKey };
const post = async (p: string, b: unknown) => {
  const r = await fetch(baseUrl + p, { method: 'POST', headers: h, body: JSON.stringify(b) });
  const t = await r.text();
  if (!r.ok) throw new Error(`${p} ${r.status} ${t}`);
  return JSON.parse(t);
};
const ctx = (o: Record<string, unknown> = {}) => ({ workflowId: 'w', executionId: 'e', triggerPayload: { user: 'u-1', name: 'Ada' }, nodeOutputs: o, variables: {}, global: {} });
const ex = createSiExecutors({ baseUrl, apiKey, pollIntervalMs: 200 });
const show = async (label: string, f: () => unknown) => {
  try { console.log(label, JSON.stringify(await f()).slice(0, 300)); } catch (e) { console.log(label, 'ERROR', (e as Error).name, (e as any).code, (e as Error).message); }
};
const agent = await post('/v1/agents', { name: 'smoke' });
await post('/v1/prompts', { name: 'greet', template: 'Hello {name}' });
await post('/v1/prompts', { name: 'greet', template: 'Hi there {name}!' });
const exp = await post('/v1/experiments', { name: 'e', prompt_name: 'greet', variants: [{ name: 'A', ref: '1' }, { name: 'B', ref: '2' }] });
const col = await post('/v1/collections', { name: 'c' });
const ds = await post('/v1/datasets', { name: 'd', items: [{ input: 'hi', expected: 'hi' }] });
const q = await post('/v1/annotation-queues', { name: 'q' });
const n = (type: string, config: any) => ({ id: type, type, config }) as any;
await show('chat', () => ex['si-chat'](n('si-chat', { prompt: 'Hello {{trigger.name}}' }), ctx()));
await show('prompt', () => ex['si-prompt'](n('si-prompt', { promptName: 'greet', promptRef: '1', variables: '{"name":"{{trigger.name}}"}' }), ctx()));
await show('experiment', () => ex['si-experiment'](n('si-experiment', { experimentId: exp.id, subject: '{{trigger.user}}', variables: '{"name":"Ada"}' }), ctx()));
let runId = '';
await show('agent', async () => { const r: any = await ex['si-agent'](n('si-agent', { agentId: agent.id, input: 'Say hi' }), ctx()); runId = r.output.runId; return r; });
await show('search', () => ex['si-search'](n('si-search', { collectionId: col.id, query: 'hi', limit: '3' }), ctx()));
await show('eval', () => ex['si-eval'](n('si-eval', { datasetId: ds.id, scorer: 'contains', target: 'agent', agentId: agent.id, threshold: '0.5' }), ctx()));
await show('feedback', () => ex['si-feedback'](n('si-feedback', { runId: '{{nodes.agent.runId}}', score: '0.9', comment: 'ok' }), ctx({ agent: { runId } })));
await show('annotate', () => ex['si-annotate'](n('si-annotate', { queueId: q.id, runIds: '{{nodes.agent.runId}}' }), ctx({ agent: { runId } })));
await show('annotate-again', () => ex['si-annotate'](n('si-annotate', { queueId: q.id, runIds: `["${runId}"]` }), ctx()));
await show('404', () => ex['si-agent'](n('si-agent', { agentId: 'nope', input: 'x' }), ctx()));
const bad = createSiExecutors({ baseUrl, apiKey: 'wrong-key' });
await show('401', () => bad['si-chat'](n('si-chat', { prompt: 'x' }), ctx()));
