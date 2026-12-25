#!/usr/bin/env python3
"""Run QuoteCheck buggy+fixed and verify envelopes reach Sentry (HTTP status)."""
import json, os, time
from datetime import datetime, timezone

import sentry_sdk
from sentry_sdk.transport import HttpTransport

import agent

RESPONSES = []
_orig_handle = HttpTransport._handle_response


def recording_handle(self, response, envelope):
    body = getattr(response, "data", getattr(response, "content", b""))
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    RESPONSES.append({"status": response.status, "body": str(body)[:500]})
    return _orig_handle(self, response, envelope)


HttpTransport._handle_response = recording_handle


def main():
    dsn = os.environ["SENTRY_DSN"]
    sentry_sdk.init(dsn=dsn, traces_sample_rate=1.0, release="quotecheck@0.1.0")
    results = {}
    for mode in ["buggy", "fixed"]:
        stats, spans = agent.run_agent(mode)
        in_tok = sum(
            agent.est_tokens(json.loads(r["attributes"]["gen_ai.input.messages"])[0]["parts"][0]["content"])
            for r in spans if r["op"] == "gen_ai.chat"
        )
        stats["input_tokens_est"] = in_tok
        results[mode] = stats
        os.makedirs("traces", exist_ok=True)
        with open(f"traces/trace-{mode}.json", "w") as f:
            json.dump({"stats": stats, "spans": spans}, f, indent=2)
        print(f"[{mode}] spans={stats['spans']} tool_errors={stats['tool_errors']} input_tokens~{in_tok}")
        print(" verdict:", stats["verdict"])
    sentry_sdk.flush(timeout=30)
    time.sleep(2)
    log = {
        "ran_at_utc": datetime.now(timezone.utc).isoformat(),
        "project_id": "4512660489109504",
        "results": results,
        "sentry_http_responses": RESPONSES,
    }
    with open("traces/run-log.json", "w") as f:
        json.dump(log, f, indent=2)
    print("Sentry HTTP responses:", json.dumps(RESPONSES, indent=2))
    ok = RESPONSES and all(200 <= r["status"] < 300 for r in RESPONSES)
    print("DELIVERY:", "OK" if ok else "NOT CONFIRMED")


if __name__ == "__main__":
    main()
