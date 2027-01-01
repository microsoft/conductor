"""Unit tests for the pricing module."""

import logging
import sys

import pytest

from conductor.engine import pricing as pricing_module
from conductor.engine.pricing import (
    DEFAULT_PRICING,
    ModelPricing,
    calculate_cost,
    get_pricing,
    pricing_host_for_base_url,
)
from conductor.engine.usage import PricingSource, UsageTracker
from conductor.providers.base import AgentOutput


@pytest.fixture
def without_llm_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import llm_prices`` fail, as on an install without the ``pricing`` extra."""
    monkeypatch.setitem(sys.modules, "llm_prices", None)


@pytest.mark.parametrize(
    ("model", "input_rate", "cache_rate", "output_rate"),
    [
        ("gemini-4-neon", 3.0, 0.15, 15.0),
        ("gemini-4-carbon", 4.0, 0.20, 20.0),
        ("gemini-4-hydrogen", 1.50, 0.075, 7.50),
        ("gemini-helium", 1.50, 0.075, 7.50),
    ],
)
def test_antigravity_gemini_rates_and_effort_ids(
    model: str, input_rate: float, cache_rate: float, output_rate: float
) -> None:
    expected = ModelPricing(input_rate, output_rate, cache_read_per_mtok=cache_rate)
    assert get_pricing(model, provider="antigravity") == expected
    for effort in ("high", "xhigh", "low", "medium", "max"):
        assert get_pricing(f"{model}-{effort}", provider="antigravity") == expected
    assert calculate_cost(
        model + "-high", 1_000_000, 1_000_000, cache_read_tokens=500_000, provider="antigravity"
    ) == pytest.approx(input_rate / 2 + cache_rate / 2 + output_rate)


@pytest.mark.parametrize(
    ("model", "canonical"),
    [
        ("claude-4.6-opus", "claude-opus-4.6"),
        ("claude-4.6-opus-high", "claude-opus-4.6"),
        ("claude-4.6-sonnet", "claude-sonnet-4.6"),
        ("claude-4.6-sonnet-low", "claude-sonnet-4.6"),
        ("claude-4.5-opus", "claude-opus-4.5"),
        ("claude-4.5-opus-xhigh", "claude-opus-4.5"),
        ("claude-4-sonnet", "claude-sonnet-4"),
        ("claude-4-sonnet-thinking", "claude-sonnet-4"),
        ("claude-4-sonnet-20250514", "claude-sonnet-4"),
        ("claude-4.6-opus[effort=high]", "claude-opus-4.6"),
    ],
)
def test_cursor_aliases_price_canonical_rows(model: str, canonical: str) -> None:
    assert get_pricing(model, provider="cursor") == get_pricing(canonical)
    assert get_pricing(model) == get_pricing(canonical)
    assert get_pricing(model, provider="copilot") is None


@pytest.mark.parametrize("provider", ["cursor", "antigravity"])
def test_cli_fast_models_do_not_inherit_standard_price(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for model in ("claude-4.6-opus-fast", "claude-sonnet-4-fast", "gemini-4-neon-fast"):
        assert get_pricing(model, provider=provider) is None
        assert calculate_cost(model, 1_000_000, 1_000_000, provider=provider) is None
    model = "claude-sonnet-4-fast"
    assert get_pricing(model, provider="copilot") == get_pricing("claude-sonnet-4")
    assert get_pricing(model) == get_pricing("claude-sonnet-4")
    assert get_pricing("claude-4.6-opus-fast") is None
    assert get_pricing("claude-4-sonnet-fast") is None
    explicit = ModelPricing(9.0, 18.0)
    monkeypatch.setitem(DEFAULT_PRICING, model, explicit)
    assert get_pricing(model, provider=provider) == explicit
    assert get_pricing(model, {model: explicit}, provider=provider) == explicit
    assert get_pricing(model, provider_pricing={model: explicit}, provider=provider) == explicit


@pytest.mark.parametrize(
    "model",
    ["gemini-pro-orchestrator", "gemini-pro-orchestrator-high", "gemini-pro-orchestrator-xhigh"],
)
def test_antigravity_orchestrator_remains_unpriced(model: str) -> None:
    assert get_pricing(model, provider="antigravity") is None


class TestModelPricing:
    """Tests for the ModelPricing dataclass."""

    def test_model_pricing_creation(self) -> None:
        """Test creating ModelPricing with all fields."""
        pricing = ModelPricing(
            input_per_mtok=3.0,
            output_per_mtok=15.0,
            cache_read_per_mtok=0.3,
            cache_write_per_mtok=3.75,
        )
        assert pricing.input_per_mtok == 3.0
        assert pricing.output_per_mtok == 15.0
        assert pricing.cache_read_per_mtok == 0.3
        assert pricing.cache_write_per_mtok == 3.75

    def test_model_pricing_defaults(self) -> None:
        """Test ModelPricing with default cache values."""
        pricing = ModelPricing(input_per_mtok=2.5, output_per_mtok=10.0)
        assert pricing.cache_read_per_mtok == 0.0
        assert pricing.cache_write_per_mtok == 0.0

    def test_model_pricing_is_frozen(self) -> None:
        """Test that ModelPricing is immutable."""
        from dataclasses import FrozenInstanceError

        pricing = ModelPricing(input_per_mtok=3.0, output_per_mtok=15.0)
        with pytest.raises(FrozenInstanceError):
            pricing.input_per_mtok = 5.0  # type: ignore[misc]


class TestGetPricing:
    """Tests for the get_pricing function."""

    def test_get_pricing_exact_match(self) -> None:
        """Test getting pricing for an exact model name match."""
        pricing = get_pricing("gpt-4o")
        assert pricing is not None
        assert pricing.input_per_mtok == 2.5
        assert pricing.output_per_mtok == 10.0

    def test_get_pricing_claude_model(self) -> None:
        """Test getting pricing for Claude model."""
        pricing = get_pricing("claude-sonnet-4")
        assert pricing is not None
        assert pricing.input_per_mtok == 3.0
        assert pricing.output_per_mtok == 15.0
        assert pricing.cache_read_per_mtok == 0.3
        assert pricing.cache_write_per_mtok == 3.75

    def test_dotted_claude_names_are_priced(self) -> None:
        """The SDK-advertised dotted names must resolve, not fall through to None.

        ``get_pricing``'s versioned-suffix fallback only extends a key with a
        ``-`` delimiter, so ``claude-haiku-4.5`` never matched the dashed
        ``claude-haiku-4-5`` entry and the newest models priced as ``None``.
        """
        for name, expected_input in (
            ("claude-opus-5", 5.0),
            ("claude-opus-4.5", 5.0),
            ("claude-sonnet-4.5", 3.0),
            ("claude-haiku-4.5", 1.0),
        ):
            pricing = get_pricing(name)
            assert pricing is not None, f"{name} has no pricing"
            assert pricing.input_per_mtok == expected_input
            # A Claude model priced without a cache-read rate would bill
            # cached tokens at zero once calculate_cost splits the buckets.
            assert pricing.cache_read_per_mtok > 0

    def test_get_pricing_fuzzy_match_versioned(self) -> None:
        """Test fuzzy matching for versioned model names."""
        # Model with date suffix should match base model
        pricing = get_pricing("claude-sonnet-4-20250514")
        assert pricing is not None
        assert pricing.input_per_mtok == 3.0

    def test_get_pricing_fuzzy_match_latest(self) -> None:
        """Test fuzzy matching for -latest suffix."""
        pricing = get_pricing("claude-3-5-sonnet-latest")
        assert pricing is not None
        # Should match claude-3-5-sonnet
        assert pricing.input_per_mtok == 3.0

    def test_get_pricing_unknown_model(self) -> None:
        """Test that unknown models return None."""
        pricing = get_pricing("unknown-model-v1")
        assert pricing is None

    def test_get_pricing_with_overrides(self) -> None:
        """Test that overrides take precedence."""
        custom_pricing = ModelPricing(input_per_mtok=99.0, output_per_mtok=199.0)
        overrides = {"custom-model": custom_pricing}

        pricing = get_pricing("custom-model", overrides=overrides)
        assert pricing is not None
        assert pricing.input_per_mtok == 99.0
        assert pricing.output_per_mtok == 199.0

    def test_get_pricing_override_over_default(self) -> None:
        """Test that overrides take precedence over defaults."""
        custom_pricing = ModelPricing(input_per_mtok=1.0, output_per_mtok=2.0)
        overrides = {"gpt-4o": custom_pricing}

        pricing = get_pricing("gpt-4o", overrides=overrides)
        assert pricing is not None
        assert pricing.input_per_mtok == 1.0  # Override, not default
        assert pricing.output_per_mtok == 2.0

    def test_provider_pricing_used_for_unknown_model(self) -> None:
        """Provider-supplied pricing prices a model absent from the table (#265)."""
        provider_pricing = {"brand-new": ModelPricing(input_per_mtok=7.0, output_per_mtok=9.0)}
        pricing = get_pricing("brand-new", provider_pricing=provider_pricing)
        assert pricing is not None
        assert pricing.input_per_mtok == 7.0
        assert pricing.output_per_mtok == 9.0

    def test_provider_pricing_beats_default_table(self) -> None:
        """Provider pricing takes precedence over the static table (#265)."""
        provider_pricing = {"gpt-4o": ModelPricing(input_per_mtok=1.0, output_per_mtok=1.0)}
        pricing = get_pricing("gpt-4o", provider_pricing=provider_pricing)
        assert pricing is not None
        assert pricing.input_per_mtok == 1.0  # Provider hook, not the $2.50 default

    def test_override_beats_provider_pricing(self) -> None:
        """Workflow override outranks the provider hook (#265)."""
        overrides = {"m": ModelPricing(input_per_mtok=2.0, output_per_mtok=2.0)}
        provider_pricing = {"m": ModelPricing(input_per_mtok=99.0, output_per_mtok=99.0)}
        pricing = get_pricing("m", overrides=overrides, provider_pricing=provider_pricing)
        assert pricing is not None
        assert pricing.input_per_mtok == 2.0  # Override wins

    def test_provider_pricing_is_exact_match_only(self) -> None:
        """Provider pricing matches by exact model name — no fuzzy inheritance."""
        provider_pricing = {"parent": ModelPricing(input_per_mtok=5.0, output_per_mtok=5.0)}
        # A suffixed name must NOT inherit the provider entry (unlike the static
        # table's versioned-suffix fuzzy match); it falls through to None here.
        assert get_pricing("parent-child", provider_pricing=provider_pricing) is None

    def test_default_pricing_table_has_expected_models(self) -> None:
        """Test that default pricing table contains expected models."""
        expected_models = [
            "gpt-4o",
            "gpt-4o-mini",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-3-5-sonnet",
        ]
        for model in expected_models:
            assert model in DEFAULT_PRICING, f"Expected {model} in DEFAULT_PRICING"

    @pytest.mark.parametrize(
        ("model", "input_per_mtok", "output_per_mtok"),
        [
            # GPT-5.x family and mini variants (#266).
            ("gpt-5.5", 5.00, 30.00),
            ("gpt-5.4", 2.50, 15.00),
            ("gpt-5.3-codex", 1.75, 14.00),
            ("gpt-5-mini", 0.25, 2.00),
            ("gpt-5.4-mini", 0.75, 4.50),
            # Claude families (#266).
            ("claude-opus-4.8", 5.00, 25.00),
            ("claude-opus-4.7", 5.00, 25.00),
            ("claude-sonnet-5", 2.00, 10.00),
            ("claude-opus-5-5", 4.00, 20.00),
            ("claude-sonnet-5-5", 2.00, 10.00),
            ("claude-fable-5-1", 10.00, 50.00),
            # Gemini (#266).
            ("gemini-3.5-flash", 0.30, 2.50),
        ],
    )
    def test_current_models_have_exact_pricing(
        self, model: str, input_per_mtok: float, output_per_mtok: float
    ) -> None:
        """Current models resolve via an exact key, not the $0 None fallback (#266).

        These dotted version suffixes are not bridged by the ``-``-delimited
        fuzzy fallback, so a missing exact key silently costs $0.
        """
        assert model in DEFAULT_PRICING, f"Expected {model} in DEFAULT_PRICING"
        pricing = get_pricing(model)
        assert pricing is not None, f"{model} unexpectedly returned None pricing"
        assert pricing.input_per_mtok == input_per_mtok
        assert pricing.output_per_mtok == output_per_mtok

    def test_astra_pricing(self) -> None:
        """Astra's static fallback matches the provider-published rates."""
        assert get_pricing("gpt-6-astra") == ModelPricing(
            input_per_mtok=10.00,
            output_per_mtok=50.00,
            cache_read_per_mtok=1.00,
            cache_write_per_mtok=12.50,
        )


class TestGpt56Pricing:
    """Tests for the GPT-5.6 pricing entries added in #386."""

    @pytest.fixture(autouse=True)
    def _reset_warned(self) -> None:
        """Clear the per-process warning de-dupe set between tests."""
        from conductor.engine.pricing import _FUZZY_MATCH_WARNED

        _FUZZY_MATCH_WARNED.clear()

    @pytest.mark.parametrize(
        ("model", "input_per_mtok", "output_per_mtok"),
        [
            ("gpt-5.6-sol", 4.00, 20.00),
            ("gpt-5.6-terra", 2.00, 12.00),
            ("gpt-5.6-luna", 0.20, 1.20),
        ],
    )
    def test_gpt_56_variants_priced_at_published_rate(
        self, model: str, input_per_mtok: float, output_per_mtok: float
    ) -> None:
        """Each GPT-5.6 id resolves via an exact key at its own published rate.

        They used to share a 2/8 placeholder, which under-billed Sol's output
        by 60% and over-billed Luna's input tenfold.
        """
        assert model in DEFAULT_PRICING
        pricing = get_pricing(model)
        assert pricing is not None
        assert pricing.input_per_mtok == input_per_mtok
        assert pricing.output_per_mtok == output_per_mtok

    @pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"])
    def test_gpt_56_variants_do_not_fuzzy_warn(
        self, model: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Exact keys resolve silently — pins the "explicit ids, not a prefix
        key" decision so a later well-meaning `gpt-5.6` prefix key cannot
        reintroduce a fuzzy-match warning for these ids without a test
        failure calling it out."""
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            get_pricing(model)
        assert caplog.records == []

    @pytest.mark.parametrize(
        "model",
        [
            "grok-4.5",
            "gemini-3.6-flash",
            "mai-code-1.1-flash",
            "mai-code-1-flash-picker",
        ],
    )
    @pytest.mark.usefixtures("without_llm_prices")
    def test_unconfirmed_models_remain_unpriced(self, model: str) -> None:
        """These ids are deliberately absent from the static table (#386).

        Load-bearing regression guard: it stops a later fuzzy key silently
        inventing rates for them. The ``pricing`` extra may price some of
        them from a published rate; that path is covered in
        ``TestLlmPricesLookup``.
        """
        assert get_pricing(model) is None


class TestFuzzyMatchWarnings:
    """Tests for the fuzzy-match warning behavior (#137)."""

    @pytest.fixture(autouse=True)
    def _reset_warned(self) -> None:
        """Clear the per-process warning de-dupe set between tests."""
        from conductor.engine.pricing import _FUZZY_MATCH_WARNED

        _FUZZY_MATCH_WARNED.clear()

    def test_exact_match_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            get_pricing("gpt-4o")
        assert caplog.records == []

    def test_override_match_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        overrides = {"my-model": ModelPricing(input_per_mtok=1.0, output_per_mtok=2.0)}
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            get_pricing("my-model", overrides=overrides)
        assert caplog.records == []

    def test_unknown_model_does_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        # Names with no matching prefix return None and should not warn.
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            result = get_pricing("totally-unknown-xyz")
        assert result is None
        assert caplog.records == []

    def test_cross_family_name_returns_none_no_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        # Repro from #137: a dotted version suffix shares a textual prefix with
        # the dashed base key claude-opus-4 but is a different family. The
        # delimiter check must reject the match entirely (returning None and
        # degrading gracefully) rather than silently inheriting claude-opus-4's
        # pricing/context-window. A deliberately synthetic version (4.123) is
        # used so this stays absent from DEFAULT_PRICING as real dotted models
        # (4.6/4.7/4.8/…) get added over time.
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            assert get_pricing("claude-opus-4.123") is None
            assert get_pricing("claude-opus-4.123-high") is None
            assert get_pricing("claude-opus-4.123-xhigh") is None
            assert get_pricing("claude-opus-4.123-1m-internal") is None
        assert caplog.records == []

    @pytest.mark.usefixtures("without_llm_prices")
    def test_versioned_suffix_match_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        # Real versioned name (date suffix) should still match and warn.
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            pricing = get_pricing("claude-sonnet-4-20250514")
        assert pricing is not None
        assert len(caplog.records) == 1
        msg = caplog.records[0].getMessage()
        assert "claude-sonnet-4-20250514" in msg
        assert "versioned-suffix" in msg
        assert "claude-sonnet-4" in msg

    @pytest.mark.usefixtures("without_llm_prices")
    def test_warning_emitted_only_once_per_model(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            get_pricing("claude-sonnet-4-20250514")
            get_pricing("claude-sonnet-4-20250514")
            get_pricing("claude-sonnet-4-20250514")
        assert len(caplog.records) == 1

    @pytest.mark.usefixtures("without_llm_prices")
    def test_different_models_each_warn_once(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            get_pricing("claude-sonnet-4-20250514")
            get_pricing("claude-3-5-sonnet-latest")
        assert len(caplog.records) == 2

    @pytest.mark.parametrize(
        ("model", "rates"),
        [
            ("gpt-5.4-nano", (0.20, 1.25, 0.02)),
            ("gpt-5.4-nano-2026-03-17", (0.20, 1.25, 0.02)),
            ("gpt-5.4-pro", (30.00, 180.00, 0.0)),
            ("gpt-5.4-pro-2026-03-05", (30.00, 180.00, 0.0)),
            ("gpt-5.5-pro", (30.00, 180.00, 0.0)),
            ("gpt-5.5-pro-2026-04-23", (30.00, 180.00, 0.0)),
        ],
    )
    def test_nano_and_pro_tiers_not_priced_as_base_model(
        self, model: str, rates: tuple[float, float, float]
    ) -> None:
        pricing = get_pricing(model)
        assert pricing is not None
        assert (
            pricing.input_per_mtok,
            pricing.output_per_mtok,
            pricing.cache_read_per_mtok,
        ) == rates


class TestCalculateCost:
    """Tests for the calculate_cost function."""

    def test_calculate_cost_basic(self) -> None:
        """Test basic cost calculation."""
        # 1M input tokens at $3/M = $3
        # 1M output tokens at $15/M = $15
        # Total = $18
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
        )
        assert cost is not None
        assert cost == pytest.approx(18.0, rel=1e-6)

    def test_calculate_cost_with_cache_tokens(self) -> None:
        """Cache buckets are subsets of ``input_tokens``, not additions to it."""
        # Using claude-sonnet-4, with a 3M-token prompt of which 1M was read
        # from cache and 1M written to cache, leaving 1M uncached:
        # uncached input: 1M * $3/M    = $3
        # output:         1M * $15/M   = $15
        # cache_read:     1M * $0.3/M  = $0.3
        # cache_write:    1M * $3.75/M = $3.75
        # Total = $22.05
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=3_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=1_000_000,
            cache_write_tokens=1_000_000,
        )
        assert cost is not None
        assert cost == pytest.approx(22.05, rel=1e-6)

    def test_cache_tokens_are_not_billed_twice(self) -> None:
        """A fully-cached prompt costs the cache rate, not input + cache.

        Regression guard for the cost blow-up on long tool-calling agents:
        ``input_tokens`` is the whole prompt and already contains the cached
        buckets, so billing them additively charged every cached token at
        ``input + cache_read`` (11x for claude-sonnet-4) and reported tens of
        dollars for a workflow that cost a few.
        """
        # Entire 1M-token prompt served from cache; nothing fresh.
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=1_000_000,
        )
        assert cost is not None
        # 1M * $0.3/M — the cache-read rate alone, not $3.00 + $0.30.
        assert cost == pytest.approx(0.3, rel=1e-6)

    def test_calculate_cost_clamps_inconsistent_cache_counts(self) -> None:
        """Cache counts exceeding ``input_tokens`` clamp instead of going negative.

        Deliberately clamps rather than raising the way ``genai-prices`` does:
        a cost annotation must never abort a running workflow. The anomaly is
        logged once per model instead.
        """
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=1000,
            output_tokens=0,
            cache_read_tokens=5000,
        )
        assert cost is not None
        # Uncached input floors at 0, so only the cache read is charged.
        assert cost == pytest.approx(5000 / 1_000_000 * 0.3, rel=1e-6)

    @pytest.mark.parametrize(
        ("cache_read", "cache_write", "expected"),
        [
            # Each bucket is charged at its own rate; the input bucket floors
            # at zero rather than contributing a negative amount.
            pytest.param(5000, 0, 5000 / 1e6 * 0.3, id="read-only-overflow"),
            pytest.param(0, 5000, 5000 / 1e6 * 3.75, id="write-only-overflow"),
            pytest.param(4000, 4000, 4000 / 1e6 * 0.3 + 4000 / 1e6 * 3.75, id="combined-overflow"),
            pytest.param(500, 0, 500 / 1e6 * 0.3, id="zero-input-with-cache"),
        ],
    )
    def test_clamp_never_yields_a_negative_contribution(
        self, cache_read: int, cache_write: int, expected: float
    ) -> None:
        """Every overflow shape floors the input bucket, not just cache_read.

        A negative bucket would flow into ``UsageTracker`` and subtract from
        the workflow total, so each route into the clamp needs pinning.
        """
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=0 if cache_read == 500 else 1000,
            output_tokens=0,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )
        assert cost is not None
        assert cost >= 0
        assert cost == pytest.approx(expected, rel=1e-6)

    def test_inconsistent_cache_counts_are_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """The clamp is audible.

        A clamped cost is an ordinary float, so it flows past every
        ``unpriced`` guard and prints as a certainty. Without a log line the
        provider bug that produced it is as invisible as the double-count was.
        """
        pricing_module._INCONSISTENT_CACHE_WARNED.discard("claude-sonnet-4")
        with caplog.at_level(logging.WARNING):
            calculate_cost(
                model="claude-sonnet-4",
                input_tokens=1000,
                output_tokens=0,
                cache_read_tokens=5000,
            )
        assert "exceeding its total input_tokens" in caplog.text

        # One line per model per process, matching the fuzzy-match warning.
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            calculate_cost(
                model="claude-sonnet-4",
                input_tokens=1000,
                output_tokens=0,
                cache_read_tokens=5000,
            )
        assert caplog.text == ""

    def test_cache_tokens_without_a_cache_rate_bill_at_the_input_rate(self) -> None:
        """A ``0.0`` cache rate means "no published rate", never "free".

        The older GPT and o-series entries leave both cache rates at the
        dataclass default while their providers do report cache counts.
        Subtracting those buckets unconditionally would price the cached
        majority of a prompt at nothing — the same silent under-billing this
        function exists to remove, in the other direction.
        """
        pricing = get_pricing("gpt-4-turbo")
        assert pricing is not None
        assert pricing.cache_read_per_mtok == 0.0

        cached = calculate_cost(
            model="gpt-4-turbo",
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=950_000,
        )
        uncached = calculate_cost(model="gpt-4-turbo", input_tokens=1_000_000, output_tokens=0)
        assert cached == uncached
        assert cached == pytest.approx(10.0, rel=1e-6)

    def test_calculate_cost_small_tokens(self) -> None:
        """Test cost calculation with small token counts."""
        # 1000 input tokens at $3/M = $0.003
        # 500 output tokens at $15/M = $0.0075
        # Total = $0.0105
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=1000,
            output_tokens=500,
        )
        assert cost is not None
        assert cost == pytest.approx(0.0105, rel=1e-6)

    def test_calculate_cost_zero_tokens(self) -> None:
        """Test cost calculation with zero tokens."""
        cost = calculate_cost(
            model="claude-sonnet-4",
            input_tokens=0,
            output_tokens=0,
        )
        assert cost is not None
        assert cost == 0.0

    def test_calculate_cost_unknown_model(self) -> None:
        """Test that unknown models return None."""
        cost = calculate_cost(
            model="unknown-model",
            input_tokens=1000,
            output_tokens=500,
        )
        assert cost is None

    def test_calculate_cost_with_explicit_pricing(self) -> None:
        """Test cost calculation with explicitly provided pricing."""
        custom_pricing = ModelPricing(
            input_per_mtok=1.0,
            output_per_mtok=2.0,
        )
        cost = calculate_cost(
            model="any-model",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            pricing=custom_pricing,
        )
        assert cost is not None
        assert cost == pytest.approx(3.0, rel=1e-6)  # $1 + $2

    def test_calculate_cost_gpt4o(self) -> None:
        """Test cost calculation for gpt-4o model."""
        # gpt-4o: $2.5/M input, $10/M output
        cost = calculate_cost(
            model="gpt-4o",
            input_tokens=100_000,  # $0.25
            output_tokens=50_000,  # $0.50
        )
        assert cost is not None
        assert cost == pytest.approx(0.75, rel=1e-6)


