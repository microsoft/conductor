"""Resolve ``plugins:`` entries to on-disk plugins and their components.

An entry is either an **installed plugin name** or a **filesystem path**,
classified syntactically by
:func:`~conductor.skills.registry.is_path_entry` — the same rule
``skills:`` uses, so a bare name is never shadowed by a same-named local
directory and classification never depends on what happens to exist.

Resolving a name reads the same installed-plugin roots that skill
discovery used to scan, but the two are opposites and the distinction is
the point of issue #378. Discovery is *ambient*: whatever is installed
enters the run, and a missing plugin is silently less capability.
Resolution is *named*: the author wrote it down, nothing enters unasked,
and a missing plugin is a hard error at ``conductor validate``.

Each resolved plugin is split into the components Conductor can register
individually — skills, subagents, MCP servers — so the per-component
tri-state on ``plugins:`` means something. See :mod:`conductor.plugins`
for why handing the SDK a plugin root instead would not.
"""

from __future__ import annotations

import logging
import stat
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from conductor.filesystem import is_dir_strict, stat_or_none
from conductor.plugins.agents import PluginAgent, is_agent_candidate, read_plugin_agents
from conductor.plugins.copilot_settings import COPILOT_SETTINGS_RELATIVE, read_copilot_marketplaces
from conductor.plugins.errors import (
    PluginManifestError,
    PluginNotFoundError,
    PluginSourceError,
    PluginSourceUnavailableError,
)
from conductor.plugins.manifest import (
    PLUGIN_AGENTS_DIR,
    PLUGIN_DROPPED_DIRS,
    PLUGIN_MANIFESTS,
    PLUGIN_SKILLS_DIR,
    PluginFlavor,
    PluginManifest,
    find_manifest,
    manifest_flavor,
    read_plugin_manifest,
)
from conductor.plugins.marketplace import Marketplace, read_marketplace
from conductor.skills.registry import (
    ResolvedSkill,
    WarningSink,
    expand_skills_root,
    is_path_entry,
    normalize_entry_path,
)

logger = logging.getLogger(__name__)

# Home-relative glob patterns matching an installed plugin root. The
# ``*`` is the marketplace directory — plugins live at
# ``<marketplace>/<plugin>/``, so globbing one level fewer finds nothing.
#
# Both CLIs' locations are searched, for the same reason discovery unions
# them: a workflow must resolve the same plugin whichever provider each
# of its agents happens to use, or one run would see two different sets.
_INSTALLED_PLUGIN_GLOBS: tuple[str, ...] = (
    ".copilot/installed-plugins/*/{name}",
    ".claude/plugins/*/{name}",
)


class PluginEntry(Protocol):
    """The shape :func:`resolve_plugins` needs from a ``plugins:`` entry.

    A structural type rather than a hard dependency on
    :class:`~conductor.config.schema.PluginDef`, so this package stays
    below the config layer — but a *typed* one rather than ``Any``.
    ``getattr(entry, "name", entry)`` looked equivalent and was not:
    :class:`pathlib.Path` has a ``.name`` attribute, so passing one
    silently reduced a path entry to its basename and reclassified it as
    an installed-plugin name, resolving a different plugin on disk
    without a word. A ``Path`` fails this protocol instead.
    """

    name: str
    skills: bool
    agents: bool
    mcp: bool


@dataclass(frozen=True)
class ResolvedPlugin:
    """A plugin resolved from one ``plugins:`` entry, split by component."""

    name: str
    """Plugin name as declared in its manifest."""

    root: Path
    """Absolute path to the plugin root."""

    source: str
    """The ``plugins:`` entry verbatim, so messages can name what the
    author actually wrote rather than a path they never typed."""

    skills: tuple[ResolvedSkill, ...] = ()
    """Skills the plugin ships, already expanded and frontmatter-checked.

    Empty when the plugin ships none, or when the entry disabled them.
    These join the same ``skill_directories`` channel that ``skills:``
    entries use, so a plugin skill and a declared skill are indistinguishable
    downstream.
    """

    agents: tuple[PluginAgent, ...] = ()
    """Subagents the plugin ships, empty when none or when disabled."""

    mcp_servers: dict[str, Any] = field(default_factory=dict)
    """MCP servers the plugin declares, empty when none or when disabled.

    Keyed by the plugin's own server names — see
    :attr:`~conductor.plugins.manifest.PluginManifest.mcp_servers` for
    why they are not rewritten.
    """

    mcp_source: Path | None = None
    """Manifest-selected MCP file, retained only when MCP is enabled."""

    dropped: tuple[str, ...] = ()
    """Component directories present in the plugin that Conductor does
    not load — ``hooks`` and ``commands``.

    Reported rather than ignored. Hooks are arbitrary shell run on tool
    events, neither SDK exposes a per-hook filter, and nothing in
    Conductor's model corresponds to them; dropping them silently would
    reproduce, for the most dangerous component, exactly the invisible
    divergence this feature exists to remove.
    """

    disabled: tuple[str, ...] = ()
    """Components the plugin ships that the entry switched off, for
    reporting at ``conductor validate`` time."""

    def __post_init__(self) -> None:
        """Enforce that ``root`` is absolute.

        Without this the invariant held only by accident, via
        :class:`~conductor.skills.registry.ResolvedSkill`'s own check —
        so a relative plugin root surfaced as a *skill* error in a class
        the plugin layer's callers are not required to catch, and with
        ``skills: false`` produced no error at all.

        Raises:
            PluginManifestError: If ``root`` is not absolute.
        """
        if not self.root.is_absolute():
            raise PluginManifestError(f"ResolvedPlugin.root must be absolute, got {self.root!s}")


