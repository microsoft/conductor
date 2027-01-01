Fix Claude model discovery and cost reporting: `claude-agent-sdk` lists resolved
model IDs and effort levels without sending a prompt; both Claude providers
price reported 1-hour cache writes separately when a rate is available. Doctor
and Fleet now explain direct Claude connection failures without exposing keys.