class TestPricingIntegration:
    """Integration tests for pricing functionality."""

    def test_all_default_models_have_valid_pricing(self) -> None:
        """Test that all default models can calculate costs."""
        for model_name, _pricing in DEFAULT_PRICING.items():
            cost = calculate_cost(
                model=model_name,
                input_tokens=1000,
                output_tokens=500,
            )
            assert cost is not None, f"Failed to calculate cost for {model_name}"
            assert cost >= 0, f"Negative cost for {model_name}"

    def test_cache_pricing_rates_are_nonnegative(self) -> None:
        """Test that published cache rates are valid.

        A ``0.0`` cache rate is not "free" — ``calculate_cost`` reads it as
        "no published rate" and leaves those tokens in the input bucket.
        """
        for pricing in DEFAULT_PRICING.values():
            assert pricing.cache_read_per_mtok >= 0
            assert pricing.cache_write_per_mtok >= 0

    @pytest.mark.parametrize(
        "spellings",
        [
            pytest.param(("claude-opus-4-5", "claude-opus-4.5", "opus-4.5"), id="opus-4.5"),
            pytest.param(("claude-sonnet-4-5", "claude-sonnet-4.5", "sonnet-4.5"), id="sonnet-4.5"),
            pytest.param(("claude-haiku-4-5", "claude-haiku-4.5", "haiku-4.5"), id="haiku-4.5"),
            pytest.param(("claude-opus-5-6", "claude-opus-5.6"), id="opus-5.6"),
            pytest.param(("claude-sonnet-5-6", "claude-sonnet-5.6"), id="sonnet-5.6"),
            pytest.param(("claude-fable-5-2", "claude-fable-5.2"), id="fable-5.2"),
            pytest.param(("claude-opus-5-5", "claude-opus-5.5"), id="opus-5.5"),
            pytest.param(("claude-sonnet-5-5", "claude-sonnet-5.5"), id="sonnet-5.5"),
            pytest.param(("claude-fable-5-1", "claude-fable-5.1"), id="fable-5.1"),
        ],
    )
    def test_alias_spellings_agree_on_every_rate(self, spellings: tuple[str, ...]) -> None:
        """Dashed, dotted and short spellings of one model must price identically.

        Each spelling is a separate table entry repeating four float literals,
        so a rate update applied to one and not the others is silent and
        produces a plausible wrong number for whichever spelling the SDK
        happens to report.
        """
        resolved = [get_pricing(name) for name in spellings]
        assert all(p is not None for p in resolved), spellings
        first = resolved[0]
        assert first is not None
        for name, pricing in zip(spellings, resolved, strict=True):
            assert pricing == first, f"{name} has drifted from {spellings[0]}"


