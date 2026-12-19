import type { BaseNode } from '@workflowbuilder/temporal';

// What the editor's properties panel saves for each SI node, minus `label` and `errorPolicy`,
// which the worker's snapshot mapper lifts onto the node itself (see the upstream
// examples/workflow-builder-temporal/worker/src/to-definition.ts). Every value is a string so
// any field can hold a `{{nodes.<id>.<path>}}` reference; executors resolve and parse them.
type Shared = { description?: string };

export type SiChatConfig = Shared & {
  model?: string;
  systemPrompt?: string;
  prompt?: string;
  temperature?: string;
  maxTokens?: string;
};

export type SiPromptConfig = Shared & {
  promptName?: string;
  /** A version number, a label such as `production`, or `latest`. */
  promptRef?: string;
  /** JSON object of template variables; string values may contain references. */
  variables?: string;
};

export type SiExperimentConfig = Shared & {
  experimentId?: string;
  /** Stable id of the user/session being bucketed, e.g. `{{trigger.userId}}`. */
  subject?: string;
  variables?: string;
};

export type SiAgentConfig = Shared & {
  agentId?: string;
  input?: string;
  sessionId?: string;
};

export type SiSearchConfig = Shared & {
  collectionId?: string;
  query?: string;
  limit?: string;
};

export type SiEvalConfig = Shared & {
  datasetId?: string;
  scorer?: string;
  /** `agent` or `prompt`. */
  target?: string;
  agentId?: string;
  promptName?: string;
  promptLabel?: string;
  /** Model for prompt evaluation and LLM judging; agent evaluations use it for LLM judging only. */
  model?: string;
  threshold?: string;
};

export type SiFeedbackConfig = Shared & {
  runId?: string;
  score?: string;
  comment?: string;
};

export type SiAnnotateConfig = Shared & {
  queueId?: string;
  /** One run id, a comma-separated list, or a JSON array. */
  runIds?: string;
};

export type SiChatNode = BaseNode & { type: 'si-chat'; config: SiChatConfig };
export type SiPromptNode = BaseNode & { type: 'si-prompt'; config: SiPromptConfig };
export type SiExperimentNode = BaseNode & { type: 'si-experiment'; config: SiExperimentConfig };
export type SiAgentNode = BaseNode & { type: 'si-agent'; config: SiAgentConfig };
export type SiSearchNode = BaseNode & { type: 'si-search'; config: SiSearchConfig };
export type SiEvalNode = BaseNode & { type: 'si-eval'; config: SiEvalConfig };
export type SiFeedbackNode = BaseNode & { type: 'si-feedback'; config: SiFeedbackConfig };
export type SiAnnotateNode = BaseNode & { type: 'si-annotate'; config: SiAnnotateConfig };

export type SiNode =
  | SiChatNode
  | SiPromptNode
  | SiExperimentNode
  | SiAgentNode
  | SiSearchNode
  | SiEvalNode
  | SiFeedbackNode
  | SiAnnotateNode;

export type SiNodeType = SiNode['type'];

// Keyed by node type, so a variant added to SiNode does not compile until it is listed here.
const SI_NODE_TYPES: Record<SiNodeType, true> = {
  'si-chat': true,
  'si-prompt': true,
  'si-experiment': true,
  'si-agent': true,
  'si-search': true,
  'si-eval': true,
  'si-feedback': true,
  'si-annotate': true,
};

export const siNodeTypes = Object.keys(SI_NODE_TYPES) as SiNodeType[];

export function isSiNodeType(type: string): type is SiNodeType {
  return Object.hasOwn(SI_NODE_TYPES, type);
}