def _installed_roots(name: str, home: Path) -> list[Path]:
    """Find installed plugin roots matching ``name``.

    Args:
        name: Bare plugin name as written in ``plugins:``.
        home: Home directory to resolve the globs against.

    Returns:
        Every matching directory that holds a recognised plugin manifest,
        sorted and deduplicated. A match without a manifest is not a
        plugin and is skipped.
    """
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in _INSTALLED_PLUGIN_GLOBS:
        try:
            matches = sorted(home.glob(pattern.format(name=name)))
        except OSError as exc:
            logger.debug("Plugin glob %r under %s failed: %s", pattern, home, exc)
            continue
        for match in matches:
            try:
                if not match.is_dir() or find_manifest(match) is None:
                    continue
            except OSError:
                continue
            if match not in seen:
                seen.add(match)
                found.append(match)
    return found


def _search_locations(home: Path) -> str:
    """Human-readable list of where a bare name is looked for."""
    return ", ".join(
        str(home / pattern.format(name="<name>")) for pattern in _INSTALLED_PLUGIN_GLOBS
    )


def _installed_marketplace_root(marketplace: str, plugin: str, home: Path) -> Path | None:
    """Find an installed plugin under a *named* marketplace.

    The globs in :data:`_INSTALLED_PLUGIN_GLOBS` put the marketplace in
    the ``*`` position, so naming it is just substituting that segment.
    This is what lets ``prs@jason-tools`` resolve against a CLI-installed
    marketplace with no ``plugin_sources`` entry at all — the same
    reference works whether the source was declared or installed.
    """
    for pattern in _INSTALLED_PLUGIN_GLOBS:
        candidate = home / pattern.format(name=plugin).replace("*", marketplace, 1)
        try:
            if candidate.is_dir() and find_manifest(candidate) is not None:
                return candidate
        except OSError:
            continue
    return None


def _installed_marketplace_names(home: Path) -> list[str]:
    """List marketplaces installed on this machine, for error messages."""
    names: set[str] = set()
    for pattern in _INSTALLED_PLUGIN_GLOBS:
        # Trim the trailing "/{name}" so the glob lands on the marketplace.
        root_pattern = pattern.rsplit("/", 1)[0]
        try:
            for match in home.glob(root_pattern):
                if match.is_dir():
                    names.add(match.name)
        except OSError:
            continue
    return sorted(names)


def _copilot_settings_marketplace_root(
    marketplace: str, plugin: str, home: Path, flavor: PluginFlavor | None
) -> tuple[Path | None, str | None]:
    """Resolve a plugin against a marketplace registered in Copilot's own settings.

    Scoped to ``flavor == "copilot"`` only: ``~/.copilot/settings.json``
    is the Copilot CLI's own registry, and applying it to a Claude-flavored
    agent would resolve a marketplace the Claude CLI was never told about.

    Returns:
        A ``(root, failure_reason)`` pair. ``root`` is ``None`` and
        ``failure_reason`` is also ``None`` when the marketplace is simply
        not registered here — a later fallback (or the final "neither
        declared nor installed" error) fires unremarked, since nothing was
        found where nothing was expected. When the marketplace *is*
        registered but its checkout is broken — an unreadable or unusable
        catalog, or one that does not ship ``plugin`` — ``root`` stays
        ``None`` but ``failure_reason`` names the settings file, the
        registered directory, and the underlying error, so a caller can
        raise that instead of the misleading "neither declared nor
        installed" message a genuinely broken *registered* marketplace
        would otherwise get.
    """
    if flavor != "copilot":
        return None, None
    directory = read_copilot_marketplaces(home).get(marketplace)
    if directory is None:
        return None, None
    settings_path = home / COPILOT_SETTINGS_RELATIVE
    try:
        resolved = read_marketplace(directory, name=marketplace)
        return resolved.resolve(plugin, flavor=flavor), None
    except PluginNotFoundError as exc:
        return None, (
            f"Marketplace {marketplace!r} is registered in {settings_path} at {directory}: {exc}"
        )
    except (PluginSourceError, PluginManifestError, OSError) as exc:
        return None, (
            f"Marketplace {marketplace!r} is registered in {settings_path} at "
            f"{directory}, but its catalog could not be read: {exc}"
        )


