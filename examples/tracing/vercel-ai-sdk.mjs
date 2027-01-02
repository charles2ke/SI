// Trace a Vercel AI SDK application in SI.
//
// npm install ai @ai-sdk/openai-compatible @ai-sdk/otel @opentelemetry/sdk-node \
//   @opentelemetry/exporter-trace-otlp-http
import { createOpenAICompatible } from '@ai-sdk/openai-compatible';
import { OpenTelemetry } from '@ai-sdk/otel';
import { OTLPTraceExporter } from '@opentelemetry/exporter-trace-otlp-http';
import { NodeSDK } from '@opentelemetry/sdk-node';
import { generateText, registerTelemetry } from 'ai';

const url = process.env.SI_API_URL ?? 'http://localhost:8000';
const apiKey = process.env.SI_API_KEY;

const telemetry = new NodeSDK({
  serviceName: 'vercel-ai-example',
  traceExporter: new OTLPTraceExporter({ url: `${url}/v1/otel/traces`, headers: { 'X-API-Key': apiKey } }),
});
telemetry.start();
registerTelemetry(new OpenTelemetry());

const si = createOpenAICompatible({ name: 'si', baseURL: `${url}/v1`, apiKey });
const { text } = await generateText({
  model: si(process.env.SI_MODEL ?? 'mock'),
  prompt: 'Hello from the AI SDK',
});
console.log(text);
await telemetry.shutdown();
