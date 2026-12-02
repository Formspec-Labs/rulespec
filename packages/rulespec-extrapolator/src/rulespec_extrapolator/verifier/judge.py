"""Cross-family judge guard, provision truncation, and fail-closed refusal harness.

Enforces three invariants for model-based fidelity verification:

1. Cross-family separation: a judge whose provider family matches the generator
   (or whose family cannot be determined) is refused before any model call.
2. Head+tail provision truncation: long provisions are truncated with an exact
   2/3 head and 1/3 tail split so both operative openings and closing boundary
   or exception clauses remain visible to the judge.
3. Fail-closed refusals, truncation, and schema validation: any observed safety
   refusal (on either primary or escalation calls) is terminal (``ok=False``,
   ``payload=None``) with zero silent model-swap fallback; truncated or
   unexpected stop reasons always fail closed; responses are depth-bounded and
   validated against the declared JSON schema.
"""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
from typing import Any

DEFAULT_PROVISION_CHARS = 24_000
DEFAULT_MAX_TOKENS = 16_000
DEFAULT_ESCALATE_BELOW = 0.6
MAX_JUDGE_JSON_DEPTH = 64
TRUNCATION_NOTE = "\n\n[... provision window truncated for judge token budget ...]\n\n"

SUCCESS_STOP_REASONS: frozenset[str] = frozenset({"end_turn", "stop"})
TRUNCATION_STOP_REASONS: dict[str, str] = {
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "context_window_exceeded",
}

_JSON_STRUCTURE_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|[\[\]{}]')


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
    verifier. When ``max_chars`` leaves no room for ``TRUNCATION_NOTE``
    (``budget <= 0``), returns the leading ``max_chars`` characters.
    """
    if text is None:
        return ""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    budget = max_chars - len(TRUNCATION_NOTE)
    if budget <= 0:
        return text[:max_chars]
    head = budget * 2 // 3
    tail = budget - head  # Always >= 1 for any budget >= 1.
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
    artifact_json: str = ""
    artifact_sha256: str = ""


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
    artifact_sha256: str = ""
    escalation_error: JudgeError | None = None
    coerced_verdict: bool = False
    attempts: tuple[JudgeCall, ...] = ()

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


def _exceeds_json_depth(text: str, max_depth: int = MAX_JUDGE_JSON_DEPTH) -> bool:
    depth = 0
    for match in _JSON_STRUCTURE_RE.finditer(text):
        token = match.group()
        if token in ("[", "{"):
            depth += 1
            if depth > max_depth:
                return True
        elif token in ("]", "}"):
            depth = max(depth - 1, 0)
    return False


def _unwrap_single_fence(candidate: str) -> str:
    if not candidate.startswith("```"):
        return candidate
    lines = candidate.splitlines()
    if len(lines) >= 2 and lines[-1].strip() == "```":
        header = lines[0][3:].strip()
        if not header or " " not in header:
            return "\n".join(lines[1:-1]).strip()
    return candidate


def extract_json_object(
    text: str | None,
    *,
    max_depth: int = MAX_JUDGE_JSON_DEPTH,
) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a strict, depth-bounded JSON object.

    Returns ``(payload, error_reason)``. Accepts only a complete JSON object
    (optionally wrapped in a single markdown code fence), refusing duplicate
    keys, non-finite numbers, excessive container nesting, and trailing prose.
    """
    if not text or not text.strip():
        return None, "judge response was empty"
    candidate = _unwrap_single_fence(text.strip())
    if _exceeds_json_depth(candidate, max_depth=max_depth):
        return None, f"judge JSON response exceeds maximum nesting depth {max_depth}"
    try:
        parsed = json.loads(
            candidate,
            object_pairs_hook=_pairs_without_duplicates,
            parse_float=_finite_float,
            parse_constant=_reject_constant,
        )
    except RecursionError:
        return None, "judge JSON nesting exhausted interpreter recursion limit"
    except (ValueError, TypeError) as exc:
        return None, f"judge response was not valid strict JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, "judge response must be a JSON object"
    return parsed, None