def test_claude_5_5_models_do_not_inherit_claude_5_rates() -> None:
    """Claude 5.5 names must not fall back to the older ``claude-opus-5`` /
    ``claude-sonnet-5`` rates through the versioned-suffix match."""
    assert get_pricing("claude-opus-5-5") == ModelPricing(
        input_per_mtok=4.00,
        output_per_mtok=20.00,
        cache_read_per_mtok=0.20,
        cache_write_per_mtok=5.00,
    )
    assert get_pricing("claude-opus-5") == ModelPricing(
        input_per_mtok=5.00,
        output_per_mtok=25.00,
        cache_read_per_mtok=0.50,
        cache_write_per_mtok=6.25,
    )
    assert calculate_cost("claude-opus-5-5", 1_000_000, 1_000_000) == 24.0


@pytest.mark.usefixtures("without_llm_prices")
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        # 100k uncached, 900k read from cache and 50k output, at the published rates.
        ("claude-opus-5-6", 0.40 + 0.18 + 1.00),
        ("claude-sonnet-5-6", 0.20 + 0.09 + 0.50),
        ("claude-fable-5-2", 0.80 + 0.18 + 2.00),
        ("claude-fable-5", 1.00 + 0.90 + 2.50),
    ],
)
def test_newer_claude_5_models_cost_their_published_rate(model: str, expected: float) -> None:
    """Neither unpriced nor at the rate of an older Claude 5 model, bare or dated."""
    for name in (model, f"{model}-20261201"):
        cost = calculate_cost(name, 1_000_000, 50_000, cache_read_tokens=900_000)
        assert cost == pytest.approx(expected)


