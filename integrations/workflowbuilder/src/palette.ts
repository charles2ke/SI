import type {
  NodeDataProperties,
  NodeOutputSchema,
  NodeSchema,
  PaletteItem,
  IconData,
  IconNamesOf,
  PaletteItemOrGroup,
  UISchema,
} from '@workflowbuilder/sdk';
import { defineIcons, errorPolicyProperty, getScope, globalControls, sharedProperties } from '@workflowbuilder/sdk';
import arrowsSplit from '@iconify-icons/ph/arrows-split';
import chatCircleText from '@iconify-icons/ph/chat-circle-text';
import exam from '@iconify-icons/ph/exam';
import fileText from '@iconify-icons/ph/file-text';
import magnifyingGlass from '@iconify-icons/ph/magnifying-glass';
import robot from '@iconify-icons/ph/robot';
import thumbsUp from '@iconify-icons/ph/thumbs-up';
import tray from '@iconify-icons/ph/tray';

import type {
  SiAgentConfig,
  SiAnnotateConfig,
  SiChatConfig,
  SiEvalConfig,
  SiExperimentConfig,
  SiFeedbackConfig,
  SiPromptConfig,
  SiSearchConfig,
} from './nodes.ts';

// SDK 4 renders only built-in or registered icon names. Pass these to `<WorkflowBuilder.Root icons>`
// (merged with your own) or call `registerIcons(siIcons)` in a plugin initializer.
type SiIconName =
  | 'ChatCircleText'
  | 'FileText'
  | 'ArrowsSplit'
  | 'Robot'
  | 'MagnifyingGlass'
  | 'Exam'
  | 'ThumbsUp'
  | 'Tray';

export const siIcons: Readonly<Record<SiIconName, IconData>> = defineIcons({
  ChatCircleText: chatCircleText,
  FileText: fileText,
  ArrowsSplit: arrowsSplit,
  Robot: robot,
  MagnifyingGlass: magnifyingGlass,
  Exam: exam,
  ThumbsUp: thumbsUp,
  Tray: tray,
});

declare module '@workflowbuilder/sdk' {
  interface PluginIconNames extends IconNamesOf<typeof siIcons> {}
}

// Every SI field is a string (see nodes.ts) and uses the variable-aware controls, so a value can
// be typed literally or reference an upstream output: `{{nodes.<id>.<field>}}`, `{{trigger.x}}`.
const text = { type: 'string' } as const;

type HeaderPath = 'properties.label' | 'properties.description' | 'properties.errorPolicy';

function header(scope: (path: HeaderPath) => string): UISchema[] {
  return [
    ...globalControls,
    {
      type: 'Accordion',
      label: 'General Information',
      elements: [
        { type: 'Text', scope: scope('properties.label'), label: 'Title' },
        { type: 'Text', scope: scope('properties.description'), label: 'Description' },
        { type: 'Select', scope: scope('properties.errorPolicy'), label: 'On error' },
      ],
    },
  ];
}

type OutputProperty = {
  type: 'string' | 'number' | 'boolean' | 'object' | 'array';
  label: string;
  description?: string;
};

// What each node returns as `output`, so downstream variable pickers can offer `{{nodes.<id>.<field>}}`.
// SI nodes have one success handle; `success` covers it (an error route gets the error, not these).
function outputs(properties: Record<string, OutputProperty>): NodeOutputSchema {
  return {
    type: 'default',
    bySourceHandleType: {
      success: {
        type: 'object',
        properties: Object.fromEntries(
          Object.entries(properties).map(([name, { type, label, description }]) => [
            name,
            { type, title: label, ...(description ? { description } : {}) },
          ]),
        ),
      },
    },
  };
}

// ---------------------------------------------------------------- si-chat

const chatSchema = {
  type: 'object',
  properties: {
    ...sharedProperties,
    ...errorPolicyProperty,
    model: text,
    systemPrompt: text,
    prompt: text,
    temperature: text,
    maxTokens: text,
  },
} satisfies NodeSchema;
const chatScope = getScope<typeof chatSchema>;

