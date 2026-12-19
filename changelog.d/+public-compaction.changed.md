**Claude and OpenAI context compaction:** If Conductor cannot estimate the
context size, it now warns and skips compaction for that request instead of
using a fallback estimate. It tries again on the next request. When too few
requests remain to start a summary, it trims older history without spending
a model request.
