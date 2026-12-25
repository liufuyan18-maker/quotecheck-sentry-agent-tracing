# QuoteCheck Agent — Sentry Agent Tracing demo

A China sourcing quote-verification agent traced with Sentry manual `gen_ai` spans.
Built for the Sentry Agent Tracing Challenge on DEV by liu_roy.

Given a buyer request (2000× USB-C cable, target ≤ $0.85/pc), the agent plans,
searches supplier quotes, converts CNY→USD, checks MOQ/certs, and writes a verdict.

Two modes show a real bug and its fix:

- `--mode buggy`: full 200-row catalog stuffed into every prompt + a hallucinated
  `live_fx_rate` tool call that errors. ~29,925 input tokens.
- `--mode fixed`: 5-row shortlist only, real tools. ~536 input tokens.
- Same verdict either way — 55.8× token difference, visible only in the traces.

Honesty note: the model is a deterministic local planner so anyone can run this
with zero API keys and zero cost. Tool calls, latency, token accounting
(estimated from actual prompt text, ~4 chars/token) and every Sentry span are real.

## Run

```bash
pip install -r requirements.txt
python agent.py --mode both                        # local span recording to traces/
SENTRY_DSN=<your-dsn> python agent.py --mode both  # send traces to your Sentry project
SENTRY_DSN=<your-dsn> python run_and_verify.py     # same, plus prints Sentry HTTP responses
```

Then open Sentry → Explore → Agents / Conversations
(`quotecheck-buggy-demo` vs `quotecheck-fixed-demo`).
