OpenAI and Claude retries now respect the server's minimum wait after HTTP
429, or skip the retry if the wait exceeds five minutes. Copilot reports the
HTTP status and error codes supplied by its SDK without changing its backoff.