def _resolve_marketplace_entry(
    entry: str,
    plugin: str,
    marketplace: str,
    home: Path,
    marketplaces: Mapping[str, Marketplace] | None,
    declared: Collection[str] | None = None,
    on_warning: WarningSink | None = None,
    *,
    flavor: PluginFlavor | None = None,
) -> Path:
    """Resolve a ``plugin@marketplace`` entry to one plugin root.

    Declared sources are consulted first, then the installed
    marketplaces, then — for ``flavor == "copilot"`` only — a marketplace
    registered in ``~/.copilot/settings.json``. All three populate one
    table on purpose: a reference means the same thing regardless of how
    the marketplace got there, so declaring a source in the YAML removes
    a machine dependency rather than adding a second code path.

    The settings.json fallback is deliberately last: it can only turn a
    hard "no such marketplace" error into a resolution, never change an
    answer a declared source or an installed root already gave — so it
    cannot make an existing workflow resolve differently, only make a
    previously-failing one succeed the way the Copilot CLI itself already
    does.

    Args:
        entry: The entry verbatim, for messages.
        plugin: Left half of the reference.
        marketplace: Right half of the reference.
        home: Home directory installed marketplaces resolve against.
        marketplaces: Successfully resolved marketplaces.
        declared: Names present in ``runtime.plugin_sources``, whether or
            not they resolved. Distinguishes "you never declared this"
            from "you declared it and it is not on disk yet" — two
            different mistakes with two different remedies, which one
            message cannot cover.
        on_warning: Sink for the shadowing notice. A declared source
            silently replacing an installed marketplace of the same name
            is exactly the invisible divergence this feature exists to
            remove: the two may ship different subagents or a different
            MCP server, and the agent's capabilities would change with
            nothing said. Also carries the machine-dependence advisory
            when resolution falls all the way back to settings.json.
        flavor: Which build to prefer when the marketplace carries more
            than one, and the gate on the settings.json fallback.

    Raises:
        PluginNotFoundError: If the marketplace is neither declared,
            installed, nor settings-registered, is declared but
            unresolved, or ships no such plugin.
    """
    resolved = (marketplaces or {}).get(marketplace)
    if resolved is not None:
        _settings_shadow_root, _settings_shadow_reason = _copilot_settings_marketplace_root(
            marketplace, plugin, home, flavor
        )
        if on_warning is not None and (
            _installed_marketplace_root(marketplace, plugin, home) is not None
            or _settings_shadow_root is not None
        ):
            on_warning(
                f"marketplace {marketplace!r} is declared in 'runtime.plugin_sources' "
                f"and is also installed on this machine; the declared source "
                f"({resolved.root}) wins. Remove the source to use the installed one."
            )
        return resolved.resolve(plugin, flavor=flavor, on_warning=on_warning)

    root = _installed_marketplace_root(marketplace, plugin, home)
    if root is not None:
        return root

    if declared is not None and marketplace in declared:
        raise PluginSourceUnavailableError(
            f"Plugin entry {entry!r} names marketplace {marketplace!r}, which is "
            "declared in 'runtime.plugin_sources' but has not been acquired on this "
            "machine. Run 'conductor plugin fetch' to acquire it ('conductor run' "
            "acquires it automatically)."
        )

    settings_root, settings_failure = _copilot_settings_marketplace_root(
        marketplace, plugin, home, flavor
    )
    if settings_root is not None:
        if on_warning is not None:
            on_warning(
                f"marketplace {marketplace!r} was resolved from this machine's "
                "'~/.copilot/settings.json' rather than a declared "
                "'runtime.plugin_sources' entry, so this workflow only resolves it "
                "the same way on a machine with the same Copilot configuration. "
                f"Declare a source for {marketplace!r} in 'runtime.plugin_sources' "
                "for a standalone workflow."
            )
        return settings_root

    if settings_failure is not None:
        # The marketplace *is* registered in Copilot's own settings, but
        # its checkout could not be read — a different, more specific
        # problem than "neither declared nor installed", which would
        # otherwise be self-contradictory (this marketplace also appears
        # in the "Known marketplaces" list below).
        raise PluginNotFoundError(settings_failure)

    installed = _installed_marketplace_names(home)
    settings_names = read_copilot_marketplaces(home) if flavor == "copilot" else {}
    known = sorted(
        set(marketplaces or {}) | set(declared or ()) | set(installed) | set(settings_names)
    )
    listed = ", ".join(known) if known else "none"
    raise PluginNotFoundError(
        f"Plugin entry {entry!r} names marketplace {marketplace!r}, which is neither "
        f"declared in 'runtime.plugin_sources' nor installed. Known marketplaces: "
        f"{listed}. Declare it with a source, or install it with your agent CLI."
    )


