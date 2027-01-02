"""Normalized model gateway, with a deterministic offline default."""

from .gateway import Gateway, GatewayError, embedding_dimensions, embedding_model
from .schemas import ChatRequest, ChatResponse, Message, ToolCall, ToolSpec

__all__ = [
    "ChatRequest", "ChatResponse", "Gateway", "GatewayError", "Message",
    "ToolCall", "ToolSpec", "embedding_dimensions", "embedding_model",
]
