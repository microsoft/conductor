`for_each` groups can use [`failure_mode: collect_errors`](docs/dynamic-parallel.md#collect_errors)
to route to a report or fallback even when every item fails recoverably.
Configuration and template errors still stop the run.
