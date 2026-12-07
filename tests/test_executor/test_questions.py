"""Tests for the pure helpers backing ``type: questions`` steps."""

from __future__ import annotations

import pytest

from conductor.config.schema import AgentDef, QuestionDef, QuestionsStepDef
from conductor.exceptions import ExecutionError
from conductor.executor.questions import (
    FREE_TEXT,
    NAV_ABORT,
    NAV_BACK,
    NAV_SKIP,
    NAV_SKIP_ALL,
    AnswerRecord,
    NavFlags,
    build_output,
    build_prompt,
    coerce_questions,
    resolve_questions,
)


def _node(**kwargs) -> AgentDef:
    """Build a minimal questions node."""
    kwargs.setdefault("questions", [QuestionDef(text="Why?")])
    return QuestionsStepDef(name="ask", **kwargs)


class TestCoerceQuestions:
    """Normalizing a resolved ``source`` array."""

    def test_plain_strings_become_questions(self) -> None:
        """The existing ``array of string`` shape migrates without changes."""
        result = coerce_questions(["First?", "Second?"], agent_name="ask")

        assert [q.text for q in result] == ["First?", "Second?"]
        assert all(q.choices is None for q in result)

    def test_objects_parse_with_choices(self) -> None:
        """Objects unlock choices as a backward-compatible upgrade."""
        result = coerce_questions(
            [{"text": "Server or client?", "choices": ["Server", "Client"]}],
            agent_name="ask",
        )

        assert result[0].choices == ["Server", "Client"]

    def test_question_key_aliases_text(self) -> None:
        """``question:`` is accepted — agents reach for the domain word."""
        result = coerce_questions([{"question": "Why?", "choices": ["a"]}], agent_name="ask")

        assert result[0].text == "Why?"
        assert result[0].choices == ["a"]

    def test_non_string_non_object_is_rejected(self) -> None:
        """A malformed entry names its position rather than failing silently."""
        with pytest.raises(ExecutionError, match="Question 2 in 'ask' has type int"):
            coerce_questions(["ok", 42], agent_name="ask")

    def test_invalid_object_is_rejected(self) -> None:
        """An object with no question text is an error, not a skipped entry."""
        with pytest.raises(ExecutionError, match="not a valid question"):
            coerce_questions([{"choices": ["a"]}], agent_name="ask")


class TestResolveQuestions:
    """Rendering and answer-key assignment."""

    def test_default_ids_are_positional(self) -> None:
        """Ids default to q1..qN."""
        result = resolve_questions(
            [QuestionDef(text="a"), QuestionDef(text="b")],
            render=lambda s: s,
            agent_name="ask",
        )

        assert [q.id for q in result] == ["q1", "q2"]

    def test_explicit_id_is_kept(self) -> None:
        """An explicit id survives so downstream templates stay stable."""
        result = resolve_questions(
            [QuestionDef(id="auth", text="a")], render=lambda s: s, agent_name="ask"
        )

        assert result[0].id == "auth"

    def test_text_hint_and_choices_are_rendered(self) -> None:
        """Every human-visible string goes through the renderer."""
        result = resolve_questions(
            [QuestionDef(text="{{ x }}", hint="{{ y }}", choices=["{{ z }}"])],
            render=lambda s: s.replace("{{ x }}", "X")
            .replace("{{ y }}", "Y")
            .replace("{{ z }}", "Z"),
            agent_name="ask",
        )

        assert (result[0].text, result[0].hint, result[0].choices) == ("X", "Y", ["Z"])

    def test_duplicate_ids_are_rejected(self) -> None:
        """Ids become answer keys, so a clash would silently drop an answer."""
        with pytest.raises(ExecutionError, match="Duplicate question id 'dup'"):
            resolve_questions(
                [QuestionDef(id="dup", text="a"), QuestionDef(id="dup", text="b")],
                render=lambda s: s,
                agent_name="ask",
            )


class TestNavFlags:
    """Tri-state navigation flags."""

    def test_defaults_when_unset(self) -> None:
        """Unset flags take the documented defaults."""
        flags = NavFlags.resolve(_node())

        assert (flags.back, flags.skip, flags.skip_all, flags.abort) == (True, True, True, False)

    def test_explicit_false_is_honored(self) -> None:
        """An explicit False is distinguishable from an unset flag."""
        flags = NavFlags.resolve(_node(allow_back=False, allow_abort=True))

        assert flags.back is False
        assert flags.abort is True


