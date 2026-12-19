import { Context } from '@temporalio/activity';
import {
  type ExecutionContext,
  type NodeExecutorRegistry,
  PermanentNodeExecutionError,
  TransientNodeExecutionError,
  resolveTemplate,
} from '@workflowbuilder/temporal';

import { SiApiError, SiClient, SiNetworkError } from './client.ts';
import type { SiNode } from './nodes.ts';

export type SiExecutorOptions = {
  /** SI API base URL, e.g. `process.env.SI_API_URL`. */
  baseUrl: string;
  /** SI API key, e.g. `process.env.SI_API_KEY`. Lives only in the worker process. */
  apiKey: string;
  /** How often `si-agent` polls a background run. Default 1 000 ms. */
  pollIntervalMs?: number;
  /** Per-HTTP-request timeout. Default 30 000 ms. */
  timeoutMs?: number;
  /**
   * How long one activity attempt of `si-agent` waits for its run, and the request timeout of
   * `si-eval` (which SI evaluates synchronously). Keep it below the node type's Temporal
   * `startToCloseTimeout` (10 minutes by default). Default 540 000 ms (9 minutes).
   */
  runTimeoutMs?: number;
};

type Run = {
  id: string;
  status: string;
  output?: string | null;
  error?: string | null;
  steps?: number;
  session_id?: string | null;
  agent_id?: string;
};

const PENDING_RUN_STATUSES = new Set(['queued', 'running', 'cancelling', 'waiting_approval']);

/**
 * Executors for the SI node types, to merge into the worker's registry:
 *
 * ```ts
 * const executors: NodeExecutorRegistry<SampleNode | SiNode> = {
 *   ...sampleExecutors,
 *   ...createSiExecutors({ baseUrl: process.env.SI_API_URL!, apiKey: process.env.SI_API_KEY! }),
 * };
 * ```
 */
