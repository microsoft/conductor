Pass boolean and null `input_mapping` values to a sub-workflow as native
values. A rendered `False` or `None` reached the child as text and counted as
true there. Text values such as `"None"` stay text.
