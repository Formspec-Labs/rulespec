"""Cross-family judge guard, provision truncation, and fail-closed refusal harness.

Enforces three invariants for model-based fidelity verification:

1. Cross-family separation: a judge whose provider family matches the generator
   (or whose family cannot be determined) is refused before any model call.
2. Head+tail provision truncation: long provisions are truncated with an exact
   2/3 head and 1/3 tail split so both operative openings and closing boundary
   or exception clauses remain visible to the judge.
3. Fail-closed refusals and truncation: ``stop_reason == "refusal"`` returns a
   named ``refusal`` error with ``payload=None``, zero silent model-swap
   fallback, and zero escalation, even if response text parses as JSON.
"""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
from typing import Any

DEFAULT_PROVISION_CHARS = 24_000
DEFAULT_MAX_TOKENS = 16_000
DEFAULT_ESCALATE_BELOW = 0.6
TRUNCATION_NOTE = "\n\n[... provision window truncated for judge token budget ...]\n\n"

TRUNCATION_STOP_REASONS: dict[str, str] = {
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "context_window_exceeded",
}


def model_family(model: str | None) -> str:
    """Classify a model identifier into its provider family."""
    normalized = (model or "").strip().lower()
    if not normalized:
        return "unknown"
    if normalized.startswith(("claude", "anthropic.")):
        return "anthropic"
    if normalized.startswith(("gpt", "o1", "o3", "o4", "codex", "chatgpt")):
        return "openai"
    if normalized.startswith(("gemini", "models/gemini")):
        return "google"
    if normalized.startswith("jev"):
        return "typesafe"
    return "unknown"


def check_cross_family(
    generator_model: str | None,
    judge_model: str | None,
    *,
    allowed_judge_families: frozenset[str] | None = None,
) -> str | None:
    """Return an error reason if ``judge_model`` violates cross-family isolation."""
    gen_family = model_family(generator_model)
    judge_family = model_family(judge_model)
    if gen_family == "unknown":
        return (
            f"generator model {generator_model!r} has an unrecognized family; "
            "refusing to judge because cross-family separation cannot be verified"
        )
    if judge_family == "unknown":
        return (
            f"judge model {judge_model!r} has an unrecognized family; "
            "refusing to judge because cross-family separation cannot be verified"
        )
    if judge_family == gen_family:
        return (
            f"judge model {judge_model!r} shares generator family {gen_family!r} "
            f"({generator_model!r}); same-family self-review correlates errors "
            "and is refused fail-closed"
        )
    if allowed_judge_families is not None and judge_family not in allowed_judge_families:
        return (
            f"judge model {judge_model!r} has family {judge_family!r}, outside "
            f"allowed families {sorted(allowed_judge_families)}"
        )
    return None


def truncate_provision(
    text: str | None,
    max_chars: int = DEFAULT_PROVISION_CHARS,
) -> str:
    """Truncate a provision window keeping a 2/3 head and 1/3 tail.

    Boundary inequalities, exceptions, and effective-date clauses frequently
    appear at the end of a provision; a head-only slice hides them from the
    verifier.
    """
    if text is None:
        return ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    budget = max_chars - len(TRUNCATION_NOTE)
    if budget <= 0:
        return text[:max_chars]
    head = budget * 2 // 3
    tail = budget - head
    if tail == 0:
        return text[:head] + TRUNCATION_NOTE
    return text[:head] + TRUNCATION_NOTE + text[-tail:]


@dataclass(frozen=True)
class TokenCounts:
    """Provider-reported input and output token counts."""

    input: int = 0
    output: int = 0

    def __add__(self, other: TokenCounts) -> TokenCounts:
        return TokenCounts(
            input=self.input + other.input,
            output=self.output + other.output,
        )


@dataclass(frozen=True)
class JudgeError:
    """Structured fail-closed error from a judge invocation."""

    type: str
    message: str


@dataclass(frozen=True)
class JudgeTransportRequest:
    """Normalized request passed to an injectable judge transport."""

    model: str
    system: str
    user_prompt: str
    provision_window: str
    schema: dict[str, Any]
    max_tokens: int


@dataclass(frozen=True)
class JudgeTransportResponse:
    """Normalized response returned by an injectable judge transport."""

    text: str
    stop_reason: str | None = "end_turn"
    refusal_category: str | None = None
    tokens: TokenCounts = field(default_factory=TokenCounts)