def _resolve_name_entry(
    entry: str,
    home: Path,
    *,
    flavor: PluginFlavor | None = None,
    on_warning: WarningSink | None = None,
) -> Path:
    """Resolve a bare plugin name to exactly one installed root.

    Args:
        entry: The plugin name as written.
        home: Home directory installed names resolve against.
        flavor: Breaks a tie between installed candidates, but only when
            every candidate shares one marketplace directory name (issue
            #497, Q3) — the confirmed real case is a marketplace directory
            holding a build for each CLI (e.g. a Copilot build symlinked
            into a ``~/.claude/plugins/`` tree alongside a genuine Claude
            build under the Copilot tree). Two *different* marketplaces
            shipping a same-named plugin stay ambiguous regardless of
            ``flavor``: that is a genuinely different plugin per
            marketplace, and picking one by flavor would be exactly the
            silent per-machine drift this feature exists to prevent.

            Determined via :func:`~conductor.plugins.manifest.find_manifest`
            / :func:`~conductor.plugins.manifest.manifest_flavor` — which
            only need a candidate's manifest *location*, not its
            contents — rather than the full :func:`read_plugin_manifest`
            parse (which also validates ``name`` and loads every declared
            MCP server). A candidate with a corrupt manifest still has a
            perfectly knowable flavor from where it sits on disk; failing
            to parse it here previously dropped it from consideration
            silently, which could pick the *other* candidate even when
            the corrupt one was the actual flavor match — a genuinely
            broken manifest still surfaces, just later, when the chosen
            root's manifest is read for real.
        on_warning: Accepted for interface parity with the other
            ``_resolve_*_entry`` helpers; unused here, since a flavor
            mismatch now raises rather than warning and falling back to
            an arbitrary candidate (see Raises).

    Raises:
        PluginNotFoundError: If no installed plugin has that name, if
            more than one does and either no ``flavor`` was given or the
            candidates span more than one marketplace name, or if
            ``flavor`` was given but none of the candidates under one
            marketplace name match it. Picking one anyway would reverse
            the same ambiguity refusal this module already applies across
            different marketplaces.
    """
    roots = _installed_roots(entry, home)
    if not roots:
        raise PluginNotFoundError(
            f"Plugin {entry!r} is not installed. Looked in {_search_locations(home)}. "
            "Install it with your agent CLI, declare a source for it in "
            "'runtime.plugin_sources' and reference it as 'plugin@marketplace', or "
            "point at it with a path (e.g. './tools/my-plugin')."
        )
    if len(roots) > 1:
        marketplace_labels = {root.parent.name for root in roots}
        if flavor is not None and len(marketplace_labels) == 1:
            for root in roots:
                manifest_path = find_manifest(root, prefer=flavor)
                if manifest_path is None:
                    continue
                if manifest_flavor(manifest_path, root) == flavor:
                    return root
            listed = ", ".join(str(root) for root in roots)
            qualified = next(iter(marketplace_labels))
            raise PluginNotFoundError(
                f"Plugin {entry!r} has {len(roots)} builds under marketplace "
                f"{qualified!r}, none matching this agent's {flavor!r} flavor: "
                f"{listed}. Qualify it with the marketplace ({entry}@{qualified}), "
                "or reference the one you want by path."
            )

        listed = ", ".join(str(root) for root in roots)
        marketplaces = sorted(marketplace_labels)
        qualified = ", ".join(f"{entry}@{name}" for name in marketplaces)
        raise PluginNotFoundError(
            f"Plugin {entry!r} is ambiguous — {len(roots)} installed plugins share "
            f"that name: {listed}. Qualify it with the marketplace ({qualified}), or "
            f"reference the one you want by path."
        )
    return roots[0]