@pytest.mark.parametrize("version", ["6", "7", "8"])
def test_dashed_opus_4_x_ids_do_not_inherit_claude_opus_4_rates(version: str) -> None:
    """The API id ``claude-opus-4-X`` must price like ``claude-opus-4.X``, bare or dated."""
    expected = get_pricing(f"claude-opus-4.{version}")
    assert expected is not None
    assert get_pricing(f"claude-opus-4-{version}") == expected
    assert get_pricing(f"claude-opus-4-{version}-20260101") == expected


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-sonnet-5.5"])
def test_sonnet_5_5_cache_read_is_priced_at_published_rate(model: str) -> None:
    """A fully cached million-token prompt costs $0.10 for Sonnet 5.5."""
    assert get_pricing(model).cache_read_per_mtok == 0.10
    assert calculate_cost(model, 1_000_000, 0, cache_read_tokens=1_000_000) == pytest.approx(0.10)


@pytest.mark.parametrize(
    ("model", "cache_read", "cache_write"),
    [
        ("claude-opus-5-6", 0.20, 5.00),
        ("claude-sonnet-5-6", 0.10, 2.50),
        ("claude-fable-5-2", 0.20, 10.00),
        ("claude-fable-5", 1.00, 12.50),
        ("claude-fable-5-1", 0.25, 12.50),
        ("claude-fable-5.1", 0.25, 12.50),
        ("claude-sonnet-5", 0.20, 2.50),
        ("claude-opus-5-5", 0.20, 5.00),
        ("claude-opus-5.5", 0.20, 5.00),
    ],
)
def test_claude_5_cache_rates(model: str, cache_read: float, cache_write: float) -> None:
    """Cache rates are asserted explicitly, not only input/output."""
    pricing = get_pricing(model)
    assert pricing is not None
    assert pricing.cache_read_per_mtok == cache_read
    assert pricing.cache_write_per_mtok == cache_write


