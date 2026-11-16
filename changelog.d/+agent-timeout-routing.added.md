Add opt-in `on_timeout: {to: step}` routing for sequential root-workflow agents,
with drained cancellation, separate durable timeout evidence, and a required
next-step checkpoint. Agents without the field still fail the workflow on timeout.
Preserve timeout recovery across managed-workspace cleanup and resume, and align
Agency adapters with the managed-workspace provider contract without enabling it.