def _resolve_path_entry(entry: str, base_dir: Path | None) -> Path:
    """Resolve a path entry to a plugin root.

    Relative paths resolve against the workflow file's directory,
    mirroring ``skills:`` and ``working_dir`` — the anchoring rule itself
    is :func:`~conductor.skills.registry.normalize_entry_path`, shared
    with ``skills:``.

    Raises:
        PluginNotFoundError: If the path does not exist, is not a
            directory, or cannot be read.
        PluginManifestError: If it exists but holds no plugin manifest.
    """
    resolved = normalize_entry_path(entry, base_dir)

    try:
        # One strict stat answers both "exists?" and "is a directory?" —
        # Python 3.14's pathlib exists()/is_dir() swallow PermissionError
        # and would misreport an unreadable entry as missing (issue #540).
        info = stat_or_none(resolved)
        if info is None:
            raise PluginNotFoundError(
                f"Plugin path {entry!r} resolved to {resolved!s}, which does not "
                "exist. Relative plugin paths resolve against the workflow file's "
                "directory."
            )
        if not stat.S_ISDIR(info.st_mode):
            raise PluginNotFoundError(
                f"Plugin path {entry!r} resolved to {resolved!s}, which is not a "
                "directory. Point it at a plugin root."
            )
    except OSError as exc:
        raise PluginNotFoundError(
            f"Plugin path {entry!r} resolved to {resolved!s}, which could not be read: {exc}"
        ) from exc

    if find_manifest(resolved) is None:
        conventions = ", ".join(str(candidate) for candidate in PLUGIN_MANIFESTS)
        raise PluginManifestError(
            f"Plugin path {entry!r} resolved to {resolved!s}, which is not a plugin: "
            f"it contains none of {conventions}."
        )
    return resolved


def _plugin_skills(root: Path, source: str, on_warning: WarningSink | None) -> list[ResolvedSkill]:
    """Expand a plugin's ``skills/`` directory.

    Reuses :func:`~conductor.skills.registry.expand_skills_root` so a
    plugin skill and a path-declared skill are judged by identical rules.
    Each is frontmatter-checked here rather than only at validate time,
    because ``conductor run`` never calls the static validator and both
    downstream CLIs skip an unparseable skill in silence.

    Raises:
        PluginManifestError: If ``skills/`` cannot be listed.
        SkillManifestError: If a skill's ``SKILL.md`` is missing,
            unparseable, or incomplete.
    """
    from conductor.skills.frontmatter import read_skill_frontmatter

    skills_dir = root / PLUGIN_SKILLS_DIR
    try:
        # The strict probe re-raises EACCES on every interpreter — Python
        # 3.14's pathlib is_dir() swallows it, which would silently report
        # an unreadable skills directory as absent (issue #540).
        if not is_dir_strict(skills_dir):
            return []
        children, skipped, unreadable = expand_skills_root(skills_dir)
    except OSError as exc:
        raise PluginManifestError(
            f"Plugin skills directory {skills_dir} could not be read: {exc}"
        ) from exc

    if unreadable:
        raise PluginManifestError(
            f"Plugin skills directory {skills_dir} has "
            f"subdirector{'y' if len(unreadable) == 1 else 'ies'} {unreadable!r} that "
            "could not be read. Fix the permissions, or remove them."
        )
    if skipped and on_warning is not None:
        on_warning(
            f"Plugin {source!r} skipped {len(skipped)} "
            f"subdirector{'y' if len(skipped) == 1 else 'ies'} of {skills_dir} with "
            f"no SKILL.md: {skipped!r}."
        )

    resolved: list[ResolvedSkill] = []
    for directory in children:
        read_skill_frontmatter(directory)
        resolved.append(ResolvedSkill(name=directory.name, directory=directory, source=source))
    return resolved


def _has_agent_definitions(root: Path, flavor: PluginFlavor) -> bool:
    """Whether a plugin ships any agent candidate, without parsing them.

    Uses the same :func:`~conductor.plugins.agents.is_agent_candidate`
    rule :func:`~conductor.plugins.agents.read_plugin_agents` applies, so
    ``agents: false`` reporting a real omission never drifts from what
    ``agents: true`` would actually load. Deliberately does not call
    ``read_plugin_agents`` itself: that raises on a malformed definition,
    which would make ``agents: false`` fail over the very files it opted
    out of.
    """
    agents_dir = root / PLUGIN_AGENTS_DIR
    try:
        if not agents_dir.is_dir():
            return False
        return any(is_agent_candidate(entry.name, flavor) for entry in agents_dir.iterdir())
    except OSError:
        return False


def _dropped_components(root: Path) -> tuple[str, ...]:
    """Which unsupported component directories the plugin ships."""
    present: list[str] = []
    for name in PLUGIN_DROPPED_DIRS:
        try:
            if (root / name).is_dir():
                present.append(name)
        except OSError:
            continue
    return tuple(present)