export const siChat: PaletteItem<typeof chatSchema> = {
  type: 'si-chat',
  icon: 'ChatCircleText',
  label: 'SI Chat',
  description: 'Call a model through the SI gateway',
  schema: chatSchema,
  defaultPropertiesData: {
    label: 'SI Chat',
    description: 'Call a model through the SI gateway',
    errorPolicy: 'fail',
    model: '',
    systemPrompt: '',
    prompt: '',
    temperature: '',
    maxTokens: '',
  } satisfies Required<NodeDataProperties<typeof chatSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(chatScope),
      { type: 'VariableText', scope: chatScope('properties.model'), label: 'Model', placeholder: 'SI model id, e.g. gpt-4o-mini' },
      { type: 'VariableTextArea', scope: chatScope('properties.systemPrompt'), label: 'System prompt', minRows: 3 },
      { type: 'VariableTextArea', scope: chatScope('properties.prompt'), label: 'User message', placeholder: 'Use {{ to insert variables', minRows: 5 },
      { type: 'Text', scope: chatScope('properties.temperature'), label: 'Temperature (0-2, optional)' },
      { type: 'Text', scope: chatScope('properties.maxTokens'), label: 'Max tokens (optional)' },
    ],
  },
  outputSchema: outputs({
    content: { type: 'string', label: 'Content', description: 'The assistant reply text' },
    model: { type: 'string', label: 'Model' },
    finishReason: { type: 'string', label: 'Finish reason' },
    usage: { type: 'object', label: 'Usage', description: 'prompt_tokens, completion_tokens, total_tokens' },
  }),
};

// ---------------------------------------------------------------- si-prompt

const promptSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, promptName: text, promptRef: text, variables: text },
} satisfies NodeSchema;
const promptScope = getScope<typeof promptSchema>;

export const siPrompt: PaletteItem<typeof promptSchema> = {
  type: 'si-prompt',
  icon: 'FileText',
  label: 'SI Prompt',
  description: 'Render a versioned SI prompt',
  schema: promptSchema,
  defaultPropertiesData: {
    label: 'SI Prompt',
    description: 'Render a versioned SI prompt',
    errorPolicy: 'fail',
    promptName: '',
    promptRef: 'production',
    variables: '{}',
  } satisfies Required<NodeDataProperties<typeof promptSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(promptScope),
      { type: 'VariableText', scope: promptScope('properties.promptName'), label: 'Prompt name' },
      { type: 'VariableText', scope: promptScope('properties.promptRef'), label: 'Version, label or "latest"' },
      { type: 'VariableTextArea', scope: promptScope('properties.variables'), label: 'Variables (JSON object)', placeholder: '{"customer": "{{trigger.name}}"}', minRows: 4 },
    ],
  },
  outputSchema: outputs({
    rendered: { type: 'string', label: 'Rendered prompt' },
    name: { type: 'string', label: 'Prompt name' },
    version: { type: 'number', label: 'Version' },
  }),
};

// ---------------------------------------------------------------- si-experiment

const experimentSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, experimentId: text, subject: text, variables: text },
} satisfies NodeSchema;
const experimentScope = getScope<typeof experimentSchema>;

export const siExperiment: PaletteItem<typeof experimentSchema> = {
  type: 'si-experiment',
  icon: 'ArrowsSplit',
  label: 'SI Experiment',
  description: 'Render the A/B prompt variant for a subject',
  schema: experimentSchema,
  defaultPropertiesData: {
    label: 'SI Experiment',
    description: 'Render the A/B prompt variant for a subject',
    errorPolicy: 'fail',
    experimentId: '',
    subject: '',
    variables: '{}',
  } satisfies Required<NodeDataProperties<typeof experimentSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(experimentScope),
      { type: 'VariableText', scope: experimentScope('properties.experimentId'), label: 'Experiment id' },
      { type: 'VariableText', scope: experimentScope('properties.subject'), label: 'Subject (user or session id)', placeholder: '{{trigger.userId}}' },
      { type: 'VariableTextArea', scope: experimentScope('properties.variables'), label: 'Variables (JSON object)', minRows: 4 },
    ],
  },
  outputSchema: outputs({
    rendered: { type: 'string', label: 'Rendered prompt' },
    variant: { type: 'string', label: 'Variant' },
    exposureId: { type: 'string', label: 'Exposure id' },
    ref: { type: 'string', label: 'Prompt ref' },
    version: { type: 'number', label: 'Prompt version' },
  }),
};

// ---------------------------------------------------------------- si-agent

const agentSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, agentId: text, input: text, sessionId: text },
} satisfies NodeSchema;
const agentScope = getScope<typeof agentSchema>;

export const siAgent: PaletteItem<typeof agentSchema> = {
  type: 'si-agent',
  icon: 'Robot',
  label: 'SI Agent',
  description: 'Run an SI agent and wait for its result',
  schema: agentSchema,
  defaultPropertiesData: {
    label: 'SI Agent',
    description: 'Run an SI agent and wait for its result',
    errorPolicy: 'fail',
    agentId: '',
    input: '',
    sessionId: '',
  } satisfies Required<NodeDataProperties<typeof agentSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(agentScope),
      { type: 'VariableText', scope: agentScope('properties.agentId'), label: 'Agent id' },
      { type: 'VariableTextArea', scope: agentScope('properties.input'), label: 'Input', placeholder: 'Use {{ to insert variables', minRows: 5 },
      { type: 'VariableText', scope: agentScope('properties.sessionId'), label: 'Session id (optional, for memory)' },
    ],
  },
  outputSchema: outputs({
    output: { type: 'string', label: 'Output', description: 'The agent run final answer' },
    runId: { type: 'string', label: 'Run id', description: 'Use with SI Feedback / SI Annotate' },
    status: { type: 'string', label: 'Status' },
    steps: { type: 'number', label: 'Steps' },
  }),
};

