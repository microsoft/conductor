Fix Claude model discovery and cost reporting: `claude-agent-sdk` lists resolved
model IDs and effort levels without sending a prompt; both Claude providers
price reported 1-hour cache writes separately when a rate is available. Doctor
and Fleet now explain direct Claude connection failures without exposing keys.
Interrupted model probes can be retried, and invalid cache counts cannot break
checkpoint restore. Model probes now retain ownership of the CLI until cleanup
is confirmed, including when cancelled during startup or shutdown.