def _resolve_entry_root(
    entry: str,
    *,
    base_dir: Path | None,
    home: Path,
    marketplaces: Mapping[str, Marketplace] | None,
    declared_sources: Collection[str] | None = None,
    on_warning: WarningSink | None = None,
    flavor: PluginFlavor | None = None,
) -> Path:
    """Classify a ``plugins:`` entry and resolve it to a plugin root.

    Three forms, checked in this order:

    1. a **path** — ``./tools/my-plugin``;
    2. a **``plugin@marketplace``** reference — ``prs@acme``;
    3. a bare **installed plugin name** — ``prs``.

    The path check comes first and is the same syntactic
    :func:`~conductor.skills.registry.is_path_entry` rule ``skills:``
    uses, so a directory whose name happens to contain ``@`` stays a
    path rather than being split into a marketplace reference.

    ``flavor`` only ever affects the latter two forms, and only when a
    genuine choice exists (a dual-build marketplace, or an ambiguous bare
    name sharing one marketplace directory) — a path entry names an exact
    directory and never has a flavor to choose between.
    """
    if is_path_entry(entry):
        return _resolve_path_entry(entry, base_dir)

    plugin, marketplace = _split_marketplace_entry(entry)
    if marketplace is not None:
        return _resolve_marketplace_entry(
            entry,
            plugin,
            marketplace,
            home,
            marketplaces,
            declared_sources,
            on_warning,
            flavor=flavor,
        )
    return _resolve_name_entry(entry, home, flavor=flavor, on_warning=on_warning)


def _split_marketplace_entry(entry: str) -> tuple[str, str | None]:
    """Split a ``plugin@marketplace`` entry, or report there is no ``@``.

    Splits on the last ``@`` so a plugin name containing one keeps it.
    Mirrors ``config.schema._split_marketplace``, which shape-checks the
    same grammar at load time; duplicated rather than imported because
    this package sits below the config layer on purpose.
    """
    if "@" not in entry:
        return entry, None
    plugin, _, marketplace = entry.rpartition("@")
    return plugin.strip(), marketplace.strip()


def resolve_plugin(
    entry: str,
    *,
    want_skills: bool = True,
    want_agents: bool = True,
    want_mcp: bool = True,
    base_dir: Path | None = None,
    home: Path | None = None,
    marketplaces: Mapping[str, Marketplace] | None = None,
    declared_sources: Collection[str] | None = None,
    on_warning: WarningSink | None = None,
    flavor: PluginFlavor | None = None,
    mcp_source_mapper: Callable[[Path, Path], Path] | None = None,
    manifest_reader: Callable[[str, bool], PluginManifest] | None = None,
) -> ResolvedPlugin:
    """Resolve one ``plugins:`` entry to a plugin and its components.

    Args:
        entry: An installed plugin name, a ``plugin@marketplace``
            reference, or a filesystem path.
        want_skills: Whether to load the plugin's ``skills/``.
        want_agents: Whether to load the plugin's ``agents/``.
        want_mcp: Whether to load the plugin's MCP declarations.
        base_dir: Directory a relative path entry resolves against
            (normally the workflow file's directory).
        home: Home directory installed names resolve against. A
            parameter rather than a lookup so tests never read the
            developer's real ``~``.
        marketplaces: Already-resolved marketplaces from
            ``runtime.plugin_sources``, keyed by the name a
            ``plugin@marketplace`` entry references. Consulted before the
            installed roots, so a declared source shadows an installed
            marketplace of the same name.
        declared_sources: Names present in ``runtime.plugin_sources``,
            resolved or not, so a reference to one that has not been
            fetched is told to fetch rather than told it does not exist.
        on_warning: Optional sink for non-fatal diagnostics.
        flavor: The requesting agent's provider's plugin flavor (see
            :attr:`~conductor.providers.capabilities.ProviderCapabilities.plugin_flavor`).
            Breaks a tie only where a genuine choice exists — a
            dual-catalog marketplace, or an ambiguous bare name sharing
            one marketplace directory (issue #497, Q3). It never gates
            whether a plugin can be *read* at all: agent parsing always
            follows the manifest that actually matched
            (:attr:`~conductor.plugins.manifest.PluginManifest.flavor`),
            so an agent handed the "wrong" build still gets every
            subagent that build ships.
        mcp_source_mapper: Per-call mapper for the manifest's typed MCP
            config-file path, applied before its content is read.
        manifest_reader: Exact caller-selected source, bypassing installed resolution.

    Returns:
        The resolved plugin, with disabled components left empty and
        recorded in :attr:`ResolvedPlugin.disabled`.

    Raises:
        PluginNotFoundError: If the entry names nothing resolvable, or is
            ambiguous.
        PluginManifestError: If the plugin is present but unusable.
        SkillManifestError: If one of its skills has broken frontmatter.
    """
    if manifest_reader is not None:
        manifest = manifest_reader(entry, want_mcp)
        root = manifest.root
    else:
        home = Path.home() if home is None else home
        root = _resolve_entry_root(
            entry,
            base_dir=base_dir,
            home=home,
            marketplaces=marketplaces,
            declared_sources=declared_sources,
            on_warning=on_warning,
            flavor=flavor,
        )
        manifest = read_plugin_manifest(root, prefer=flavor, mcp_source_mapper=mcp_source_mapper)

    skills = _plugin_skills(root, entry, on_warning) if want_skills else []
    # The agent file convention comes from the manifest that actually
    # matched, never from ``flavor`` directly — a plugin root can hold
    # only one build, and parsing it under the wrong convention is the
    # whole defect this feature fixes (issue #497).
    agents = (
        read_plugin_agents(root, manifest.name, flavor=manifest.flavor, on_warning=on_warning)
        if want_agents
        else []
    )
    mcp_servers = dict(manifest.mcp_servers) if want_mcp else {}

    # Record what was switched off *and actually present*, so validate
    # reports a real omission rather than every default that happened to
    # be flipped on a plugin that ships nothing of that kind.
    disabled: list[str] = []
    if not want_skills and (root / PLUGIN_SKILLS_DIR).is_dir():
        disabled.append("skills")
    if not want_agents and _has_agent_definitions(root, manifest.flavor):
        disabled.append("agents")
    if not want_mcp and manifest.mcp_servers:
        disabled.append("mcp")

    return ResolvedPlugin(
        name=manifest.name,
        root=root,
        source=entry,
        skills=tuple(skills),
        agents=tuple(agents),
        mcp_servers=mcp_servers,
        mcp_source=manifest.mcp_source if want_mcp else None,
        dropped=_dropped_components(root),
        disabled=tuple(disabled),
    )