export function createSiExecutors(options: SiExecutorOptions): NodeExecutorRegistry<SiNode> {
  const { pollIntervalMs = 1_000, timeoutMs = 30_000, runTimeoutMs = 540_000 } = options;
  const client = new SiClient({ baseUrl: options.baseUrl, apiKey: options.apiKey, timeoutMs });

  const call = async <T>(method: 'GET' | 'POST', path: string, body?: unknown, requestTimeoutMs?: number) => {
    try {
      return await client.request<T>(method, path, body, {
        timeoutMs: requestTimeoutMs,
        signal: currentActivity()?.cancellationSignal,
      });
    } catch (error) {
      throw toNodeError(error);
    }
  };

  return {
    'si-chat': async (node, context) => {
      const config = node.config;
      const prompt = required(resolve(config.prompt, context), 'prompt', node.id);
      const system = resolve(config.systemPrompt, context);
      const model = resolve(config.model, context);
      const temperature = optionalNumber(resolve(config.temperature, context), 'temperature', node.id);
      const maxTokens = optionalNumber(resolve(config.maxTokens, context), 'maxTokens', node.id);
      const body = {
        ...(model ? { model } : {}),
        messages: [...(system ? [{ role: 'system', content: system }] : []), { role: 'user', content: prompt }],
        ...(temperature === undefined ? {} : { temperature }),
        ...(maxTokens === undefined ? {} : { max_tokens: maxTokens }),
      };
      const response = await call<{
        id?: string;
        model?: string;
        choices?: { message?: { content?: string | null }; finish_reason?: string }[];
        usage?: unknown;
      }>('POST', '/v1/chat/completions', body);
      const choice = response.choices?.[0];
      return {
        output: {
          content: choice?.message?.content ?? '',
          model: response.model ?? model,
          finishReason: choice?.finish_reason ?? null,
          usage: response.usage ?? null,
          id: response.id ?? null,
        },
      };
    },

    'si-prompt': async (node, context) => {
      const config = node.config;
      const name = required(resolve(config.promptName, context), 'promptName', node.id);
      const ref = resolve(config.promptRef, context) || 'latest';
      const variables = resolveVariables(config.variables, context, node.id);
      const response = await call<{ name: string; version: number; rendered: string }>(
        'POST',
        `/v1/prompts/${segment(name)}/${segment(ref)}/render`,
        { variables },
      );
      return { output: { name: response.name, version: response.version, rendered: response.rendered } };
    },

    'si-experiment': async (node, context) => {
      const config = node.config;
      const experimentId = required(resolve(config.experimentId, context), 'experimentId', node.id);
      const subject = required(resolve(config.subject, context), 'subject', node.id);
      const variables = resolveVariables(config.variables, context, node.id);
      const response = await call<{
        experiment_id: string;
        exposure_id: string;
        variant: string;
        ref: string;
        version: number;
        rendered: string;
      }>('POST', `/v1/experiments/${segment(experimentId)}/render`, { subject, variables });
      return {
        output: {
          experimentId: response.experiment_id,
          exposureId: response.exposure_id,
          variant: response.variant,
          ref: response.ref,
          version: response.version,
          rendered: response.rendered,
        },
      };
    },

    'si-agent': async (node, context) => {
      const config = node.config;
      const agentId = required(resolve(config.agentId, context), 'agentId', node.id);
      const input = required(resolve(config.input, context), 'input', node.id);
      const sessionId = resolve(config.sessionId, context);
      const activity = currentActivity();

      // A retried attempt resumes the run its previous attempt started instead of starting a
      // second one: the run id travels in the activity's heartbeat details.
      const previousRunId = runIdFrom(activity?.info.heartbeatDetails);
      let run = previousRunId
        ? await call<Run>('GET', `/v1/runs/${segment(previousRunId)}`)
        : await call<Run>('POST', `/v1/agents/${segment(agentId)}/runs`, {
            input,
            ...(sessionId ? { session_id: sessionId } : {}),
            background: true,
          });
      activity?.heartbeat({ siRunId: run.id });

      const deadline = Date.now() + runTimeoutMs;
      try {
        while (PENDING_RUN_STATUSES.has(run.status)) {
          if (Date.now() >= deadline) {
            throw new TransientNodeExecutionError(
              run.status === 'waiting_approval' ? 'si_run_waiting_approval' : 'si_run_pending',
              `SI run ${run.id} is still ${run.status} after ${Math.round(runTimeoutMs / 1000)}s` +
                (run.status === 'waiting_approval' ? ' (approve or reject it in SI)' : '') +
                '. A retry resumes waiting for the same run.',
            );
          }
          await sleep(pollIntervalMs, activity);
          try {
            run = await call<Run>('GET', `/v1/runs/${segment(run.id)}`);
          } catch (error) {
            // A blip while polling is not a run failure; keep polling until the deadline.
            if (!(error instanceof TransientNodeExecutionError)) throw error;
          }
          activity?.heartbeat({ siRunId: run.id });
        }
      } catch (error) {
        if (activity?.cancellationSignal.aborted) {
          await cancelRun(client, run.id);
        }
        throw error;
      }

      if (run.status !== 'completed') {
        throw new PermanentNodeExecutionError(
          `si_run_${run.status}`,
          `SI run ${run.id} ${run.status}${run.error ? `: ${run.error}` : ''}`,
        );
      }
      return {
        output: {
          runId: run.id,
          status: run.status,
          output: run.output ?? '',
          steps: run.steps ?? 0,
          sessionId: run.session_id ?? null,
          agentId: run.agent_id ?? agentId,
        },
      };
    },

    'si-search': async (node, context) => {
      const config = node.config;
      const collectionId = required(resolve(config.collectionId, context), 'collectionId', node.id);
      const query = required(resolve(config.query, context), 'query', node.id);
      const limit = optionalNumber(resolve(config.limit, context), 'limit', node.id);
      const results = await call<{ text?: string }[]>('POST', `/v1/collections/${segment(collectionId)}/search`, {
        query,
        ...(limit === undefined ? {} : { limit }),
      });
      return {
        output: {
          results,
          count: results.length,
          context: results.map((result) => result.text ?? '').join('\n\n'),
        },
      };
    },

    'si-eval': async (node, context) => {
      const config = node.config;
      const datasetId = required(resolve(config.datasetId, context), 'datasetId', node.id);
      const scorer = resolve(config.scorer, context) || 'exact_match';
      const threshold = optionalNumber(resolve(config.threshold, context), 'threshold', node.id) ?? 1;
      if (threshold < 0 || threshold > 1) throw invalid(node.id, 'threshold', 'must be between 0 and 1');
      const target = resolve(config.target, context) || 'agent';
      const subject =
        target === 'prompt'
          ? {
              prompt_name: required(resolve(config.promptName, context), 'promptName', node.id),
              ...optionalField('prompt_label', resolve(config.promptLabel, context)),
              ...optionalField('model', resolve(config.model, context)),
            }
          : {
              agent_id: required(resolve(config.agentId, context), 'agentId', node.id),
              ...(scorer === 'llm_judge' ? optionalField('model', resolve(config.model, context)) : {}),
            };
      const result = await call<{ id?: string; score: number; status?: string; results?: unknown[] }>(
        'POST',
        '/v1/evals',
        { dataset_id: datasetId, scorer, threshold, ...subject },
        Math.max(timeoutMs, runTimeoutMs),
      );
      // Workflow Builder fires an edge only for a port the node's template exposes, and plain
      // nodes expose a single output; so instead of naming a pass/fail port this returns
      // `passed`, which a downstream Decision node can branch on.
      return {
        output: {
          evalId: result.id ?? null,
          status: result.status ?? null,
          score: result.score,
          threshold,
          passed: result.score >= threshold,
          results: result.results ?? [],
        },
      };
    },

    'si-feedback': async (node, context) => {
      const config = node.config;
      const runId = required(resolve(config.runId, context), 'runId', node.id);
      const score = optionalNumber(resolve(config.score, context), 'score', node.id);
      if (score === undefined || score < 0 || score > 1) throw invalid(node.id, 'score', 'must be a number from 0 to 1');
      const comment = resolve(config.comment, context);
      const feedback = await call<{ id?: string }>('POST', `/v1/runs/${segment(runId)}/feedback`, {
        score,
        ...(comment ? { comment } : {}),
      });
      return { output: { feedbackId: feedback?.id ?? null, runId, score } };
    },

    'si-annotate': async (node, context) => {
      const config = node.config;
      const queueId = required(resolve(config.queueId, context), 'queueId', node.id);
      const runIds = parseIds(resolve(config.runIds, context));
      if (runIds.length === 0) throw invalid(node.id, 'runIds', 'is required');
      const response = await call<{ added: number; skipped: number }>(
        'POST',
        `/v1/annotation-queues/${segment(queueId)}/items`,
        { run_ids: runIds },
      );
      return { output: { queueId, runIds, added: response.added, skipped: response.skipped } };
    },
  };
}