// ---------------------------------------------------------------- si-search

const searchSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, collectionId: text, query: text, limit: text },
} satisfies NodeSchema;
const searchScope = getScope<typeof searchSchema>;

export const siSearch: PaletteItem<typeof searchSchema> = {
  type: 'si-search',
  icon: 'MagnifyingGlass',
  label: 'SI Search',
  description: 'Hybrid search over an SI collection',
  schema: searchSchema,
  defaultPropertiesData: {
    label: 'SI Search',
    description: 'Hybrid search over an SI collection',
    errorPolicy: 'fail',
    collectionId: '',
    query: '',
    limit: '5',
  } satisfies Required<NodeDataProperties<typeof searchSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(searchScope),
      { type: 'VariableText', scope: searchScope('properties.collectionId'), label: 'Collection id' },
      { type: 'VariableTextArea', scope: searchScope('properties.query'), label: 'Query', minRows: 2 },
      { type: 'Text', scope: searchScope('properties.limit'), label: 'Results (1-50)' },
    ],
  },
  outputSchema: outputs({
    results: { type: 'array', label: 'Results', description: 'Chunks with id, text, score' },
    context: { type: 'string', label: 'Context', description: 'Result texts joined, ready for a prompt' },
    count: { type: 'number', label: 'Count' },
  }),
};

// ---------------------------------------------------------------- si-eval

const evalSchema = {
  type: 'object',
  properties: {
    ...sharedProperties,
    ...errorPolicyProperty,
    datasetId: text,
    scorer: {
      type: 'string',
      options: [
        { label: 'Exact match', value: 'exact_match' },
        { label: 'Contains', value: 'contains' },
        { label: 'Regex', value: 'regex' },
        { label: 'JSON schema', value: 'json_schema' },
        { label: 'LLM judge', value: 'llm_judge' },
      ],
    },
    target: {
      type: 'string',
      options: [
        { label: 'Agent', value: 'agent' },
        { label: 'Prompt', value: 'prompt' },
      ],
    },
    agentId: text,
    promptName: text,
    promptLabel: text,
    model: text,
    threshold: text,
  },
} satisfies NodeSchema;
const evalScope = getScope<typeof evalSchema>;
const showForTarget = (value: string) => ({
  effect: 'SHOW' as const,
  condition: { scope: evalScope('properties.target'), schema: { const: value } },
});

export const siEval: PaletteItem<typeof evalSchema> = {
  type: 'si-eval',
  icon: 'Exam',
  label: 'SI Eval',
  description: 'Score an agent or prompt on a dataset',
  schema: evalSchema,
  defaultPropertiesData: {
    label: 'SI Eval',
    description: 'Score an agent or prompt on a dataset',
    errorPolicy: 'fail',
    datasetId: '',
    scorer: 'exact_match',
    target: 'agent',
    agentId: '',
    promptName: '',
    promptLabel: '',
    model: '',
    threshold: '1',
  } satisfies Required<NodeDataProperties<typeof evalSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(evalScope),
      { type: 'VariableText', scope: evalScope('properties.datasetId'), label: 'Dataset id' },
      { type: 'Select', scope: evalScope('properties.scorer'), label: 'Scorer' },
      { type: 'Select', scope: evalScope('properties.target'), label: 'Evaluate' },
      { type: 'VariableText', scope: evalScope('properties.agentId'), label: 'Agent id', rule: showForTarget('agent') },
      { type: 'VariableText', scope: evalScope('properties.promptName'), label: 'Prompt name', rule: showForTarget('prompt') },
      { type: 'VariableText', scope: evalScope('properties.promptLabel'), label: 'Prompt label (optional)', rule: showForTarget('prompt') },
      { type: 'VariableText', scope: evalScope('properties.model'), label: 'Model (prompt and LLM judge, optional)', rule: showForTarget('prompt') },
      {
        type: 'VariableText',
        scope: evalScope('properties.model'),
        label: 'Judge model (optional)',
        rule: {
          effect: 'SHOW',
          condition: {
            scope: '#',
            schema: { properties: { target: { const: 'agent' }, scorer: { const: 'llm_judge' } }, required: ['target', 'scorer'] },
          },
        },
      },
      { type: 'Text', scope: evalScope('properties.threshold'), label: 'Pass threshold (0-1)' },
    ],
  },
  outputSchema: outputs({
    passed: { type: 'boolean', label: 'Passed', description: 'score >= threshold; branch on it with a Decision node' },
    score: { type: 'number', label: 'Score' },
    threshold: { type: 'number', label: 'Threshold' },
    evalId: { type: 'string', label: 'Eval id' },
    status: { type: 'string', label: 'Status' },
  }),
};

