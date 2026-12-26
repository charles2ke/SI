"""Small extensible guardrails; heuristics are NOT production PII guarantees.

Injection detection is defense in depth, not a security boundary. Tool permissions,
approval, isolation and data access controls must be enforced independently.
"""

import json
import re
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from si.models import ChatRequest


class GuardrailError(ValueError):
    """Input was rejected by a guardrail."""


INJECTION = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|system)\s+"
    r"(?:instructions?|prompts?)|"
    r"(?:reveal|print|show|leak)\s+(?:the\s+|your\s+)?"
    r"(?:system\s+prompt|secret\s+keys?|api\s+keys?)|"
    r"<\|(?:system|im_start)\|>|"
    r"disregard\s+(?:all\s+)?(?:previous|system)\s+instructions?",
    re.IGNORECASE,
)
SECRET = re.compile(
    # Each alternative consumes input without backtracking, so long text stays linear.
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?:[^-]|-(?!----END))*"
    r"(?:-----END [A-Z ]{0,40}PRIVATE KEY-----)?|"
    r"\b(?:si_[A-Za-z0-9_-]{32,}|sk-[A-Za-z0-9_-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}|xox[abprs]-[A-Za-z0-9-]{10,}|"
    r"AIza[0-9A-Za-z_-]{35})"
)
JWT_CANDIDATE = re.compile(r"\beyJ[A-Za-z0-9_.-]*")
JWT_SEGMENT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\Z")
JWT_OTHER_SEGMENT = re.compile(r"[A-Za-z0-9_-]{8,}\Z")
# RFC 5321 length bounds keep matching linear; unbounded parts backtrack quadratically.
EMAIL = re.compile(r"\b[A-Z0-9._%+-]{1,64}@[A-Z0-9.-]{1,253}\.[A-Z]{2,63}\b", re.IGNORECASE)
CARD = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")
SSN = re.compile(r"(?<![\w-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])")
PHONE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[-.\s]?)?"
    r"(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?!\w)"
)


def _card(match: re.Match[str]) -> str:
    digits = [int(digit) for digit in match.group() if digit.isdigit()]
    # Payment card numbers start with 3-6 and pass the Luhn checksum.
    if digits[0] not in {3, 4, 5, 6}:
        return match.group()
    total = sum(digits[-1::-2]) + sum(sum(divmod(digit * 2, 10)) for digit in digits[-2::-2])
    return "[REDACTED_CARD]" if total % 10 == 0 else match.group()


def _redact_jwts(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        candidate = match.group()
        token = candidate.rstrip(".")
        parts = token.split(".")
        valid = (
            len(parts) == 3
            and JWT_SEGMENT.fullmatch(parts[0])
            and JWT_SEGMENT.fullmatch(parts[1])
            and JWT_OTHER_SEGMENT.fullmatch(parts[2])
        )
        return f"[REDACTED_SECRET]{candidate[len(token):]}" if valid else candidate

    return JWT_CANDIDATE.sub(replace, text)


Stage = Callable[[str], str]


class Guardrails:
    def __init__(
        self,
        *,
        max_chars: int = 32000,
        max_tokens: int = 16000,
        blocked_terms: Iterable[str] = (),
        pre_stages: Iterable[Stage] = (),
        post_stages: Iterable[Stage] = (),
    ) -> None:
        if max_chars < 1 or max_tokens < 1:
            raise ValueError("Guardrail limits must be positive")
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.blocked_terms = tuple(term.casefold() for term in blocked_terms if term)
        self.pre_stages = list(pre_stages)
        self.post_stages = list(post_stages)

    def pre(self, text: str) -> str:
        if len(text) > self.max_chars or self.tokens(text) > self.max_tokens:
            raise GuardrailError("Input exceeds configured limits")
        for stage in self.pre_stages:
            text = stage(text)
        if len(text) > self.max_chars or self.tokens(text) > self.max_tokens:
            raise GuardrailError("Processed input exceeds configured limits")
        if any(term in text.casefold() for term in self.blocked_terms):
            raise GuardrailError("Input contains blocked content")
        if INJECTION.search(text):
            raise GuardrailError("Potential prompt injection detected")
        return text

    def post(self, text: str) -> str:
        for stage in self.post_stages:
            text = stage(text)
        text = SECRET.sub("[REDACTED_SECRET]", text)
        text = _redact_jwts(text)
        text = EMAIL.sub("[REDACTED_EMAIL]", text)
        # Cards and SSNs first: the phone pattern would otherwise claim their digits.
        text = CARD.sub(_card, text)
        text = SSN.sub("[REDACTED_SSN]", text)
        return PHONE.sub("[REDACTED_PHONE]", text)

    @staticmethod
    def tokens(text: str) -> int:
        # Conservative, deterministic budget estimate, not provider tokenization.
        return (len(text.encode("utf-8")) + 2) // 3

    def check_request(self, request: "ChatRequest") -> "ChatRequest":
        # Imported here: si.models imports this package.
        from si.models.schemas import IMAGE_TOKENS, image_count, without_images

        messages = [
            message.model_copy(update={"content": self.pre(message.content)})
            for message in request.messages
        ]
        payload = without_images(request, max_tokens=True)
        estimate = (self.tokens(json.dumps(payload, ensure_ascii=False))
                    + image_count(request) * IMAGE_TOKENS)
        if estimate + request.max_tokens > self.max_tokens:
            raise GuardrailError("Request exceeds total input/output token budget")
        return request.model_copy(update={"messages": messages})


__all__ = ["GuardrailError", "Guardrails"]