/** 429, 5xx, timeouts and network failures may succeed on retry; any other SI error will not. */
export function toNodeError(error: unknown): Error {
  if (error instanceof SiApiError) {
    const code = `si_http_${error.status}`;
    return error.retryable
      ? new TransientNodeExecutionError(code, error.message, { cause: error })
      : new PermanentNodeExecutionError(code, error.message, { cause: error });
  }
  if (error instanceof SiNetworkError) {
    return new TransientNodeExecutionError(error.timedOut ? 'si_timeout' : 'si_unreachable', error.message, {
      cause: error,
    });
  }
  return error instanceof Error ? error : new Error(String(error));
}

function resolve(value: string | undefined, context: ExecutionContext): string {
  return value ? resolveTemplate(value, context).trim() : '';
}

// Parsed before resolving so that a resolved value containing quotes cannot break the JSON.
function resolveVariables(raw: string | undefined, context: ExecutionContext, nodeId: string) {
  if (!raw?.trim()) return {};
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw invalid(nodeId, 'variables', 'must be a JSON object');
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw invalid(nodeId, 'variables', 'must be a JSON object');
  }
  return Object.fromEntries(
    Object.entries(parsed).map(([key, value]) => [key, typeof value === 'string' ? resolveTemplate(value, context) : value]),
  );
}

function required(value: string, field: string, nodeId: string): string {
  if (!value) throw invalid(nodeId, field, 'is required');
  return value;
}

function optionalNumber(value: string, field: string, nodeId: string): number | undefined {
  if (value === '') return undefined;
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) throw invalid(nodeId, field, `must be a number, got "${value}"`);
  return parsed;
}

function optionalField(key: string, value: string): Record<string, string> {
  return value ? { [key]: value } : {};
}

function parseIds(value: string): string[] {
  if (value.startsWith('[')) {
    try {
      const parsed: unknown = JSON.parse(value);
      if (Array.isArray(parsed)) return parsed.map(String).map((id) => id.trim()).filter(Boolean);
    } catch {
      // Not a JSON array: treat it as a list.
    }
  }
  return value
    .split(/[\s,]+/)
    .map((id) => id.trim())
    .filter(Boolean);
}

function invalid(nodeId: string, field: string, problem: string): PermanentNodeExecutionError {
  return new PermanentNodeExecutionError('si_invalid_config', `Node ${nodeId}: ${field} ${problem}`);
}

function segment(value: string): string {
  return encodeURIComponent(value);
}

function runIdFrom(details: unknown): string | undefined {
  const id = (details as { siRunId?: unknown } | undefined)?.siRunId;
  return typeof id === 'string' && id ? id : undefined;
}

// The plugin runs each executor inside its executeNode activity; outside one (unit tests, an
// in-memory engine) there is no context and heartbeats/cancellation are skipped.
function currentActivity(): Context | undefined {
  try {
    return Context.current();
  } catch {
    return undefined;
  }
}

function sleep(ms: number, activity: Context | undefined): Promise<void> {
  // Context.sleep rejects as soon as the activity is cancelled.
  return activity ? activity.sleep(ms) : new Promise((resolve) => setTimeout(resolve, ms));
}

async function cancelRun(client: SiClient, runId: string): Promise<void> {
  try {
    await client.post(`/v1/runs/${segment(runId)}/cancel`, undefined, { timeoutMs: 5_000 });
  } catch {
    // Best effort: the workflow is already being cancelled.
  }
}
