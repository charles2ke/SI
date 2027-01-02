# Trace other frameworks in SI

Each example calls a model through SI's OpenAI-compatible gateway and sends its spans to
`POST /v1/otel/traces`. They work with the `mock` model, so they need no provider keys. Start SI,
install the packages named at the top of the file, then:

```sh
export SI_API_KEY=si-local-development         # developer or admin; SI_API_URL if not localhost:8000
python examples/tracing/langgraph_agent.py     # LangGraph and LangChain
python examples/tracing/llamaindex_query.py    # LlamaIndex
node vercel-ai-sdk.mjs                         # Vercel AI SDK, from a directory with its packages
```

Open **Traces** and choose **Other applications**. Every span of a trace has the same run ID.

- SI accepts OTLP as uncompressed JSON. For an exporter that only sends protobuf, put an
  OpenTelemetry Collector in between, with an `otlphttp` exporter set to `encoding: json` and
  `compression: none`. That setup hasn't been tested.
- A model call through SI's gateway appears twice: as SI's own `gateway` span, which has the cost,
  and as the framework's span, which doesn't.
- `SI_TRACE_CONTENT=false` drops the received attributes, but keeps names, timing and token counts.
- Send at most 2,000 spans per request. Sending a span again has no effect.
