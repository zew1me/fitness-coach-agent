# Upstream attribution

- **OpenAI Agents SDK for JavaScript** — <https://github.com/openai/openai-agents-js>;
  reviewed the installed `@openai/agents-core` release `0.22.0` (MIT). Verified
  that function tool results carry the originating call ID and tool name. The
  Banister fallback uses this existing event contract to match results to calls.
  No SDK code was copied or modified; SDK execution, error handling, and
  serialization were not reimplemented.