@pytest.mark.usefixtures("without_llm_prices")
@pytest.mark.parametrize(
    ("model", "cache_read", "cache_write"),
    [
        ("gpt-4.1-mini", 0.10, 0.0),
        ("gpt-5.5", 0.50, 0.0),
        ("gpt-5.4", 0.25, 0.0),
        ("gpt-5.3-codex", 0.175, 0.0),
        ("gpt-5.2", 0.175, 0.0),
        ("gpt-5.1", 0.125, 0.0),
        ("gpt-5.4-mini", 0.075, 0.0),
        ("gpt-5-mini", 0.025, 0.0),
        ("gpt-5.6-sol", 0.40, 5.00),
        ("gpt-5.6-terra", 0.20, 2.50),
        ("gpt-5.6-luna", 0.02, 0.25),
        ("gemini-3.1-pro-preview", 0.20, 0.0),
    ],
)
def test_static_cache_rates(model: str, cache_read: float, cache_write: float) -> None:
    """The corrected cache rates hold in the default install, without the extra."""
    pricing = get_pricing(model)
    assert pricing == DEFAULT_PRICING[model]
    assert pricing.cache_read_per_mtok == cache_read
    assert pricing.cache_write_per_mtok == cache_write


@pytest.mark.usefixtures("without_llm_prices")
@pytest.mark.parametrize(
    ("model", "cache_read_tokens", "cache_write_tokens", "expected"),
    [
        # A fully cached million-token GPT-5.5 prompt: 1M at $0.50, not $5.00.
        ("gpt-5.5", 1_000_000, 0, 0.50),
        ("gpt-5.4", 1_000_000, 0, 0.25),
        ("gpt-5-mini", 1_000_000, 0, 0.025),
        ("gemini-3.1-pro-preview", 1_000_000, 0, 0.20),
        # 900k read from cache plus 100k uncached at $5.00: $0.45 + $0.50.
        ("gpt-5.5", 900_000, 0, 0.95),
        # GPT-5.6 cache writes at the 30-minute rate.
        ("gpt-5.6-sol", 0, 1_000_000, 5.00),
        ("gpt-5.6-terra", 500_000, 500_000, 0.10 + 1.25),
        ("gpt-5.6-luna", 1_000_000, 0, 0.02),
    ],
)
def test_static_cached_cost(
    model: str, cache_read_tokens: int, cache_write_tokens: int, expected: float
) -> None:
    """Representative cached prompts, priced from the static table alone."""
    cost = calculate_cost(
        model,
        1_000_000,
        0,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    assert cost == pytest.approx(expected)


class TestPricingHostForBaseUrl:
    """Which host's published rates an endpoint is billed at."""

    def test_default_endpoint_uses_the_default_host(self) -> None:
        assert pricing_host_for_base_url(None, "openai") == "openai"
        assert pricing_host_for_base_url(None, None) is None

    @pytest.mark.parametrize(
        ("base_url", "host"),
        [
            ("https://api.openai.com/v1", "openai"),
            ("https://openrouter.ai/api/v1", "openrouter"),
            ("https://api.groq.com/openai/v1", "groq"),
            ("https://api.together.xyz/v1", "together"),
            ("https://api.fireworks.ai/inference/v1", "fireworks"),
            ("https://api.anthropic.com", "anthropic"),
            ("https://generativelanguage.googleapis.com/v1beta/openai/", "google"),
            ("HTTPS://OpenRouter.AI/api/v1", "openrouter"),
        ],
    )
    def test_known_hosts(self, base_url: str, host: str) -> None:
        assert pricing_host_for_base_url(base_url, "openai") == host

    @pytest.mark.parametrize(
        "base_url",
        [
            "http://localhost:11434/v1",
            "https://my-gateway.example.com/v1",
            "https://openrouter.ai.example.com/v1",
            "https://adb-123.azuredatabricks.net/serving-endpoints",
            "not a url",
        ],
    )
    def test_unknown_endpoints_have_no_host(self, base_url: str) -> None:
        """A gateway or self-hosted server is never billed at a public host's rate."""
        assert pricing_host_for_base_url(base_url, "openai") is None

    def test_providers_report_their_endpoint_host(self) -> None:
        pytest.importorskip("openai")
        from conductor.providers.openai import OpenAIProvider

        default = OpenAIProvider(api_key="test-key")
        assert default.pricing_host() == "openai"
        openrouter = OpenAIProvider(api_key="test-key", base_url="https://openrouter.ai/api/v1")
        assert openrouter.pricing_host() == "openrouter"
        gateway = OpenAIProvider(api_key="test-key", base_url="https://gw.example.com/v1")
        assert gateway.pricing_host() is None


class TestLlmPricesLookup:
    """Tests for the optional ``pricing`` extra (llm-prices)."""

    @pytest.fixture(autouse=True)
    def _reset_warned(self) -> None:
        """Clear the per-process warning de-dupe set between tests."""
        pricing_module._FUZZY_MATCH_WARNED.clear()

    def test_published_rate_beats_stale_table_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stale table row does not outlive a published price change."""
        llm_prices = pytest.importorskip("llm_prices")
        monkeypatch.setitem(
            DEFAULT_PRICING, "gpt-5.5", ModelPricing(input_per_mtok=2.00, output_per_mtok=8.00)
        )
        published = llm_prices.lookup_provider("openai", "gpt-5.5")
        pricing = get_pricing("gpt-5.5", host="openai")
        assert pricing is not None
        assert pricing.input_per_mtok == published.input
        assert pricing.output_per_mtok == published.output
        assert pricing.cache_read_per_mtok == published.cache_read

    def test_hosted_model_is_priced_at_the_serving_host(self) -> None:
        """Regression: OpenRouter's gpt-oss-20b must not get Groq's rate.

        An unqualified ``llm_prices.lookup("openai/gpt-oss-20b")`` returns
        Groq's row, which billed 1M in + 1M out at $0.375 instead of
        OpenRouter's $0.108.
        """
        llm_prices = pytest.importorskip("llm_prices")
        model = "openai/gpt-oss-20b"
        openrouter = llm_prices.lookup_provider("openrouter", model)
        groq = llm_prices.lookup_provider("groq", model)
        assert openrouter is not None and groq is not None
        assert (openrouter.input, openrouter.output) != (groq.input, groq.output)

        pricing = get_pricing(model, host="openrouter")
        assert pricing is not None
        assert (pricing.input_per_mtok, pricing.output_per_mtok) == (
            openrouter.input,
            openrouter.output,
        )
        pricing = get_pricing(model, host="groq")
        assert pricing is not None
        assert (pricing.input_per_mtok, pricing.output_per_mtok) == (groq.input, groq.output)

    @pytest.mark.parametrize("host", [None, "openai", "unknown-host"])
    def test_hosted_model_without_a_matching_host_stays_unpriced(self, host: str | None) -> None:
        """No host, or a host that does not sell it: unpriced, never another host's rate."""
        pytest.importorskip("llm_prices")
        assert get_pricing("openai/gpt-oss-20b", host=host) is None

    def test_tracker_prices_at_the_host_the_engine_recorded(self) -> None:
        """The host passed with a record reaches ``get_pricing``."""
        llm_prices = pytest.importorskip("llm_prices")
        model = "openai/gpt-oss-20b"
        output = AgentOutput(
            content={},
            raw_response=None,
            model=model,
            input_tokens=1_000_000,
            output_tokens=1_000_000,
        )

        unhosted = UsageTracker().record("a", output, 0.0)
        assert unhosted.cost_usd is None

        usage = UsageTracker().record("a", output, 0.0, PricingSource(host="openrouter"))
        openrouter = llm_prices.lookup_provider("openrouter", model)
        assert usage.cost_usd == pytest.approx(openrouter.input + openrouter.output)

    @pytest.mark.usefixtures("without_llm_prices")
    def test_without_extra_uses_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stale = ModelPricing(input_per_mtok=2.00, output_per_mtok=8.00)
        monkeypatch.setitem(DEFAULT_PRICING, "gpt-5.5", stale)
        assert get_pricing("gpt-5.5", host="openai") == stale

    def test_without_host_uses_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pytest.importorskip("llm_prices")
        stale = ModelPricing(input_per_mtok=2.00, output_per_mtok=8.00)
        monkeypatch.setitem(DEFAULT_PRICING, "gpt-5.5", stale)
        assert get_pricing("gpt-5.5") == stale

    def test_override_and_provider_hook_beat_llm_prices(self) -> None:
        pytest.importorskip("llm_prices")
        mine = ModelPricing(input_per_mtok=1.0, output_per_mtok=1.0)
        assert get_pricing("gpt-5.5", overrides={"gpt-5.5": mine}, host="openai") == mine
        assert get_pricing("gpt-5.5", provider_pricing={"gpt-5.5": mine}, host="openai") == mine

    @pytest.mark.parametrize(
        ("model", "host"), [("gemini-3.6-flash", "google"), ("grok-4.5", "xai")]
    )
    def test_published_model_missing_from_table_is_priced(self, model: str, host: str) -> None:
        """Ids the table leaves unpriced (#386) get the provider's published rate."""
        llm_prices = pytest.importorskip("llm_prices")
        assert model not in DEFAULT_PRICING
        published = llm_prices.lookup_provider(host, model)
        assert published is not None
        pricing = get_pricing(model, host=host)
        assert pricing is not None
        assert pricing.input_per_mtok == published.input
        assert pricing.output_per_mtok == published.output

    def test_ids_llm_prices_lacks_fall_through_to_table(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Table-only ids (aliases, dotted SDK names) keep their table rows."""
        pytest.importorskip("llm_prices")
        row = ModelPricing(input_per_mtok=3.0, output_per_mtok=4.0)
        monkeypatch.setitem(DEFAULT_PRICING, "conductor-test-only-model", row)
        assert get_pricing("conductor-test-only-model", host="openai") == row
        assert get_pricing("conductor-test-only-model-20990101", host="openai") == row
        for model, host in (
            ("claude-opus-4.6-1m", "anthropic"),
            ("claude-haiku-4.5", "anthropic"),
            ("gpt-4", "openai"),
        ):
            assert get_pricing(model, host=host) is not None, model

    def test_anthropic_cache_write_uses_five_minute_rate(self) -> None:
        pytest.importorskip("llm_prices")
        pricing = get_pricing("claude-sonnet-4-20250514", host="anthropic")
        assert pricing is not None
        table_row = DEFAULT_PRICING["claude-sonnet-4"]
        assert pricing.cache_write_per_mtok == table_row.cache_write_per_mtok

    def test_dated_anthropic_id_resolves_without_fuzzy_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The dated id the API returns has its own row, so no "may be inaccurate" warning."""
        pytest.importorskip("llm_prices")
        with caplog.at_level("WARNING", logger="conductor.engine.pricing"):
            pricing = get_pricing("claude-sonnet-4-20250514", host="anthropic")
        assert pricing is not None
        assert pricing.input_per_mtok == 3.0
        assert caplog.records == []

    def test_cross_family_name_still_unpriced(self) -> None:
        """llm-prices does no prefix matching, so #137 cannot come back through it."""
        pytest.importorskip("llm_prices")
        assert get_pricing("claude-opus-4.123-high", host="anthropic") is None

    def test_static_table_matches_llm_prices(self) -> None:
        """Every table row llm-prices also carries has the same input and output rate.

        Catches a drifted row when the llm-prices pin is bumped. When this fails,
        update the row in ``DEFAULT_PRICING`` to the published rate.
        """
        llm_prices = pytest.importorskip("llm_prices")
        drifted = []
        for model, row in DEFAULT_PRICING.items():
            published = llm_prices.lookup(model)
            if published is None:
                continue
            # The pinned package lists Carbon at 2/10, but Google's Standard tier
            # (https://aistudio.google.com/docs/pricing#gemini-4-carbon) is 4/20.
            # Only exempt that known stale pair; any new mismatch still fails.
            if model == "gemini-4-carbon" and (published.input, published.output) == (2.0, 10.0):
                continue
            if (row.input_per_mtok, row.output_per_mtok) != (published.input, published.output):
                drifted.append(
                    f"{model}: table {row.input_per_mtok}/{row.output_per_mtok}, "
                    f"published {published.input}/{published.output} ({published.source_url})"
                )
        assert drifted == []
