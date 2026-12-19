// Dependency-free entry: safe to import from both the editor (browser) and the worker (Node).
// The editor-only palette and the worker-only executors live behind their own subpaths so that
// neither side bundles the other's framework:
//   import { siPaletteGroup } from '@si/workflowbuilder/palette';     // React editor
//   import { createSiExecutors } from '@si/workflowbuilder/executors'; // Temporal worker
export { SiApiError, SiClient, SiNetworkError } from './client.ts';
export type { SiClientOptions, SiRequestOptions } from './client.ts';
export { isSiNodeType, siNodeTypes } from './nodes.ts';
export type * from './nodes.ts';