_SUPPORTED_SCHEMA_KEYWORDS: frozenset[str] = frozenset(
    {
        "$schema",
        "$id",
        "title",
        "description",
        "type",
        "enum",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "required",
        "properties",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
    }
)


_VALID_JSON_SCHEMA_TYPES: frozenset[str] = frozenset(
    {"object", "array", "string", "boolean", "null", "integer", "number"}
)


def _finite_number(value: Any) -> float | None:
    """Convert a JSON int/float (excluding bool) to a finite float without OverflowError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except OverflowError:
        return None
    return numeric if math.isfinite(numeric) else None


def _validate_schema_definition(schema: Any, path: str = "$", _depth: int = 0) -> list[str]:
    """Validate caller-provided schema definitions before transport.

    Rejects unsupported keywords, excessive nesting, and malformed keyword
    value types (e.g. non-list ``enum``, non-string ``required`` entries,
    non-numeric ``minimum``/``maximum``, or invalid ``type`` declarations) so
    ``_validate_schema`` never raises ordinary Python exceptions post-transport.
    """
    if _depth > MAX_JUDGE_JSON_DEPTH:
        return [f"{path}: schema nesting exceeds maximum depth {MAX_JUDGE_JSON_DEPTH}"]
    if not isinstance(schema, dict):
        return [f"{path}: schema must be a JSON object"]
    errors: list[str] = []
    for raw_key in schema:
        if not isinstance(raw_key, str):
            errors.append(f"{path}: schema keyword must be a string, got {type(raw_key).__name__}")
    unsupported = sorted(
        k for k in schema if isinstance(k, str) and k not in _SUPPORTED_SCHEMA_KEYWORDS
    )
    if unsupported:
        errors.append(f"{path}: unsupported JSON Schema keyword(s) {unsupported}")

    for meta_key in ("$schema", "$id", "title", "description"):
        if meta_key in schema and not isinstance(schema[meta_key], str):
            errors.append(f"{path}.{meta_key} must be a string")

    if "type" in schema:
        schema_type = schema["type"]
        if isinstance(schema_type, str):
            if schema_type not in _VALID_JSON_SCHEMA_TYPES:
                errors.append(f"{path}.type has unsupported type {schema_type!r}")
        elif isinstance(schema_type, list) and schema_type:
            for idx, entry in enumerate(schema_type):
                if not isinstance(entry, str) or entry not in _VALID_JSON_SCHEMA_TYPES:
                    errors.append(f"{path}.type[{idx}] has unsupported type {entry!r}")
        else:
            errors.append(f"{path}.type must be a valid JSON Schema type name or nonempty list of names")

    if "enum" in schema:
        enum_val = schema["enum"]
        if not isinstance(enum_val, list) or not enum_val:
            errors.append(f"{path}.enum must be a nonempty list")

    for bound_key in ("minLength", "maxLength", "minItems", "maxItems"):
        if bound_key in schema:
            val = schema[bound_key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errors.append(f"{path}.{bound_key} must be a non-negative integer")
    if (
        isinstance(schema.get("minLength"), int)
        and not isinstance(schema.get("minLength"), bool)
        and isinstance(schema.get("maxLength"), int)
        and not isinstance(schema.get("maxLength"), bool)
        and schema["minLength"] > schema["maxLength"]
    ):
        errors.append(f"{path}.minLength cannot exceed maxLength")
    if (
        isinstance(schema.get("minItems"), int)
        and not isinstance(schema.get("minItems"), bool)
        and isinstance(schema.get("maxItems"), int)
        and not isinstance(schema.get("maxItems"), bool)
        and schema["minItems"] > schema["maxItems"]
    ):
        errors.append(f"{path}.minItems cannot exceed maxItems")

    min_num: float | None = None
    max_num: float | None = None
    if "minimum" in schema:
        min_num = _finite_number(schema["minimum"])
        if min_num is None:
            errors.append(f"{path}.minimum must be a finite number")
    if "maximum" in schema:
        max_num = _finite_number(schema["maximum"])
        if max_num is None:
            errors.append(f"{path}.maximum must be a finite number")
    if min_num is not None and max_num is not None and min_num > max_num:
        errors.append(f"{path}.minimum cannot exceed maximum")

    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or any(not isinstance(item, str) for item in req):
            errors.append(f"{path}.required must be a list of strings")

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            errors.append(f"{path}.properties must be an object")
        else:
            for key, sub in props.items():
                if not isinstance(key, str):
                    errors.append(f"{path}.properties key must be a string")
                    continue
                errors.extend(_validate_schema_definition(sub, f"{path}.properties.{key}", _depth + 1))

    if "additionalProperties" in schema:
        add_props = schema["additionalProperties"]
        if isinstance(add_props, dict):
            errors.extend(
                _validate_schema_definition(add_props, f"{path}.additionalProperties", _depth + 1)
            )
        elif not isinstance(add_props, bool):
            errors.append(f"{path}.additionalProperties must be a boolean or schema object")

    if "items" in schema:
        items = schema["items"]
        if not isinstance(items, dict):
            errors.append(f"{path}.items must be a schema object")
        else:
            errors.extend(_validate_schema_definition(items, f"{path}.items", _depth + 1))

    return errors


def _matches_schema_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return _finite_number(value) is not None
    return False


def _validate_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate ``value`` against the supported JSON Schema subset."""
    errors: list[str] = []
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_schema_type(value, expected_type):
            return [f"{path}: expected type {expected_type}, got {type(value).__name__}"]
    elif isinstance(expected_type, list):
        if not any(_matches_schema_type(value, t) for t in expected_type if isinstance(t, str)):
            return [f"{path}: value does not match allowed types {expected_type}"]

    if "enum" in schema and not any(
        (type(value) is bool) == (type(opt) is bool) and value == opt
        for opt in schema["enum"]
    ):
        errors.append(f"{path}: value {value!r} is not in enum {schema['enum']!r}")

    if isinstance(value, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        if isinstance(min_len, int) and not isinstance(min_len, bool) and len(value) < min_len:
            errors.append(f"{path}: string length {len(value)} < minLength {min_len}")
        if isinstance(max_len, int) and not isinstance(max_len, bool) and len(value) > max_len:
            errors.append(f"{path}: string length {len(value)} > maxLength {max_len}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if (
            isinstance(minimum, (int, float))
            and not isinstance(minimum, bool)
            and value < minimum
        ):
            errors.append(f"{path}: value {value} < minimum {minimum}")
        if (
            isinstance(maximum, (int, float))
            and not isinstance(maximum, bool)
            and value > maximum
        ):
            errors.append(f"{path}: value {value} > maximum {maximum}")

    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    errors.append(f"{path}: missing required key {key!r}")
        props = schema.get("properties", {})
        if isinstance(props, dict):
            for key, subschema in props.items():
                if key in value and isinstance(subschema, dict):
                    errors.extend(_validate_schema(value[key], subschema, f"{path}.{key}"))
            add_props = schema.get("additionalProperties")
            if add_props is False:
                extra = sorted(set(value) - set(props))
                if extra:
                    errors.append(f"{path}: unexpected additional properties {extra}")
            elif isinstance(add_props, dict):
                for key in sorted(set(value) - set(props)):
                    errors.extend(_validate_schema(value[key], add_props, f"{path}.{key}"))

    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and not isinstance(min_items, bool) and len(value) < min_items:
            errors.append(f"{path}: array length {len(value)} < minItems {min_items}")
        if isinstance(max_items, int) and not isinstance(max_items, bool) and len(value) > max_items:
            errors.append(f"{path}: array length {len(value)} > maxItems {max_items}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                errors.extend(_validate_schema(item, item_schema, f"{path}[{idx}]"))

    return errors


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
    if not payload or "confidence" not in payload:
        return None
    return _finite_number(payload.get("confidence"))


class CrossFamilyJudgeHarness:
    """Fail-closed cross-family judge harness with injectable transport.

    Any safety refusal (``stop_reason == "refusal"``) — whether on the primary
    call or on an escalation call — is terminal for the judged case
    (``ok=False``, ``payload=None``), preserving all attempt diagnostics and
    token counts with zero silent model-swap fallback.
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
        esc = _finite_number(self.escalate_below)
        if esc is None or not (0.0 <= esc <= 1.0):
            return f"escalate_below={self.escalate_below!r} must lie in [0, 1]"
        return None

    def call(
        self,
        *,
        system: str,
        provision_text: str,
        user_prompt: str,
        schema: dict[str, Any],
        artifact_json: str | None = None,
        escalate: bool = True,
    ) -> JudgeCall:
        """Execute a fail-closed cross-family judge call.

        When ``artifact_json`` is provided, its exact UTF-8 bytes are passed in
        ``JudgeTransportRequest.artifact_json`` and its SHA-256 digest is bound
        into ``JudgeCall.artifact_sha256`` so downstream scoring rows cannot be
        attached to a different artifact on the same provision.
        """
        art_str = artifact_json if artifact_json is not None else ""
        art_sha = (
            hashlib.sha256(art_str.encode("utf-8")).hexdigest()
            if artifact_json is not None
            else ""
        )
        cfg_problem = self._config_problem()
        window = (
            truncate_provision(provision_text, self.provision_chars)
            if cfg_problem is None
            else ""
        )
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
                provision_window=window,
                artifact_sha256=art_sha,
            )

        if cfg_problem is not None:
            return JudgeCall(
                payload=None,
                model=self.judge_model,
                escalated=False,
                tokens=TokenCounts(),
                error=JudgeError(type="config_error", message=cfg_problem),
                provision_window=window,
                artifact_sha256=art_sha,
            )

        schema_def_errors = _validate_schema_definition(schema)
        if schema_def_errors:
            return JudgeCall(
                payload=None,
                model=self.judge_model,
                escalated=False,
                tokens=TokenCounts(),
                error=JudgeError(type="config_error", message="; ".join(schema_def_errors)),
                provision_window=window,
                artifact_sha256=art_sha,
            )

        first = self._one_call(
            model=self.judge_model,
            system=system,
            provision_window=window,
            user_prompt=user_prompt,
            schema=schema,
            artifact_json=art_str,
            artifact_sha256=art_sha,
        )
        first_attempt = deepcopy(first)
        # Never escalate or silently swap models on refusal or any other error.
        if not first.ok:
            first.attempts = (first_attempt,)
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
            first.attempts = (first_attempt,)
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
            first.attempts = (first_attempt,)
            return first

        second = self._one_call(
            model=self.escalation_model,
            system=system,
            provision_window=window,
            user_prompt=user_prompt,
            schema=schema,
            artifact_json=art_str,
            artifact_sha256=art_sha,
        )
        second_attempt = deepcopy(second)
        combined_tokens = first.tokens + second.tokens
        if not second.ok:
            # Any observed safety refusal (primary OR escalation) is terminal for
            # the judged case so the board never scores a declined case as usable.
            if second.error is not None and second.error.type == "refusal":
                return JudgeCall(
                    payload=None,
                    model=self.escalation_model,
                    escalated=True,
                    tokens=combined_tokens,
                    error=second.error,
                    raw_text=second.raw_text,
                    provision_window=window,
                    artifact_sha256=art_sha,
                    escalation_error=second.error,
                    attempts=(first_attempt, second_attempt),
                )
            first.tokens = combined_tokens
            first.escalation_error = second.error or JudgeError(
                type="unknown",
                message="escalation call failed",
            )
            first.attempts = (first_attempt, second_attempt)
            return first
        second.escalated = True
        second.tokens = combined_tokens
        second.attempts = (first_attempt, second_attempt)
        return second

    def _one_call(
        self,
        *,
        model: str,
        system: str,
        provision_window: str,
        user_prompt: str,
        schema: dict[str, Any],
        artifact_json: str = "",
        artifact_sha256: str = "",
    ) -> JudgeCall:
        request = JudgeTransportRequest(
            model=model,
            system=system,
            user_prompt=user_prompt,
            provision_window=provision_window,
            schema=deepcopy(schema),
            max_tokens=self.max_tokens,
            artifact_json=artifact_json,
            artifact_sha256=artifact_sha256,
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
                artifact_sha256=artifact_sha256,
            )

        def _err_call(err_type: str, msg: str, *, raw_text: str | None) -> JudgeCall:
            return JudgeCall(
                payload=None,
                model=model,
                escalated=False,
                tokens=response.tokens,
                error=JudgeError(type=err_type, message=msg),
                raw_text=raw_text,
                provision_window=provision_window,
                artifact_sha256=artifact_sha256,
            )

        raw_stop = response.stop_reason
        normalized_stop = (
            raw_stop.strip().lower() if isinstance(raw_stop, str) and raw_stop.strip() else None
        )
        if normalized_stop == "refusal":
            # Safety decline carries no verdict even if its body parses as JSON.
            # Fail closed with zero model-swap fallback and zero escalation.
            suffix = (
                f" (category: {response.refusal_category})"
                if response.refusal_category
                else ""
            )
            return _err_call(
                "refusal",
                f"judge model {model!r} declined the request{suffix}",
                raw_text=response.text or None,
            )

        truncation = TRUNCATION_STOP_REASONS.get(normalized_stop or "")
        if truncation is not None:
            # A truncated reply was cut off before completion and never qualifies
            # as a complete verdict, even if partial text happens to parse.
            if truncation == "max_tokens":
                message = (
                    f"judge reply hit the {self.max_tokens}-token output budget "
                    f"({response.tokens.output} output tokens)"
                )
            else:
                message = (
                    "judge reply stopped at the model context window "
                    f"({response.tokens.input} input tokens)"
                )
            return _err_call(truncation, message, raw_text=response.text)

        if normalized_stop not in SUCCESS_STOP_REASONS:
            return _err_call(
                "unexpected_stop_reason",
                f"judge reply ended with non-terminal stop_reason {raw_stop!r}",
                raw_text=response.text or None,
            )

        payload, parse_error = extract_json_object(response.text)
        if payload is None:
            return _err_call(
                "parse_error",
                parse_error or "judge response was not a valid strict JSON object",
                raw_text=response.text,
            )

        schema_errors = _validate_schema(payload, schema)
        if schema_errors:
            return _err_call("schema_error", "; ".join(schema_errors), raw_text=response.text)

        # Enforce one required core verdict contract at the harness boundary
        # regardless of how minimal the caller's JSON Schema is.
        verdict = payload.get("verdict")
        if not isinstance(verdict, str) or verdict not in {"pass", "flag"}:
            return _err_call(
                "schema_error",
                f"invalid or missing judge verdict {verdict!r}; expected 'pass' or 'flag'",
                raw_text=response.text,
            )
        if "findings" not in payload or not isinstance(payload["findings"], list):
            return _err_call(
                "schema_error",
                f"invalid or missing judge findings type {type(payload.get('findings')).__name__}; expected list",
                raw_text=response.text,
            )
        has_confidence = "confidence" in payload and payload["confidence"] is not None
        has_verdict_score = "verdict_score" in payload and payload["verdict_score"] is not None
        if not has_confidence and not has_verdict_score:
            return _err_call(
                "schema_error",
                "judge response must include a numeric 'confidence' or 'verdict_score' in [0, 1]",
                raw_text=response.text,
            )
        if has_confidence:
            conf = _finite_number(payload["confidence"])
            if conf is None or not (0.0 <= conf <= 1.0):
                return _err_call(
                    "schema_error",
                    f"invalid judge confidence {payload['confidence']!r}; expected finite number in [0, 1]",
                    raw_text=response.text,
                )
        if has_verdict_score:
            vs = _finite_number(payload["verdict_score"])
            if vs is None or not (0.0 <= vs <= 1.0):
                return _err_call(
                    "schema_error",
                    f"invalid judge verdict_score {payload['verdict_score']!r}; expected finite number in [0, 1]",
                    raw_text=response.text,
                )

        normalized, coerced = coerce_pass_with_findings(payload)
        return JudgeCall(
            payload=normalized,
            model=model,
            escalated=False,
            tokens=response.tokens,
            raw_text=response.text,
            provision_window=provision_window,
            artifact_sha256=artifact_sha256,
            coerced_verdict=coerced,
        )
