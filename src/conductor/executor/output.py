"""Output parsing and validation for agent responses.

This module provides functions for validating agent output against
declared output schemas.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from conductor import redaction
from conductor.config.schema import PATTERN_MATCH_TIMEOUT_SECONDS, OutputField
from conductor.exceptions import ValidationError

logger = logging.getLogger(__name__)

_CONTAINER_START = re.compile(r"[{\[]")

# A bracketed run that closes without any JSON structure, such as ``{x}`` or
# ``[see docs]``. Anything else that fails to decode is a malformed payload.
_PROSE_FRAGMENT = re.compile(r"""\{[^{}\[\]:'"]*\}|\[(?!\s*['"])[^{}\[\]]*\]""")


def _diagnostic_value(value: Any) -> Any:
    """Scrub before repr or slicing can hide a registered value from the run redactor."""
    scrubber = redaction.current()
    return scrubber.scrub(value) if scrubber is not None else value


def validate_output(
    content: dict[str, Any],
    schema: dict[str, OutputField],
    *,
    warn_undeclared_keys: bool = False,
) -> None:
    """Validate agent output against declared schema.

    Checks that all required fields are present and have the correct types.
    Nested object properties and array items are validated recursively.

    Args:
        content: Agent's output content as a dictionary.
        schema: Expected output schema with field definitions.
        warn_undeclared_keys: When ``True``, log a warning for any keys in
            ``content`` that are not declared in ``schema``. This is useful for
            provider-backed (LLM) agents, where a typo in an optional field
            name silently drops data. Engine step types such as ``script`` and
            ``set`` intentionally leave this off: scripts always carry the
            injected ``stdout``/``stderr``/``exit_code`` baseline keys, and both
            step types are deterministic/author-controlled rather than produced
            by a non-deterministic model.

    Raises:
        ValidationError: If output doesn't match schema (missing fields or wrong types).

    Example:
        >>> from conductor.config.schema import OutputField
        >>> schema = {"answer": OutputField(type="string")}
        >>> validate_output({"answer": "Hello"}, schema)  # OK
        >>> validate_output({}, schema)  # Raises ValidationError
    """
    for field_name, field_def in schema.items():
        if field_name not in content:
            if not field_def.required:
                continue
            raise ValidationError(
                f"Missing required output field: {field_name}",
                suggestion=f"Ensure agent returns '{field_name}' in output",
            )

        _validate_field(
            field_name, content[field_name], field_def, warn_undeclared_keys=warn_undeclared_keys
        )

    if warn_undeclared_keys:
        undeclared_keys = [k for k in content if k not in schema]
        if undeclared_keys:
            logger.warning(
                "Output contains undeclared fields not present in the output schema: %s — "
                "check for typos against the declared output fields",
                _diagnostic_value(undeclared_keys),
            )


def _check_constraints(field_name: str, value: Any, field_def: OutputField) -> None:
    """Validate scalar constraints and array lengths for a field.

    Called after the type check has passed, so ``value`` is known to match
    ``field_def.type``. Raises ``ValidationError`` with a suggestion on failure.
    """
    if field_def.enum is not None and value not in field_def.enum:
        choices = _diagnostic_value(field_def.enum)
        raise ValidationError(
            f"Output field '{field_name}' must be one of {choices!r}, "
            f"got {_diagnostic_value(value)!r}",
            suggestion=f"Ensure '{field_name}' is one of {choices!r}",
        )

    if field_def.type == "array":
        count = len(value)
        if field_def.minItems is not None and count < field_def.minItems:
            raise ValidationError(
                f"Output field '{field_name}' requires minItems {field_def.minItems}, got {count}",
                suggestion=f"Return at least {field_def.minItems} items for '{field_name}'",
            )
        if field_def.maxItems is not None and count > field_def.maxItems:
            raise ValidationError(
                f"Output field '{field_name}' exceeds maxItems {field_def.maxItems}, got {count}",
                suggestion=f"Return at most {field_def.maxItems} items for '{field_name}'",
            )

    if field_def.type == "string":
        if field_def.minLength is not None and len(value) < field_def.minLength:
            raise ValidationError(
                f"Output field '{field_name}' is shorter than minLength {field_def.minLength} "
                f"(received: {_describe_value(value)})",
                suggestion=f"Ensure '{field_name}' has at least {field_def.minLength} characters",
            )
        if field_def.maxLength is not None and len(value) > field_def.maxLength:
            raise ValidationError(
                f"Output field '{field_name}' is longer than maxLength {field_def.maxLength} "
                f"(received: {_describe_value(value)})",
                suggestion=f"Ensure '{field_name}' has at most {field_def.maxLength} characters",
            )

    if field_def.pattern is not None:
        try:
            match = field_def.compiled_pattern.search(value, timeout=PATTERN_MATCH_TIMEOUT_SECONDS)
        except TimeoutError as e:
            raise ValidationError(
                f"Output field '{field_name}' pattern match exceeded the "
                f"{PATTERN_MATCH_TIMEOUT_SECONDS}s time limit",
                suggestion=(
                    f"Simplify the pattern for '{field_name}' "
                    "or check for catastrophic backtracking"
                ),
            ) from e
        if match is None:
            raise ValidationError(
                f"Output field '{field_name}' does not match pattern '{field_def.pattern}' "
                f"(received: {_describe_value(value)})",
                suggestion=f"Ensure '{field_name}' matches the pattern '{field_def.pattern}'",
            )

    if field_def.type == "number":
        if field_def.minimum is not None and value < field_def.minimum:
            raise ValidationError(
                f"Output field '{field_name}' is below minimum {field_def.minimum} "
                f"(received: {_describe_value(value)})",
                suggestion=f"Ensure '{field_name}' is at least {field_def.minimum}",
            )
        if field_def.maximum is not None and value > field_def.maximum:
            raise ValidationError(
                f"Output field '{field_name}' is above maximum {field_def.maximum} "
                f"(received: {_describe_value(value)})",
                suggestion=f"Ensure '{field_name}' is at most {field_def.maximum}",
            )


def _validate_field(
    field_name: str,
    value: Any,
    field_def: OutputField,
    *,
    warn_undeclared_keys: bool = False,
) -> None:
    """Validate a single value against its output field definition.

    Recursively validates nested object properties and array items so
    ``array<object>`` and deeper combinations are checked at every depth,
    matching the recursion the object branch has always had.

    Args:
        field_name: Field name used in error messages (array items keep the
            parent array's name, matching the existing message style).
        value: The value to validate.
        field_def: The field definition to validate against.
        warn_undeclared_keys: Forwarded to nested ``validate_output`` calls so
            undeclared-key warnings are threaded through object properties and
            array items consistently.

    Raises:
        ValidationError: If the value or any nested value doesn't match.
    """
    if value is None:
        if field_def.nullable:
            return
        raise ValidationError(
            f"Output field '{field_name}' must not be null",
            suggestion=f"Ensure '{field_name}' is not null or set nullable: true",
        )

    if not check_type(value, field_def.type):
        raise ValidationError(
            f"Output field '{field_name}' has wrong type: "
            f"expected {field_def.type}, got {type(value).__name__} "
            f"(received: {_describe_value(value)})",
            suggestion=f"Ensure agent returns correct type for '{field_name}'",
        )

    _check_constraints(field_name, value, field_def)

    if field_def.type == "object" and field_def.properties and isinstance(value, dict):
        validate_output(value, field_def.properties, warn_undeclared_keys=warn_undeclared_keys)

    if field_def.type == "array" and field_def.items and isinstance(value, list):
        for i, item in enumerate(value):
            if item is None and field_def.items.nullable:
                continue
            if not check_type(item, field_def.items.type):
                raise ValidationError(
                    f"Array item {i} in '{field_name}' has wrong type: "
                    f"expected {field_def.items.type}, got {type(item).__name__} "
                    f"(received: {_describe_value(item)})",
                    suggestion=f"Ensure all items in '{field_name}' have correct type",
                )
            _validate_field(
                f"array item {i} in '{field_name}'",
                item,
                field_def.items,
                warn_undeclared_keys=warn_undeclared_keys,
            )


def _describe_value(value: Any, max_chars: int = 200) -> str:
    """Render a value for an error message, describing containers by shape.

    Diagnosing a shape mismatch from logs alone is impractical when the
    message names only the two types. ``validate_output`` also runs on ``set``
    and ``script`` step output, so dict and list values are reduced to their
    keys or length rather than dumped. Scalars are still rendered via ``repr``
    and truncated, since a mismatched scalar is usually the whole diagnosis.

    Args:
        value: The value that failed validation.
        max_chars: Maximum length of the rendered value before truncation.

    Returns:
        A short description suitable for an error message.
    """
    if isinstance(value, dict):
        keys = sorted(str(k) for k in value)
        rendered = f"object with keys {_diagnostic_value(keys)}"
    elif isinstance(value, list):
        return f"array of {len(value)} item(s)"
    else:
        rendered = repr(_diagnostic_value(value))

    if len(rendered) > max_chars:
        return rendered[:max_chars] + "..."
    return rendered


def check_type(value: Any, expected: str) -> bool:
    """Check if value matches expected type.

    Args:
        value: The value to check.
        expected: The expected type name (string, number, boolean, array, object).

    Returns:
        True if value matches expected type, False otherwise.
    """
    type_map: dict[str, type | tuple[type, ...]] = {
        "string": str,
        "number": (int, float),
        "boolean": bool,
        "array": list,
        "object": dict,
    }

    expected_types = type_map.get(expected)
    if expected_types is None:
        # Unknown type - accept any value
        return True

    # Special handling for number type to exclude booleans
    # (in Python, bool is a subclass of int)
    if expected == "number" and isinstance(value, bool):
        return False

    return isinstance(value, expected_types)


def scan_json_payload(text: str) -> Any:
    """Decode the JSON payload in text that may have prose around it.

    Containers are decoded whole, outermost first, so a member of a malformed
    or truncated payload is never returned in its place. The first object wins.
    An array is returned only when no object follows it, because prose can
    contain citations such as ``[1]``.

    Args:
        text: Response text, already stripped of code fences if it had any.

    Returns:
        The decoded object or array, or a scalar if that is the whole text.

    Raises:
        json.JSONDecodeError: If a payload is malformed or there is none.
    """
    decoder = json.JSONDecoder()
    first_array: list[Any] | None = None
    pos = 0
    while (opener := _CONTAINER_START.search(text, pos)) is not None:
        start = opener.start()
        try:
            value, pos = decoder.raw_decode(text, start)
        except json.JSONDecodeError as e:
            prose = _PROSE_FRAGMENT.match(text, start)
            # Text before the error position means part of a payload decoded.
            if prose is None or text[start + 1 : e.pos].strip():
                raise
            pos = prose.end()
            continue
        if isinstance(value, dict):
            return value
        if first_array is None:
            first_array = value

    if first_array is not None:
        return first_array
    return json.loads(text)


def parse_json_output(raw_response: str) -> dict[str, Any]:
    """Parse JSON from an agent's raw response.

    Attempts to extract JSON from the response, handling common cases
    like markdown code blocks.

    Args:
        raw_response: The raw text response from the agent.

    Returns:
        Parsed JSON as a dictionary.

    Raises:
        ValidationError: If JSON parsing fails.
    """
    text = re.sub(
        r"^(?:\s*<think>.*?</think>\s*)+",
        "",
        raw_response.strip(),
        flags=re.DOTALL | re.IGNORECASE,
    )

    # Try to extract JSON from markdown code blocks. Two-stage strategy:
    # 1. Non-greedy findall + try-parse each candidate (first valid wins).
    #    Handles the common case of multiple fenced blocks in one response
    #    (e.g. "initial answer ... revised answer") where the first complete
    #    JSON block is the authoritative one.
    # 2. Greedy single capture as fallback. Handles the case where the JSON
    #    contains literal ``` inside a string field, which breaks non-greedy
    #    matching at the inner fence but is recovered by closing at the LAST
    #    fence in the response.
    candidates = re.findall(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    for candidate in candidates:
        stripped = candidate.strip()
        try:
            result = json.loads(stripped)
            if isinstance(result, dict):
                return result
            return {"result": result}
        except json.JSONDecodeError:
            continue
    greedy = re.search(r"```(?:json)?\s*\n?(.*)\n?```", text, re.DOTALL)
    if greedy:
        text = greedy.group(1).strip()

    try:
        result = scan_json_payload(text)
    except json.JSONDecodeError as e:
        raise ValidationError(
            f"Failed to parse JSON from agent response: {e}",
            suggestion="Ensure agent outputs valid JSON format",
        ) from e
    if isinstance(result, dict):
        return result
    # If result is not a dict, wrap it
    return {"result": result}