def describe_dropped_components(plugin: ResolvedPlugin, *, root_is_registered: bool) -> str | None:
    """Phrase what a plugin ships that Conductor does not load.

    One builder so ``conductor validate`` and ``conductor run`` cannot
    describe the same plugin differently — the paired checks exist
    precisely so the two commands agree, and that is worth nothing if the
    strings drift.

    The wording turns on the *mechanism*, not on which component it is.
    Where a provider can only reach a plugin's skills by registering the
    whole plugin root, that registration carries ``hooks/`` and
    ``commands/`` along with it — so saying "not loaded" would be exactly
    backwards, and most dangerously so for hooks, which are arbitrary
    shell run on tool events.

    Args:
        plugin: The resolved plugin.
        root_is_registered: Whether this provider will register the
            plugin root (true only when the provider has no bare
            skill-directory surface *and* this plugin's skills are on).

    Returns:
        A sentence for the user, or ``None`` when the plugin ships
        nothing Conductor drops.
    """
    if not plugin.dropped:
        return None
    listed = " and ".join(f"{name}/" for name in plugin.dropped)
    if root_is_registered:
        danger = (
            " (hooks are arbitrary shell run on tool events)" if "hooks" in plugin.dropped else ""
        )
        return (
            f"plugin {plugin.source!r} ships {listed}, and reaching its skills on this "
            f"provider requires registering the plugin root — so {listed} are exposed "
            f"to the CLI rather than dropped{danger}. Set 'skills: false' on the plugin "
            f"to avoid registering the root, or run this agent on 'copilot', which "
            f"loads each component individually."
        )
    return (
        f"plugin {plugin.source!r} ships {listed}, which Conductor does not load. "
        f"The plugin behaves differently here than it does in the CLI."
    )


