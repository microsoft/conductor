The `openai` provider now accepts `runtime.provider.headers` and sends them
on every request, so an OpenAI-compatible gateway can tag or group a run's
requests (for example by a run ID from `${...}` interpolation).
