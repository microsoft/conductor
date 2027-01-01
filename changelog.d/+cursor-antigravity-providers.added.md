Added experimental Cursor CLI (`cursor`) and Antigravity CLI (`antigravity`)
providers with streaming, session continuity, and opt-in permission escalation.
Antigravity defaults to its CLI Default mode (honoring saved grants); explicit
`agy_mode: plan` is read-only. Headless tool denials without output now fail.
Authored `tools: []` is refused because both CLIs retain read-only tools.
Gemini API list prices and Cursor model aliases now provide cost estimates.
