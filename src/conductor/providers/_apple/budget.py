"""Admission checks for native Apple token measurements."""

from conductor.exceptions import ProviderError

DEFAULT_MAX_TOKENS = 512
MARGIN = 128


def check_budget(tokens: int, context_size: int, max_tokens: int) -> None:
    """Reserve one response and safety margin against the live model window.

    ``tokens`` is the helper's complete request measurement, including native
    framing and any session history. Adding prior usage would double-count it.
    """
    if (
        any(type(value) is not int for value in (tokens, context_size, max_tokens))
        or tokens < 0
        or context_size < 1
        or max_tokens < 1
    ):
        raise ProviderError(
            "Apple requires a nonnegative token count and positive context_size and max_tokens.",
            provider_name="apple",
            is_retryable=False,
        )
    total = tokens + max_tokens + MARGIN
    if total > context_size:
        raise ProviderError(
            f"Apple context window exceeded: {tokens} input + {max_tokens} max_tokens + "
            f"{MARGIN} margin = {total} tokens, but the model window is {context_size}.",
            provider_name="apple",
            is_retryable=False,
            suggestion=(
                "Split the input, shorten instructions, reduce tool definitions or results, "
                "or lower max_tokens."
            ),
        )
