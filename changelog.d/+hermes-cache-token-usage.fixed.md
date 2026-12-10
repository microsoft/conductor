The `hermes` provider now reports `input_tokens` including cached prompt tokens
and passes through the cache read/write counts, so token totals and cost are no
longer understated when prompt caching is active.