def resolve_plugins(
    entries: Sequence[PluginEntry],
    *,
    base_dir: Path | None = None,
    home: Path | None = None,
    marketplaces: Mapping[str, Marketplace] | None = None,
    declared_sources: Collection[str] | None = None,
    on_warning: WarningSink | None = None,
    flavor: PluginFlavor | None = None,
    mcp_source_mapper: Callable[[Path, Path], Path] | None = None,
    on_selection: Callable[[ResolvedPlugin], None] | None = None,
    manifest_reader: Callable[[str, bool], PluginManifest] | None = None,
    unavailable_inherited: Collection[str] = (),
) -> list[ResolvedPlugin]:
    """Resolve a whole ``plugins:`` list.

    Args:
        entries: :class:`~conductor.config.schema.PluginDef` objects, or
            anything satisfying :class:`PluginEntry`.
        base_dir: Directory relative path entries resolve against.
        home: Home directory installed names resolve against.
        marketplaces: Already-resolved marketplaces from
            ``runtime.plugin_sources``, keyed by the name a
            ``plugin@marketplace`` entry references.
        declared_sources: Names present in ``runtime.plugin_sources``,
            resolved or not.
        on_warning: Optional sink for non-fatal diagnostics.
        flavor: The requesting agent's provider's plugin flavor. See
            :func:`resolve_plugin` for what this does and does not gate.
        mcp_source_mapper: Per-call typed config-file mapper, forwarded unchanged.
        on_selection: Observe each exact authored selection before root deduplication.
            Observations are provisional until the entire call succeeds.
        manifest_reader: Exact caller-selected source, bypassing installed resolution.

    Returns:
        One :class:`ResolvedPlugin` per entry, in order, with duplicate
        roots removed (first occurrence wins).

    Raises:
        PluginError: If an entry cannot be resolved, two entries resolve
            to different plugins claiming one name, or two plugins
            declare the same MCP server name. A server-name clash is
            refused rather than merged because the name determines the
            tool names the model sees, so one plugin's tools would appear
            under the other's configuration.
        SkillManifestError: If one of a plugin's skills has broken
            frontmatter. A :class:`~conductor.skills.errors.SkillError`
            subclass, *not* a :class:`PluginError` — catch both, as
            ``config/validator.py`` does.
    """
    resolved: list[ResolvedPlugin] = []
    by_root: dict[Path, ResolvedPlugin] = {}
    by_name: dict[str, ResolvedPlugin] = {}
    servers: dict[str, ResolvedPlugin] = {}
    skill_names: dict[str, ResolvedPlugin] = {}

    switches: dict[Path, tuple[bool, bool, bool]] = {}
    for entry in entries:
        if unavailable_inherited and "@" in entry.name and not is_path_entry(entry.name):
            marketplace = entry.name.rsplit("@", 1)[1]
            if marketplace in unavailable_inherited:
                raise PluginNotFoundError(
                    f"Plugin {entry.name!r} uses unavailable OCI marketplace {marketplace!r}; "
                    "declare its source in the external workflow."
                )
        wanted = (bool(entry.skills), bool(entry.agents), bool(entry.mcp))
        want_skills, want_agents, want_mcp = wanted
        plugin = resolve_plugin(
            entry.name,
            want_skills=want_skills,
            want_agents=want_agents,
            want_mcp=want_mcp,
            base_dir=base_dir,
            home=home,
            marketplaces=marketplaces,
            declared_sources=declared_sources,
            on_warning=on_warning,
            flavor=flavor,
            mcp_source_mapper=mcp_source_mapper,
            **({"manifest_reader": manifest_reader} if manifest_reader is not None else {}),
        )
        if on_selection is not None:
            on_selection(plugin)
        if plugin.root in by_root:
            # The same plugin reached twice — a name and its equivalent path,
            # or two spellings of one path. Identical switches are a harmless
            # repeat; differing ones have no correct merge, and keeping the
            # first silently would grant a component the second entry
            # declined. ``_validate_plugin_entries`` refuses the same thing
            # by name; this is the by-root half it cannot see.
            if switches[plugin.root] != wanted:
                raise PluginNotFoundError(
                    f"Plugin entries {by_root[plugin.root].source!r} and "
                    f"{entry.name!r} both resolve to {plugin.root}, but enable "
                    f"different components. List the plugin once with the "
                    f"components you want."
                )
            continue
        seen = by_name.get(plugin.name)
        if seen is not None:
            raise PluginNotFoundError(
                f"Plugins {seen.source!r} and {plugin.source!r} both resolve to a "
                f"plugin named {plugin.name!r} ({seen.root} and {plugin.root}). "
                "Plugin names namespace their skills and agents, so one would "
                "silently shadow the other."
            )
        for server in plugin.mcp_servers:
            owner = servers.get(server)
            if owner is not None:
                raise PluginManifestError(
                    f"Plugins {owner.source!r} and {plugin.source!r} both declare an "
                    f"MCP server named {server!r}. The server name prefixes the tool "
                    "names the model sees, so it must be unique. Disable it on one of "
                    "them with 'mcp: false'."
                )
            servers[server] = plugin
        for skill in plugin.skills:
            claimant = skill_names.get(skill.name)
            if claimant is not None:
                # Skills reach the provider as one flat, name-keyed list, so
                # one of these would be dropped. Refusing matches
                # ``resolve_skills``, which errors when two directories claim
                # one skill name for exactly the same reason.
                raise PluginManifestError(
                    f"Plugins {claimant.source!r} and {plugin.source!r} both ship a "
                    f"skill named {skill.name!r}. Skill names are resolved without the "
                    "plugin prefix, so one would silently shadow the other. Disable it "
                    "on one of them with 'skills: false'."
                )
            skill_names[skill.name] = plugin
        by_root[plugin.root] = plugin
        switches[plugin.root] = wanted
        by_name[plugin.name] = plugin
        resolved.append(plugin)

    return resolved


__all__ = [
    "PluginEntry",
    "ResolvedPlugin",
    "describe_dropped_components",
    "resolve_plugin",
    "resolve_plugins",
]
