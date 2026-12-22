**JSON output extraction**: fixed `parse_json_output` and
`CopilotProvider._extract_json` to strip leading `<think>` blocks and extract
JSON with `raw_decode` so trailing prose or preceding braces no longer cause
parsing failures, while still rejecting truncated or malformed outer payloads.