@dataclass
class JudgeCall:
    """Result of one (possibly escalated) fail-closed judge call."""

    payload: dict[str, Any] | None
    model: str
    escalated: bool
    tokens: TokenCounts
    error: JudgeError | None = None
    raw_text: str | None = None
    provision_window: str = ""
    escalation_error: JudgeError | None = None
    coerced_verdict: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and self.payload is not None


JudgeTransport = Callable[[JudgeTransportRequest], JudgeTransportResponse]


def _pairs_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON float: {raw!r}")
    return value


def _reject_constant(token: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {token!r}")


def extract_json_object(text: str | None) -> dict[str, Any] | None:
    """Parse a strict JSON object (rejecting duplicate keys and NaN/Infinity)."""
    if not text:
        return None
    candidate = text.strip()
    if candidate.startswith("```"):
        stripped = candidate.strip("`")
        newline = stripped.find("\n")
        if newline != -1 and " " not in stripped[:newline]:
            stripped = stripped[newline + 1 :]
        candidate = stripped.strip()

    def _loads(raw: str) -> dict[str, Any] | None:
        try:
            parsed = json.loads(
                raw,
                object_pairs_hook=_pairs_without_duplicates,
                parse_float=_finite_float,
                parse_constant=_reject_constant,
            )
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    direct = _loads(candidate)
    if direct is not None:
        return direct
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end != -1 and end > start:
        return _loads(candidate[start : end + 1])
    return None


def coerce_pass_with_findings(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Coerce a raw ``pass`` verdict that still carries findings into ``flag``."""
    updated = deepcopy(payload)
    findings = updated.get("findings")
    if (
        updated.get("verdict") == "pass"
        and isinstance(findings, list)
        and len(findings) > 0
    ):
        updated["raw_verdict"] = "pass"
        updated["verdict"] = "flag"
        return updated, True
    return updated, False


def _payload_confidence(payload: dict[str, Any] | None) -> float | None:
    if not payload:
        return None
    value = payload.get("confidence")
    if isinstance(value, bool):
        return None
    try:
        numeric = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    if numeric is None or not math.isfinite(numeric):
        return None
    return numeric


class CrossFamilyJudgeHarness:
    """Fail-closed cross-family judge harness with injectable transport.

    Refusals (``stop_reason == "refusal"``) never swap to another model and
    never escalate: rerouting declined provisions to a different model would
    introduce hidden selection bias on exactly the declined subset.
    """

    def __init__(
        self,
        *,
        judge_model: str,
        generator_model: str,
        transport: JudgeTransport,
        escalation_model: str | None = None,
        provision_chars: int = DEFAULT_PROVISION_CHARS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        escalate_below: float = DEFAULT_ESCALATE_BELOW,
        allowed_judge_families: frozenset[str] | None = None,
    ) -> None:
        self.judge_model = judge_model
        self.generator_model = generator_model
        self.transport = transport
        self.escalation_model = escalation_model
        self.provision_chars = provision_chars
        self.max_tokens = max_tokens
        self.escalate_below = escalate_below
        self.allowed_judge_families = allowed_judge_families

    def _config_problem(self) -> str | None:
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or self.max_tokens < 1:
            return f"max_tokens={self.max_tokens!r} must be a positive integer"
        if (
            isinstance(self.provision_chars, bool)
            or not isinstance(self.provision_chars, int)
            or self.provision_chars < 1
        ):
            return f"provision_chars={self.provision_chars!r} must be a positive integer"
        if (
            isinstance(self.escalate_below, bool)
            or not isinstance(self.escalate_below, (int, float))
            or not math.isfinite(float(self.escalate_below))
            or not (0.0 <= float(self.escalate_below) <= 1.0)
        ):
            return f"escalate_below={self.escalate_below!r} must lie in [0, 1]"
        return None

    def call(
        self,
        *,
        system: str,
        provision_text: str,
        user_prompt: str,
        schema: dict[str, Any],
        escalate: bool = True,
    ) -> JudgeCall:
        """Execute a fail-closed cross-family judge call."""
        cross_problem = check_cross_family(
            self.generator_model,
            self.judge_model,
            allowed_judge_families=self.allowed_judge_families,
        )
        if cross_problem is not None:
            return JudgeCall(
                payload=None,
                model=self.judge_model,
                escalated=False,
                tokens=TokenCounts(),
                error=JudgeError(type="cross_family_guard", message=cross_problem),
            )

        cfg_problem = self._config_problem()
        if cfg_problem is not None:
            return JudgeCall(
                payload=None,
                model=self.judge_model,
                escalated=False,
                tokens=TokenCounts(),
                error=JudgeError(type="config_error", message=cfg_problem),
            )

        window = truncate_provision(provision_text, self.provision_chars)
        first = self._one_call(
            model=self.judge_model,
            system=system,
            provision_window=window,
            user_prompt=user_prompt,
            schema=schema,
        )
        # Never escalate or silently swap models on refusal or any other error.
        if not first.ok:
            return first

        confidence = _payload_confidence(first.payload)
        should_escalate = (
            escalate
            and confidence is not None
            and confidence < self.escalate_below
            and bool(self.escalation_model)
            and self.escalation_model != self.judge_model
        )
        if not should_escalate:
            return first

        assert self.escalation_model is not None
        esc_cross_problem = check_cross_family(
            self.generator_model,
            self.escalation_model,
            allowed_judge_families=self.allowed_judge_families,
        )
        if esc_cross_problem is not None:
            first.escalation_error = JudgeError(
                type="cross_family_guard",
                message=esc_cross_problem,
            )
            return first

        second = self._one_call(
            model=self.escalation_model,
            system=system,
            provision_window=window,
            user_prompt=user_prompt,
            schema=schema,
        )
        if not second.ok:
            first.tokens = first.tokens + second.tokens
            first.escalation_error = second.error or JudgeError(
                type="unknown",
                message="escalation call failed",
            )
            return first
        second.escalated = True
        second.tokens = first.tokens + second.tokens
        return second

    def _one_call(
        self,
        *,
        model: str,
        system: str,
        provision_window: str,
        user_prompt: str,
        schema: dict[str, Any],
    ) -> JudgeCall:
        request = JudgeTransportRequest(
            model=model,
            system=system,
            user_prompt=user_prompt,
            provision_window=provision_window,
            schema=deepcopy(schema),
            max_tokens=self.max_tokens,
        )
        try:
            response = self.transport(request)
        except Exception as exc:  # noqa: BLE001 - fail closed without raising
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=TokenCounts(),
                error=JudgeError(
                    type="transport_error",
                    message=f"{type(exc).__name__}: {exc}",
                ),
                provision_window=provision_window,
            )

        stop_reason = response.stop_reason
        if stop_reason == "refusal":
            # Safety decline carries no verdict even if its body parses as JSON.
            # Fail closed with zero model-swap fallback and zero escalation.
            suffix = (
                f" (category: {response.refusal_category})"
                if response.refusal_category
                else ""
            )
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=response.tokens,
                error=JudgeError(
                    type="refusal",
                    message=f"judge model {model!r} declined the request{suffix}",
                ),
                raw_text=response.text or None,
                provision_window=provision_window,
            )

        payload = extract_json_object(response.text)
        required = schema.get("required", [])
        missing = (
            [key for key in required if key not in payload]
            if payload is not None
            else None
        )
        truncation = TRUNCATION_STOP_REASONS.get(stop_reason or "")
        if truncation and (payload is None or missing):
            if truncation == "max_tokens":
                message = (
                    f"judge reply hit the {self.max_tokens}-token output budget "
                    f"before its JSON closed ({response.tokens.output} output tokens)"
                )
            else:
                message = (
                    "judge reply stopped at the model context window before its "
                    f"JSON closed ({response.tokens.input} input tokens)"
                )
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=response.tokens,
                error=JudgeError(type=truncation, message=message),
                raw_text=response.text,
                provision_window=provision_window,
            )

        if payload is None:
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=response.tokens,
                error=JudgeError(
                    type="parse_error",
                    message="judge response was not a valid strict JSON object",
                ),
                raw_text=response.text,
                provision_window=provision_window,
            )

        if missing:
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=response.tokens,
                error=JudgeError(
                    type="schema_error",
                    message=f"judge response missing required keys: {missing}",
                ),
                raw_text=response.text,
                provision_window=provision_window,
            )

        normalized, coerced = coerce_pass_with_findings(payload)
        return JudgeCall(
            payload=normalized,
            model=model,
            escalated=False,
            tokens=response.tokens,
            raw_text=response.text,
            provision_window=provision_window,
            coerced_verdict=coerced,
        )
