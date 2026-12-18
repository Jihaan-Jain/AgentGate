# ADR-0004: Streaming and trace capture

- **Status:** Accepted
- **Date:** 2026-12-19

## Context
Agents mostly use `stream: true`. The gateway must not add noticeable latency, must
record a full trace (content, tool calls, usage, TTFT), and must behave predictably when the
upstream stream breaks or the client disconnects.

## Options rejected
- **Buffer the whole response, then send it:** Simple, but it destroys TTFT and breaks agent UX.
- **Store every raw chunk:** Perfect fidelity, but it means 100s of rows per call and a large DB
  for little debugging value.
- **Synchronous DB write before the stream closes:** Couples client latency to disk I/O.

## Decision
- **Tee:** An async generator forwards each upstream SSE line to the client immediately
  while an accumulator assembles content, tool-call deltas, finish reason and usage.
- **Usage:** Request `stream_options.include_usage` from OpenAI-compatible providers.
  If no usage arrives, estimate it as chars/4 and mark `token_source=estimated`. We don't
  depend on tiktoken.
- **Tolerant parsing:** Skip blank or comment lines. A chunk that isn't valid JSON → emit an SSE
  `error` event, close, and record `stream_error` with the partial content.
- **Timeouts:** connect, first-token and idle-between-chunks, all set per provider in YAML.
- **Capture:** One step record is built in memory and enqueued to the recorder in a
  `finally` block, so it's written on success, error and client cancellation alike.
- Optional `trace.raw_chunks: true` keeps the raw chunks for debugging providers (off by default).

## Consequences
- The client sees upstream tokens with only parse overhead added.
- The trace reflects what the client received, including partial output on failure.
- Estimated token counts can be off by about ±20%. The UI and budgets flag `estimated`.