// ---------------------------------------------------------------- si-feedback

const feedbackSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, runId: text, score: text, comment: text },
} satisfies NodeSchema;
const feedbackScope = getScope<typeof feedbackSchema>;

export const siFeedback: PaletteItem<typeof feedbackSchema> = {
  type: 'si-feedback',
  icon: 'ThumbsUp',
  label: 'SI Feedback',
  description: 'Record a 0-1 score on an SI run',
  schema: feedbackSchema,
  defaultPropertiesData: {
    label: 'SI Feedback',
    description: 'Record a 0-1 score on an SI run',
    errorPolicy: 'fail',
    runId: '',
    score: '1',
    comment: '',
  } satisfies Required<NodeDataProperties<typeof feedbackSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(feedbackScope),
      { type: 'VariableText', scope: feedbackScope('properties.runId'), label: 'Run id', placeholder: '{{nodes.<agent-node-id>.runId}}' },
      { type: 'VariableText', scope: feedbackScope('properties.score'), label: 'Score (0-1)' },
      { type: 'VariableTextArea', scope: feedbackScope('properties.comment'), label: 'Comment (optional)', minRows: 2 },
    ],
  },
  outputSchema: outputs({
    feedbackId: { type: 'string', label: 'Feedback id' },
    runId: { type: 'string', label: 'Run id' },
    score: { type: 'number', label: 'Score' },
  }),
};

// ---------------------------------------------------------------- si-annotate

const annotateSchema = {
  type: 'object',
  properties: { ...sharedProperties, ...errorPolicyProperty, queueId: text, runIds: text },
} satisfies NodeSchema;
const annotateScope = getScope<typeof annotateSchema>;

export const siAnnotate: PaletteItem<typeof annotateSchema> = {
  type: 'si-annotate',
  icon: 'Tray',
  label: 'SI Annotate',
  description: 'Send runs to an SI annotation queue for human review',
  schema: annotateSchema,
  defaultPropertiesData: {
    label: 'SI Annotate',
    description: 'Send runs to an SI annotation queue for human review',
    errorPolicy: 'fail',
    queueId: '',
    runIds: '',
  } satisfies Required<NodeDataProperties<typeof annotateSchema>>,
  uischema: {
    type: 'VerticalLayout',
    elements: [
      ...header(annotateScope),
      { type: 'VariableText', scope: annotateScope('properties.queueId'), label: 'Annotation queue id' },
      { type: 'VariableText', scope: annotateScope('properties.runIds'), label: 'Run id(s)', placeholder: '{{nodes.<agent-node-id>.runId}}' },
    ],
  },
  outputSchema: outputs({
    added: { type: 'number', label: 'Added' },
    skipped: { type: 'number', label: 'Skipped' },
    queueId: { type: 'string', label: 'Queue id' },
  }),
};

// ---------------------------------------------------------------- exports

export const siPaletteItems = [
  siChat,
  siPrompt,
  siExperiment,
  siAgent,
  siSearch,
  siEval,
  siFeedback,
  siAnnotate,
] as const satisfies readonly PaletteItemOrGroup[];

/** All SI nodes as one collapsible palette group. Pass it in `nodeTypes`, next to your own items. */
export const siPaletteGroup: PaletteItemOrGroup = { label: 'SI', groupItems: [...siPaletteItems], isOpen: true };

// Compile-time guard: the editor schema of each node and the config type its executor reads
// (nodes.ts) must describe the same fields, so the two cannot drift apart.
type ConfigOf<S> = Omit<Required<NodeDataProperties<S>>, 'label' | 'errorPolicy'>;
type Same<A, B> = [A] extends [B] ? ([B] extends [A] ? true : false) : false;
type Check<S, C> = Same<ConfigOf<S>, Required<C>>;
const configMatchesSchema: [
  Check<typeof chatSchema, SiChatConfig>,
  Check<typeof promptSchema, SiPromptConfig>,
  Check<typeof experimentSchema, SiExperimentConfig>,
  Check<typeof agentSchema, SiAgentConfig>,
  Check<typeof searchSchema, SiSearchConfig>,
  Check<typeof evalSchema, SiEvalConfig>,
  Check<typeof feedbackSchema, SiFeedbackConfig>,
  Check<typeof annotateSchema, SiAnnotateConfig>,
] = [true, true, true, true, true, true, true, true];
void configMatchesSchema;
