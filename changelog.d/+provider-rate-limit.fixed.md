OpenAI and Claude retries now respect the server's minimum wait after HTTP
429. The wait honors agent and workflow timeouts and can be interrupted
without sending a new request. Copilot reports the HTTP status and error codes
supplied by its SDK without changing its backoff.
