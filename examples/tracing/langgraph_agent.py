"""Trace a LangGraph (or LangChain) application in SI.

pip install langgraph langchain-openai opentelemetry-sdk \
    opentelemetry-exporter-otlp-json-http openinference-instrumentation-langchain
"""

import os

from langchain_openai import ChatOpenAI
from langgraph.graph import START, MessagesState, StateGraph
from openinference.instrumentation.langchain import LangChainInstrumentor
from opentelemetry.exporter.otlp.json.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

url = os.getenv("SI_API_URL", "http://localhost:8000")
key = os.environ["SI_API_KEY"]

provider = TracerProvider(resource=Resource.create({"service.name": "langgraph-example"}))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
    endpoint=f"{url}/v1/otel/traces", headers={"X-API-Key": key})))
LangChainInstrumentor().instrument(tracer_provider=provider)

# SI's gateway is OpenAI-compatible, so its budgets and guardrails apply here too.
# Any other LangChain model is traced the same way.
model = ChatOpenAI(model=os.getenv("SI_MODEL", "mock"), base_url=f"{url}/v1", api_key=key)


def answer(state: MessagesState):
    return {"messages": [model.invoke(state["messages"])]}


graph = StateGraph(MessagesState).add_node(answer).add_edge(START, "answer").compile()
print(graph.invoke({"messages": [("user", "Hello from LangGraph")]})["messages"][-1].content)
provider.shutdown()
