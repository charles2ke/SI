"""Trace a LlamaIndex application in SI.

pip install llama-index-core llama-index-llms-openai-like opentelemetry-sdk \
    opentelemetry-exporter-otlp-json-http openinference-instrumentation-llama-index
"""

import os

from llama_index.core import Document, SummaryIndex
from llama_index.llms.openai_like import OpenAILike
from openinference.instrumentation.llama_index import LlamaIndexInstrumentor
from opentelemetry.exporter.otlp.json.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

url = os.getenv("SI_API_URL", "http://localhost:8000")
key = os.environ["SI_API_KEY"]

provider = TracerProvider(resource=Resource.create({"service.name": "llamaindex-example"}))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
    endpoint=f"{url}/v1/otel/traces", headers={"X-API-Key": key})))
LlamaIndexInstrumentor().instrument(tracer_provider=provider)

llm = OpenAILike(model=os.getenv("SI_MODEL", "mock"), api_base=f"{url}/v1", api_key=key,
                 is_chat_model=True)
index = SummaryIndex.from_documents([Document(text="SI keeps traces in PostgreSQL.")])
print(index.as_query_engine(llm=llm).query("Where does SI keep traces?"))
provider.shutdown()
