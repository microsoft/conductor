**Cost of replaced attempts**: when a dialog, or a restart after an interrupt,
runs an agent again, the tokens and cost of the earlier attempt now stay in the
usage summary and count toward `budget_usd`. Previously only the last attempt
was counted, so a workflow with `budget_mode: enforce` can now stop earlier
than before at the same budget.
