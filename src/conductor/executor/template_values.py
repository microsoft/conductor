"""Recursive rendering of template-bearing values into JSON-safe data.

Shared by ``type: mcp`` step ``arguments`` and ``$continue`` route ``with:``
carries. Dicts and lists are walked recursively; string leaves are
Jinja2-rendered against the workflow context; YAML-native scalars pass
through unchanged.

Two coercion policies exist:

- ``auto`` (:func:`render_template_value`): each fully rendered string is
  YAML-parsed and whatever it parses as is the value (the set-step ``auto``
  rule). ``"105"`` becomes ``105`` and ``"[1, 2]"`` becomes a list.
- input-schema aware (:func:`render_carried_inputs`): a carry bound to a
  declared ``string`` input keeps its rendered text verbatim, so a cursor such
  as ``"007"`` or ``"1e3"`` is not turned into a number. Other declared types
  use the ``auto`` rule and are then checked against the declaration.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ruamel.yaml.error import YAMLError

from conductor.exceptions import ExecutionError, TemplateError
from conductor.executor.set_step import _to_json_safe, _yaml_load

if TYPE_CHECKING:
    from conductor.config.schema import InputDef
    from conductor.executor.template import TemplateRenderer

logger = logging.getLogger(__name__)

# Explicit null markers recognised by the auto-coercion rule; a render that
# parses to None through any other string keeps its raw form (mirrors the
# set-step auto rule).
_NULL_MARKERS = frozenset({"null", "~", "Null", "NULL"})

_TYPE_CHECKS: dict[str, Any] = {
    "string": lambda x: isinstance(x, str),
    "number": lambda x: isinstance(x, int | float) and not isinstance(x, bool),
    "boolean": lambda x: isinstance(x, bool),
    "array": lambda x: isinstance(x, list),
    "object": lambda x: isinstance(x, dict),
}


def coerce_auto(rendered: str, label: str) -> Any:
    """Coerce a rendered template string using the set-step ``auto`` rule.

    The WHOLE rendered string is YAML-parsed and whatever it parses as is the
    value: a scalar (``"105"`` -> ``int``, ``"true"`` -> ``bool``, ``"null"``
    -> ``None``) or a collection (``"[1, 2]"`` -> ``list``, ``"a: 1"`` ->
    ``dict``). This applies to embedded templates too — ``"1{{ x }}"`` with
    ``x=2`` renders ``"12"`` and becomes the integer ``12``; only renders
    whose text parses as a plain string (e.g. ``"pre-{{ x }}"`` ->
    ``"pre-2"``, multi-word prose) stay strings. Empty and whitespace-only
    renders bind ``""`` rather than ``None``. A render that parses to ``None``
    through any string other than an explicit null marker keeps its raw form,
    so users don't get a surprise null value.

    Args:
        rendered: The template's rendered string output.
        label: Human-readable label for debug messages.

    Returns:
        The coerced value.
    """
    stripped = rendered.strip()
    if not stripped:
        return ""
    try:
        parsed = _yaml_load(rendered)
    except YAMLError:
        # A malformed render passes the raw string so the consumer surfaces
        # the issue; logged at debug level, mirroring the set-step auto rule.
        logger.debug(
            "%s: yaml.safe_load failed for auto-detect; using raw string",
            label,
            exc_info=True,
        )
        return rendered
    if parsed is None and stripped not in _NULL_MARKERS:
        return rendered
    return parsed


def render_template_value(
    renderer: TemplateRenderer,
    value: Any,
    context: dict[str, Any],
    label: str,
) -> Any:
    """Recursively render string leaves and auto-coerce each rendered string.

    ``FileString`` values (from the ``!file`` tag) are ``str`` subclasses and
    render like normal templates, yielding plain strings. All other YAML-native
    scalars (int / float / bool / None) pass through unchanged.

    Args:
        renderer: Template renderer instance.
        value: The value to render (dict / list / scalar).
        context: Workflow context for template rendering.
        label: Human-readable label for error messages (grows with nesting).

    Returns:
        The rendered value with the same container shape.
    """
    if isinstance(value, dict):
        return {
            key: render_template_value(renderer, sub, context, f"{label}.{key}")
            for key, sub in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [render_template_value(renderer, item, context, label) for item in value]
    if isinstance(value, str):
        rendered = renderer.render(value, context)
        return coerce_auto(rendered, label)
    return value


def render_carried_inputs(
    renderer: TemplateRenderer,
    carries: Mapping[str, Any],
    context: dict[str, Any],
    input_schema: Mapping[str, InputDef] | None,
    label: str,
) -> dict[str, Any]:
    """Render ``$continue`` carries into JSON-safe next-generation input values.

    When the workflow declares inputs, every carried name must be declared and
    the rendered value must match its declared type. A carry bound to a
    ``string`` input whose template is a plain string keeps the rendered text
    verbatim. Undeclared workflows (no ``input:`` block) use the ``auto`` rule.

    Args:
        renderer: Template renderer instance.
        carries: The route's ``with:`` mapping.
        context: Evaluation context of the completed generation.
        input_schema: The workflow's declared inputs, or ``None``/empty.
        label: Route description used in error messages.

    Returns:
        Mapping of input names to rendered, JSON-safe values.

    Raises:
        TemplateError: If a carry template fails to render.
        ExecutionError: If a carry names an undeclared input, its value does
            not match the declared type, or it is not JSON-safe.
    """
    declared = dict(input_schema or {})
    result: dict[str, Any] = {}
    for key, raw in carries.items():
        item_label = f"{label} carried input {key!r}"
        input_def = declared.get(key)
        if declared and input_def is None:
            raise ExecutionError(
                f"{item_label} is not a declared workflow input",
                suggestion=f"Declare it under workflow.input or carry one of: "
                f"{', '.join(sorted(declared))}",
            )
        try:
            if input_def is not None and input_def.type == "string" and isinstance(raw, str):
                value: Any = renderer.render(raw, context)
            else:
                value = render_template_value(renderer, raw, context, item_label)
        except TemplateError as exc:
            raise TemplateError(
                f"{item_label} template failed: {exc.args[0]}",
                suggestion=exc.suggestion,
                file_path=exc.file_path,
                line_number=exc.line_number,
                template_string=exc.template_string,
                undefined_variable=exc.undefined_variable,
            ) from exc
        value = _to_json_safe(value, item_label)
        if input_def is not None:
            check = _TYPE_CHECKS.get(input_def.type)
            if value is None and not input_def.required:
                pass
            elif check is not None and not check(value):
                raise ExecutionError(
                    f"{item_label} rendered a {type(value).__name__}, but the input is "
                    f"declared as {input_def.type!r}",
                    suggestion="Adjust the carry template or the input declaration so "
                    "their types agree",
                )
        result[key] = value
    return result
