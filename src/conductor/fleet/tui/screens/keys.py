"""The grouped key list (``?``) for the Fleet Manager TUI (issue #684).

The Runs footer advertises only the keys a reader reaches for constantly;
everything else is still bound, and this modal is where it is listed. The
list is *generated* from the declarations the caller passes in -- the same
``BINDINGS`` Textual dispatches from -- so a new binding appears here without
a second, hand-maintained copy that could drift from the real one.

Generated from the declarations rather than ``Screen.active_bindings``
because the latter omits exactly what this list exists for: actions that
are unavailable right now (``check_action`` returned ``False``) never reach
it. And from the original declarations rather than the bindings Textual
builds from them, because ``Binding.make_bindings`` rebuilds every
declaration as a plain :class:`~textual.binding.Binding` and drops subclass
fields such as :attr:`KeyBinding.help_group`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

__all__ = ["HELP_GROUPS", "KeyBinding", "KeyEntry", "KeysScreen", "build_key_entries"]

#: The groups the key list renders, in order. ``Row`` keys act on the
#: highlighted run, ``Fleet`` keys command the whole fleet or open another
#: screen about it, and ``View`` keys change what this screen shows or
#: operate the app itself.
HELP_GROUPS: tuple[str, ...] = ("Row", "Fleet", "View")

#: Where an untagged declaration (a plain tuple or ``Binding``) is listed.
_DEFAULT_GROUP = "View"

#: Width of the key column: wide enough for ``ctrl+p`` and ``enter``.
_KEY_COLUMN_WIDTH = 7


@dataclass(frozen=True)
class KeyBinding(Binding):
    """A :class:`~textual.binding.Binding` carrying key-list metadata.

    Deliberately *not* :attr:`Binding.group`: Textual's ``Footer`` renders a
    native group by dropping every member's description, which would collapse
    the Runs footer to bare keys (see ``widgets.BlockFooter``). The full
    description lives in the existing :attr:`Binding.tooltip` field, which
    Textual does carry through, so the footer's hover text and this list say
    the same thing.
    """

    help_group: str = _DEFAULT_GROUP
    """Which of :data:`HELP_GROUPS` lists this key."""

    availability: str = ""
    """When the key is offered, for keys that are not always available."""


@dataclass
class KeyEntry:
    """One row of the key list: every declaration bound to one key."""

    key: str
    group: str
    labels: list[str] = field(default_factory=list)
    """Short (footer) descriptions, one per declaration."""
    details: list[tuple[str, str]] = field(default_factory=list)
    """``(full description, availability)`` pairs, one per declaration."""
    actions: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        """The merged short label, e.g. ``Hide/unhide`` for two ``x`` bindings."""
        if not self.labels:
            return ""
        first, *rest = self.labels
        return "/".join([first, *(label[:1].lower() + label[1:] for label in rest)])


def _as_binding(declaration: BindingType) -> Binding:
    if isinstance(declaration, Binding):
        return declaration
    key, action, *rest = declaration
    return Binding(key, action, rest[0] if rest else "")


def build_key_entries(bindings: Sequence[BindingType]) -> list[KeyEntry]:
    """Group ``bindings`` into key-list entries, in :data:`HELP_GROUPS` order.

    Every declaration is listed regardless of ``show`` -- the footer's
    concern, not this list's. Declarations sharing a key (the Runs screen's
    two mutually exclusive ``x`` bindings) merge into one entry that keeps
    each meaning, rather than the second silently replacing the first.
    Within a group, entries keep declaration order.
    """
    entries: dict[str, KeyEntry] = {}
    for declaration in bindings:
        binding = _as_binding(declaration)
        group = binding.help_group if isinstance(binding, KeyBinding) else _DEFAULT_GROUP
        availability = binding.availability if isinstance(binding, KeyBinding) else ""
        key = binding.key_display or binding.key
        entry = entries.get(key)
        if entry is None:
            entry = entries[key] = KeyEntry(key=key, group=group)
        if binding.description and binding.description not in entry.labels:
            entry.labels.append(binding.description)
        entry.details.append((binding.tooltip or binding.description, availability))
        entry.actions.append(binding.action)

    groups = list(HELP_GROUPS)
    groups.extend(g for g in dict.fromkeys(e.group for e in entries.values()) if g not in groups)
    return [entry for group in groups for entry in entries.values() if entry.group == group]


def render_key_list(entries: Sequence[KeyEntry], notes: Mapping[str, str] | None = None) -> Table:
    """Render ``entries`` as a two-column, markup-safe table.

    Every cell is a :class:`~rich.text.Text`, so a description is never
    parsed as markup. ``notes`` maps an action name to live state shown
    under that key (``Now: off · 2 hidden`` beside ``.``).
    """
    notes = notes or {}
    table = Table.grid(padding=(0, 2), expand=True)
    table.add_column(width=_KEY_COLUMN_WIDTH, no_wrap=True)
    table.add_column(ratio=1)

    current_group: str | None = None
    for entry in entries:
        if entry.group != current_group:
            if current_group is not None:
                table.add_row(Text(""), Text(""))
            table.add_row(Text(entry.group, style="bold"), Text(""))
            current_group = entry.group

        body = Text()
        body.append(entry.label, style="bold")
        for description, availability in entry.details:
            body.append("\n")
            body.append(description)
            if availability:
                body.append(f"  {availability}", style="dim italic")
        for action in entry.actions:
            note = notes.get(action)
            if note:
                body.append("\n")
                body.append(note, style="cyan")
        table.add_row(Text(entry.key, style="bold cyan"), body)
    return table


class KeysScreen(ModalScreen[None]):
    """A bounded, scrollable list of every key a screen declares.

    Pushed with plain ``push_screen`` (never awaited by a worker): nothing
    is decided here, so there is no result to wait for. Escape and ``?``
    both dismiss it, and the close hint is docked so it can never scroll
    out of view on a short terminal.
    """

    DEFAULT_CSS = """
    KeysScreen {
        align: center middle;
    }
    #keys-dialog {
        /* Fixed width (capped for narrow terminals) for the same reason as
           `ConfirmKillModal`: an `auto` width around `1fr` children resolves
           to zero. `max-height` keeps a long list inside the terminal, where
           the scroll below takes over. */
        width: 76;
        max-width: 95%;
        height: auto;
        max-height: 90%;
        border: thick $primary;
        padding: 0 1;
    }
    #keys-title {
        dock: top;
        height: 1;
        text-style: bold;
    }
    #keys-scroll {
        height: auto;
        max-height: 100%;
        scrollbar-size-vertical: 1;
    }
    #keys-hint {
        /* Docked so the way out is the one thing a long list can never
           push off the bottom. */
        dock: bottom;
        height: 1;
    }
    """

    BINDINGS = [
        ("escape", "close", "Close"),
        ("question_mark", "close", "Close"),
    ]

    def __init__(
        self, bindings: Sequence[BindingType], notes: Mapping[str, str] | None = None
    ) -> None:
        super().__init__()
        self._entries = build_key_entries(bindings)
        self._notes = dict(notes or {})

    @property
    def entries(self) -> list[KeyEntry]:
        """The generated entries, in display order."""
        return list(self._entries)

    def compose(self) -> ComposeResult:
        yield Vertical(
            Static(Text("Keys"), id="keys-title"),
            VerticalScroll(
                # A table of `Text` cells, so nothing in it is parsed as
                # markup; `markup=False` says so to the markup guard too.
                Static(
                    render_key_list(self._entries, self._notes),
                    id="keys-list",
                    markup=False,
                ),
                id="keys-scroll",
            ),
            Static(
                Text.assemble(("esc", "bold"), " or ", ("?", "bold"), " close"),
                id="keys-hint",
            ),
            id="keys-dialog",
        )

    def on_mount(self) -> None:
        # Focused so the arrow and page keys scroll the list.
        self.query_one("#keys-scroll", VerticalScroll).focus()

    def action_close(self) -> None:
        self.dismiss(None)
