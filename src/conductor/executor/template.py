"""Jinja2-based template renderer for prompts and expressions.

This module provides the TemplateRenderer class for rendering Jinja2 templates
with workflow context, including custom filters for JSON serialization.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jinja2 import (
    BaseLoader,
    Environment,
    FileSystemLoader,
    StrictUndefined,
    TemplateNotFound,
    TemplateSyntaxError,
    Undefined,
    nodes,
)
from jinja2 import UndefinedError as Jinja2UndefinedError

from conductor.config.loader import check_oci_template_routes, resolve_env_vars
from conductor.exceptions import ConfigurationError, TemplateError
from conductor.file_string import FileString

if TYPE_CHECKING:
    from collections.abc import Callable

    from conductor.bundle.oci_source import OciWorkflowFiles


class _DictSafeEnvironment(Environment):
    """Jinja2 Environment that prefers dict key lookup over attribute access.

    The default Jinja2 ``getattr`` tries Python ``getattr()`` first, then
    ``__getitem__``.  This means ``some_dict.items`` resolves to the
    ``dict.items`` **method** rather than ``some_dict["items"]``, which
    breaks templates like ``{{ agent.output.items | length }}``.

    This subclass reverses the priority for ``dict`` objects so that key
    lookup is attempted first — matching the intuitive expectation for
    YAML-authored workflow templates.
    """

    def getattr(self, obj: Any, attribute: str) -> Any:  # noqa: ANN401
        """Get *attribute* from *obj*, preferring dict keys for dicts."""
        if isinstance(obj, dict):
            try:
                return obj[attribute]
            except KeyError:
                pass
        # Fall back to the default resolution (getattr → getitem → undefined)
        return super().getattr(obj, attribute)


class _EnvResolvingFileSystemLoader(FileSystemLoader):
    """FileSystemLoader that resolves ``${VAR}`` env placeholders in partials.

    The config loader resolves environment variables in the *root* ``!file``
    prompt at YAML load time, but Jinja loads ``{% include %}`` /
    ``{% import %}`` / ``{% extends %}`` targets itself at render time — long
    after config loading finished.  Without this hook, ``${VAR}`` text inside
    a partial would reach the model literally, and an unset required variable
    would silently pass through instead of raising the usual configuration
    error.

    Each partial source is therefore run through the same
    :func:`~conductor.config.loader.resolve_env_vars` resolver used by the
    config loader before Jinja compiles it, so partials behave identically
    to the root prompt file.
    """

    def get_source(self, environment: Environment, template: str) -> tuple[str, str, Any]:
        """Load *template* and resolve env vars in its source before compile."""
        source, filename, uptodate = super().get_source(environment, template)
        return resolve_env_vars(source), filename, uptodate


class _OciFileSystemLoader(_EnvResolvingFileSystemLoader):
    """Keep the ordinary fixed search root, restricted to declared template files."""

    def __init__(self, path: Path, files: OciWorkflowFiles) -> None:
        super().__init__(str(path))
        self.path = path
        self.files = files

    def get_source(self, environment: Environment, template: str) -> tuple[str, str, Any]:
        from jinja2.loaders import split_template_path

        logical = self.files.owner(self.path.joinpath(*split_template_path(template)))
        path = self.files.declared.plain_template(logical, search_root=self.files.owner(self.path))
        if path is None:
            raise TemplateNotFound(template)
        raw = path.read_text(encoding="utf-8")
        effective = resolve_env_vars(raw)
        check_oci_template_routes(raw, effective, path)
        return effective, str(path), None


class TemplateRenderer:
    """Jinja2-based template renderer for prompts and expressions.

    Uses StrictUndefined to fail fast on missing variables and provides
    custom filters for common operations like JSON serialization.

    Example:
        >>> renderer = TemplateRenderer()
        >>> renderer.render("Hello {{ name }}!", {"name": "World"})
        'Hello World!'
        >>> renderer.render("Data: {{ items | json }}", {"items": ["a", "b"]})
        'Data: [\\n  "a",\\n  "b"\\n]'
    """

    def __init__(self, *, oci_files: OciWorkflowFiles | None = None) -> None:
        """Initialize the template renderer with Jinja2 environment."""
        self._oci_files = oci_files
        self.env = _DictSafeEnvironment(
            loader=BaseLoader(),
            undefined=StrictUndefined,  # Fail fast on missing variables
            autoescape=False,  # No HTML escaping for prompts
            keep_trailing_newline=True,
        )

        # Register custom filters
        self._register_filters(self.env)

    def _register_filters(self, env: Environment) -> None:
        """Register custom filters on the Jinja2 environment."""
        env.filters["json"] = self._json_filter
        env.filters["default"] = self._default_filter
        env.filters["fromjson"] = self._fromjson_filter

    @staticmethod
    def _json_filter(value: Any, indent: int = 2) -> str:
        """Serialize value to formatted JSON string.

        Args:
            value: Any JSON-serializable value.
            indent: Number of spaces for indentation.

        Returns:
            Formatted JSON string.
        """
        return json.dumps(value, indent=indent, default=str)

    @staticmethod
    def _fromjson_filter(value: Any) -> Any:  # noqa: ANN401
        """Parse a JSON string into native data.

        Inverse of the ``json`` filter: MCP step results and other JSON text
        payloads (e.g. ``output.content[0].text``) can be parsed in templates
        to build arguments for downstream steps.

        Args:
            value: JSON string to parse.

        Returns:
            The parsed JSON value (dict, list, str, int, float, bool, None).

        Raises:
            TemplateError: If the value is not a string or holds invalid JSON.
        """
        if not isinstance(value, str):
            raise TemplateError(
                f"fromjson filter expects a JSON string, got {type(value).__name__}",
                suggestion="Apply fromjson to a text field such as output.content[0].text",
            )
        try:
            return json.loads(value)
        except json.JSONDecodeError as e:
            raise TemplateError(
                f"fromjson filter received invalid JSON: {e}",
                suggestion="Check that the source field holds a JSON document",
            ) from e

    @staticmethod
    def _default_filter(value: Any, default: Any = "", boolean: bool = False) -> Any:
        """Return default if value is None or undefined.

        Args:
            value: The value to check.
            default: Value returned for None, Undefined, or for any falsey value
                when boolean=True.
            boolean: If True, return default for any falsey value.

        Returns:
            The value if not None/Undefined (or not falsey if boolean=True),
            otherwise the default.
        """
        if isinstance(value, Undefined):
            return default
        if boolean and not value:
            return default
        if value is None:
            return default
        return value

    @staticmethod
    def _capture_single_output(env: Environment, template: str) -> nodes.Template:
        parsed = env.parse(template)
        # Assignments, macro definitions and whitespace do not count as outer output.
        writers = [
            (node, index)
            for node in parsed.body
            if not isinstance(node, (nodes.Assign, nodes.AssignBlock, nodes.Macro))
            for index, part in enumerate(node.nodes if isinstance(node, nodes.Output) else [node])
            if not (isinstance(part, nodes.TemplateData) and part.data.isspace())
        ]
        if len(writers) == 1:
            output, index = writers[0]
            if isinstance(output, nodes.Output) and not isinstance(
                expr := output.nodes[index], nodes.TemplateData
            ):
                output.nodes[index] = nodes.Call(
                    nodes.EnvironmentAttribute("capture_output"),
                    [expr],
                    [],
                    None,
                    None,
                    lineno=expr.lineno,
                )
        return parsed

    def render(
        self,
        template: str,
        context: dict[str, Any],
        *,
        capture_output: Callable[[Any], Any] | None = None,
    ) -> str:
        """Render a template string with the given context.

        Args:
            template: Jinja2 template string.
            context: Variables available in the template.
            capture_output: Optional hook for a single outer expression in an inline template.

        Returns:
            Rendered string.

        Raises:
            TemplateError: If rendering fails due to missing variables or syntax errors.
        """
        loader = None
        is_file_backed = False
        if (
            self._oci_files is None
            and isinstance(template, FileString)
            and not template.source_path.is_file()
        ):
            raise TemplateError(
                f"File-backed prompt source is no longer available: "
                f"'{template.source_path}' (loaded via !file).",
                suggestion="Restore the prompt file or fix the !file reference — "
                "relative Jinja includes/imports/extends resolve against "
                "that file's directory.",
                template_string=template,
            )
        try:
            if isinstance(template, FileString):
                is_file_backed = True
                loader = (
                    _OciFileSystemLoader(template.source_path.parent, self._oci_files)
                    if self._oci_files is not None
                    else _EnvResolvingFileSystemLoader(str(template.source_path.parent))
                )
                env = _DictSafeEnvironment(
                    loader=loader,
                    undefined=StrictUndefined,
                    autoescape=False,
                    keep_trailing_newline=True,
                )
                self._register_filters(env)
                if self._oci_files is not None:
                    logical = self._oci_files.owner(template.source_path)
                    path, _ = self._oci_files.declared.file(logical)
                    check_oci_template_routes(path.read_text(encoding="utf-8"), template, path)
                code = env.compile(str(template), filename=str(template.source_path))
                tmpl = env.template_class.from_code(env, code, env.globals)
            elif capture_output is not None:
                env = self.env.overlay()
                env.extend(capture_output=capture_output)
                tmpl = env.from_string(self._capture_single_output(env, template))
            else:
                tmpl = self.env.from_string(template)
            return tmpl.render(**context)
        except ConfigurationError:
            # Env var resolution failed inside a Jinja partial (e.g. an unset
            # required ``${VAR}``) — keep the normal configuration error and
            # its suggestion instead of downgrading it to a template error.
            raise
        except TemplateNotFound as e:
            if is_file_backed and loader is not None:
                search_paths = ", ".join(str(p) for p in loader.searchpath)
                raise TemplateError(
                    f"Template not found: '{e.name}'. Searched in: {search_paths}",
                    suggestion="Check that the template file exists in the search path",
                    template_string=template,
                ) from e
            else:
                raise TemplateError(
                    "Template rendering failed: loader-dependent Jinja constructs "
                    "({% include %}, {% import %}, {% extends %}) require a file-backed prompt "
                    "via prompt: !file ...",
                    suggestion="Convert the prompt to a file-backed reference using prompt: !file",
                    template_string=template,
                ) from e
        except Jinja2UndefinedError as e:
            error_msg = str(e)
            variable_name = self._extract_variable_name(error_msg)
            if variable_name is not None:
                suggestion = f"Ensure variable '{variable_name}' is defined in the context"
            elif " has no attribute " in error_msg or " has no element " in error_msg:
                suggestion = (
                    "Check that the referenced key, attribute, or index exists in the output"
                )
            else:
                suggestion = "Check the template expression and available context values"
            raise TemplateError(
                f"Undefined variable in template: {e}",
                suggestion=suggestion,
                template_string=template,
                undefined_variable=variable_name,
            ) from e
        except TemplateSyntaxError as e:
            raise TemplateError(
                f"Template syntax error: {e}",
                suggestion="Check template syntax for Jinja2 compatibility",
                template_string=template,
            ) from e
        except TemplateError as e:
            # A filter raised a TemplateError carrying its own specific
            # suggestion (e.g. ``fromjson`` on non-string input or invalid
            # JSON) — preserve that contract instead of burying it under the
            # generic wrapper below. Attach the rendered template for context
            # when the filter had none.
            if e.template_string is None:
                e.template_string = template
            raise
        except Exception as e:
            raise TemplateError(
                f"Template rendering failed: {e}",
                suggestion="Check template and context for errors",
                template_string=template,
            ) from e

    def evaluate_condition(self, expression: str, context: dict[str, Any]) -> bool:
        """Evaluate a template expression as a boolean condition.

        Args:
            expression: Jinja2 expression (e.g., "{{ output.approved }}").
            context: Variables available for evaluation.

        Returns:
            Boolean result of the expression.

        Raises:
            TemplateError: If expression evaluation fails.
        """
        result = self.render(expression, context)
        # Handle string representations of booleans
        result_lower = result.lower().strip()
        if result_lower in ("true", "1", "yes"):
            return True
        if result_lower in ("false", "0", "0.0", "-0.0", "no", ""):
            return False
        # A null value renders as "None". Match the exact spelling so that
        # ordinary text such as "none" stays truthy.
        return result.strip() != "None"

    @staticmethod
    def _extract_variable_name(error_msg: str) -> str | None:
        """Extract variable name from Jinja2 undefined error message.

        Args:
            error_msg: The error message from Jinja2.

        Returns:
            The variable name, or None if the message is not a missing root variable.
        """
        match = re.fullmatch(r"'([^']+)' is undefined", error_msg)
        return match.group(1) if match else None