class TestBuildPrompt:
    """Choice construction for one question."""

    def _question(self, **kwargs):
        defaults = {"text": "Why?"}
        defaults.update(kwargs)
        return resolve_questions([QuestionDef(**defaults)], render=lambda s: s, agent_name="ask")[0]

    def _build(self, question, *, nav=None, cursor=0, total=3, intro=None):
        return build_prompt(
            _node(),
            question,
            nav=nav or NavFlags(),
            cursor=cursor,
            total=total,
            answered=0,
            skipped=0,
            prompt_id="ask:run:1",
            intro=intro,
        )

    def test_choices_precede_free_text_and_nav(self) -> None:
        """Suggested answers come first, then write-your-own, then controls."""
        prompt = self._build(self._question(choices=["Server", "Client"]), cursor=1)

        values = [c.value for c in prompt.choices]
        assert values[:3] == ["Server", "Client", FREE_TEXT]
        assert set(values[3:]) == {NAV_BACK, NAV_SKIP, NAV_SKIP_ALL}

    def test_back_is_hidden_on_the_first_question(self) -> None:
        """There is nowhere to go back to from question one."""
        prompt = self._build(self._question(), cursor=0)

        assert NAV_BACK not in [c.value for c in prompt.choices]

    def test_free_text_can_be_disabled(self) -> None:
        """``allow_free_text: false`` restricts the answer to the choices."""
        prompt = self._build(self._question(choices=["a"], allow_free_text=False))

        assert FREE_TEXT not in [c.value for c in prompt.choices]

    def test_free_text_carries_multiline(self) -> None:
        """Free text defaults to multi-line, where long answers are expected."""
        prompt = self._build(self._question())

        free_text = next(c for c in prompt.choices if c.value == FREE_TEXT)
        assert free_text.multiline is True
        assert free_text.prompt_for == "answer"

    def test_disabled_nav_controls_are_absent(self) -> None:
        """Flags remove the control entirely rather than rejecting it later."""
        prompt = self._build(
            self._question(), nav=NavFlags(back=False, skip=False, skip_all=False, abort=False)
        )

        values = [c.value for c in prompt.choices]
        assert NAV_SKIP not in values
        assert NAV_SKIP_ALL not in values
        assert NAV_ABORT not in values

    def test_abort_is_opt_in(self) -> None:
        """Abort appears only when enabled."""
        prompt = self._build(self._question(), nav=NavFlags(abort=True))

        assert NAV_ABORT in [c.value for c in prompt.choices]

    def test_progress_header_is_in_the_prompt(self) -> None:
        """The dashboard renders progress from the prompt markdown."""
        prompt = self._build(self._question(), cursor=2, total=7)

        assert "Question 3 of 7" in prompt.prompt

    def test_intro_shows_only_on_the_first_question(self) -> None:
        """Repeating the intro on every question would be noise."""
        first = self._build(self._question(), cursor=0, intro="Read me")
        later = self._build(self._question(), cursor=1, intro="Read me")

        assert "Read me" in first.prompt
        assert "Read me" not in later.prompt

    def test_auto_select_is_never_set(self) -> None:
        """--skip-gates must not fabricate an answer from a suggested choice."""
        prompt = self._build(self._question(choices=["Server"]))

        assert prompt.auto_select is None

    def test_prompt_id_is_carried(self) -> None:
        """The staleness token reaches the wire."""
        prompt = self._build(self._question())

        assert prompt.prompt_id == "ask:run:1"


class TestBuildOutput:
    """The node's output contract."""

    def _order(self):
        return resolve_questions(
            [QuestionDef(text="First?"), QuestionDef(text="Second?")],
            render=lambda s: s,
            agent_name="ask",
        )

    def test_answers_are_keyed_not_concatenated(self) -> None:
        """A keyed dict is what makes an answer addressable, therefore revisable."""
        order = self._order()
        records = {
            "q1": AnswerRecord("q1", "First?", "A", "choice"),
            "q2": AnswerRecord("q2", "Second?", "B", "free_text"),
        }

        output = build_output(records, order, "completed")

        assert output["answers"] == {"q1": "A", "q2": "B"}

    def test_skipped_answers_are_excluded_from_answers(self) -> None:
        """A skipped question must not look answered downstream."""
        order = self._order()
        records = {
            "q1": AnswerRecord("q1", "First?", "A", "choice"),
            "q2": AnswerRecord("q2", "Second?", None, "skipped"),
        }

        output = build_output(records, order, "completed")

        assert output["answers"] == {"q1": "A"}
        assert output["answered_count"] == 1
        assert output["skipped_count"] == 1
        assert output["items"][1]["skipped"] is True

    def test_default_answer_counts_as_answered(self) -> None:
        """A declared default is a real answer, not a skip."""
        order = self._order()
        records = {"q1": AnswerRecord("q1", "First?", "fallback", "default")}

        output = build_output(records, order, "completed")

        assert output["answers"] == {"q1": "fallback"}
        assert output["skipped_count"] == 0

    def test_transcript_follows_presentation_order(self) -> None:
        """The transcript numbers questions as presented, not as answered."""
        order = self._order()
        records = {
            "q2": AnswerRecord("q2", "Second?", "B", "choice"),
            "q1": AnswerRecord("q1", "First?", "A", "choice"),
        }

        output = build_output(records, order, "completed")

        assert output["transcript"] == "Q1. First?\nA: A\n\nQ2. Second?\nA: B"

    def test_unanswered_questions_are_absent(self) -> None:
        """A partially-answered node reports only what it has."""
        order = self._order()
        records = {"q1": AnswerRecord("q1", "First?", "A", "choice")}

        output = build_output(records, order, "in_progress")

        assert len(output["items"]) == 1
        assert output["answered_any"] is True
        assert output["outcome"] == "in_progress"

    def test_empty_records_report_nothing_answered(self) -> None:
        """``answered_any`` is the cheap check for "did the human engage"."""
        output = build_output({}, self._order(), "skipped_remaining")

        assert output["answered_any"] is False
        assert output["answers"] == {}


class TestTimeoutFallbackHelpers:
    """``apply_timeout_fallback`` / ``build_output`` provenance (issue #700)."""

    @pytest.mark.parametrize("has_pending", [False, True])
    def test_unknown_policy_is_rejected_without_changing_records(self, has_pending: bool) -> None:
        from typing import cast

        from conductor.executor.questions import (
            TimeoutChoice,
            apply_timeout_fallback,
            describe_timeout_fallback,
            timeout_fallback_blockers,
            timeout_fallback_error,
        )

        order = self._order() if has_pending else []
        records: dict[str, AnswerRecord] = {}
        choose = cast(TimeoutChoice, "first")
        for operation in (
            lambda: apply_timeout_fallback(choose, order, records, agent_name="ask"),
            lambda: timeout_fallback_blockers(choose, order, records),
            lambda: describe_timeout_fallback(choose),
            lambda: timeout_fallback_error(choose, [], agent_name="ask"),
        ):
            with pytest.raises(ExecutionError, match="Unknown.*'first'"):
                operation()
            assert records == {}

    @pytest.mark.parametrize("choose", ["recommended", "skip_all"])
    def test_fallback_preserves_committed_answers_and_records_defaults(self, choose) -> None:
        from conductor.executor.questions import apply_timeout_fallback

        order = self._order()
        answered = AnswerRecord(id="b", question="B?", answer="mine", source="free_text")
        records = {"b": answered}

        outcome = apply_timeout_fallback(choose, order, records, agent_name="ask")

        assert records["b"] is answered
        assert records["a"] == AnswerRecord(
            id="a", question="A?", answer="da", source="default", timed_out=True
        )
        assert outcome == ("completed" if choose == "recommended" else "skipped_remaining")

    @staticmethod
    def _order():
        from conductor.config.schema import QuestionDef
        from conductor.executor.questions import resolve_questions

        return resolve_questions(
            [
                QuestionDef(id="a", text="A?", default="da"),
                QuestionDef(id="b", text="B?", required=True),
            ],
            render=lambda t: t,
            agent_name="ask",
        )

    def test_blockers_by_choice(self) -> None:
        from conductor.executor.questions import timeout_fallback_blockers

        order = self._order()
        assert timeout_fallback_blockers("recommended", order, {}) == ["b"]
        assert timeout_fallback_blockers("skip_all", order, {}) == ["b"]

    def test_committed_answers_are_not_blockers(self) -> None:
        from conductor.executor.questions import AnswerRecord, timeout_fallback_blockers

        records = {"b": AnswerRecord(id="b", question="B?", answer="yes", source="free_text")}
        assert timeout_fallback_blockers("recommended", self._order(), records) == []

    def test_apply_refuses_a_blocked_fallback(self) -> None:
        from conductor.exceptions import ExecutionError
        from conductor.executor.questions import apply_timeout_fallback

        with pytest.raises(ExecutionError, match="'b'"):
            apply_timeout_fallback("recommended", self._order(), {}, agent_name="ask")

    def test_output_marks_only_timeout_records(self) -> None:
        from conductor.executor.questions import (
            AnswerRecord,
            apply_timeout_fallback,
            build_output,
        )

        order = self._order()
        records = {"b": AnswerRecord(id="b", question="B?", answer="mine", source="free_text")}
        outcome = apply_timeout_fallback("recommended", order, records, agent_name="ask")
        output = build_output(records, order, outcome, timed_out=True)

        assert outcome == "completed"
        assert [i.get("timed_out", False) for i in output["items"]] == [True, False]
        assert output["answers"] == {"a": "da", "b": "mine"}
        assert (output["timed_out"], output["resolved_by"]) == (True, "timeout")

    def test_untimed_output_is_unchanged(self) -> None:
        from conductor.executor.questions import build_output

        output = build_output({}, self._order(), "completed")

        assert "timed_out" not in output and "resolved_by" not in output
