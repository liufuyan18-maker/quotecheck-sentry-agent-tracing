#!/usr/bin/env python3
"""QuoteCheck Agent — a China sourcing quote-verification agent, traced with Sentry.

Task: given a buyer request (product, qty, target USD price), the agent
  1. plans (model call),
  2. looks up supplier quotes (tool),
  3. converts CNY->USD (tool),
  4. checks MOQ / risk flags (tool),
  5. writes a verdict (model call).

Two modes demonstrate a real bug and its fix:
  --mode buggy : planner stuffs the FULL 200-row supplier catalog into every
                 prompt and calls a hallucinated tool `live_fx_rate`
                 (does not exist) before falling back. Token burn + error span.
  --mode fixed : planner sends a 5-row shortlist summary, uses the real
                 `fx_rate` tool once and caches it.
  --mode both  : run both, print comparison, write traces/*.json

Honesty note: the "model" is a deterministic local planner so anyone can run
this with zero API keys and zero cost. Tool calls, latency (really slept and
measured), token accounting (estimated from actual prompt text, ~4 chars/token)
and every Sentry span are real. Set SENTRY_DSN to send spans to Sentry;
without it, spans are recorded locally to traces/.
"""
import argparse, json, os, time

import sentry_sdk

MODEL = "quotecheck-planner-1"
CATALOG = [
    {"supplier": f"Shenzhen Factory {i:03d}", "product": "USB-C cable 1m braided",
     "price_cny": round(4.2 + (i % 37) * 0.11, 2), "moq": 500 + (i % 10) * 500,
     "lead_days": 7 + i % 14, "certs": ["CE", "RoHS"] if i % 3 else ["RoHS"],
     "notes": "OEM packaging, carton 200pcs, " + "sample available. " * 6}
    for i in range(200)
]
FX = {"USD_CNY": 7.18}  # cached reference rate, labelled as such in output


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


# ---------------- tools (real, local) ----------------
def search_quotes(product: str, limit: int):
    time.sleep(0.05)
    rows = [r for r in CATALOG if product.lower() in r["product"].lower()]
    return sorted(rows, key=lambda r: r["price_cny"])[:limit]


def fx_rate(pair: str):
    time.sleep(0.03)
    if pair not in FX:
        raise KeyError(f"unknown pair {pair}")
    return {"pair": pair, "rate": FX[pair], "source": "cached reference"}


def check_moq(supplier: str, qty: int):
    time.sleep(0.02)
    row = next(r for r in CATALOG if r["supplier"] == supplier)
    return {"supplier": supplier, "moq": row["moq"], "qty": qty,
            "ok": qty >= row["moq"], "certs": row["certs"]}


TOOLS = {"search_quotes": search_quotes, "fx_rate": fx_rate, "check_moq": check_moq}
TOOL_DEFS = json.dumps([
    {"name": "search_quotes", "description": "Find supplier quotes by product"},
    {"name": "fx_rate", "description": "Cached CNY/USD reference rate"},
    {"name": "check_moq", "description": "Check MOQ and certs for a supplier"},
])

# ---------------- local span recorder (mirror of Sentry spans) ----------------
RECORDED = []


def span(name, op, attrs, fn):
    t0 = time.time()
    rec = {"name": name, "op": op, "attributes": dict(attrs), "status": "ok"}
    try:
        with sentry_sdk.start_span(name=name, attributes={"sentry.op": op, **attrs}) as s:
            out = fn(s)
        rec["duration_ms"] = round((time.time() - t0) * 1000)
        RECORDED.append(rec)
        return out
    except Exception as e:
        rec.update(status="error", error_type=type(e).__name__,
                   duration_ms=round((time.time() - t0) * 1000))
        RECORDED.append(rec)
        raise


def model_call(step, prompt, reply, latency=0.12):
    def run(s):
        time.sleep(latency)
        s.set_attribute("gen_ai.usage.input_tokens", est_tokens(prompt))
        s.set_attribute("gen_ai.usage.output_tokens", est_tokens(reply))
        s.set_attribute("gen_ai.output.messages",
                        json.dumps([{"role": "assistant",
                                     "parts": [{"type": "text", "content": reply}]}]))
        return reply
    return span(f"chat {MODEL}", "gen_ai.chat", {
        "gen_ai.operation.name": "chat", "gen_ai.provider.name": "local",
        "gen_ai.request.model": MODEL, "gen_ai.agent.name": "QuoteCheck",
        "gen_ai.system_instructions": "You verify China supplier quotes. Never invent tools.",
        "gen_ai.input.messages": json.dumps(
            [{"role": "user", "parts": [{"type": "text", "content": prompt}]}]),
        "gen_ai.tool.definitions": TOOL_DEFS,
        "quotecheck.step": step,
    }, run)


def tool_call(name, args):
    def run(s):
        try:
            result = TOOLS[name](**args)
        except KeyError as e:
            s.set_attribute("error.type", "KeyError")
            raise
        s.set_attribute("gen_ai.tool.call.result", json.dumps(result)[:2000])
        return result
    return span(f"execute_tool {name}", "gen_ai.execute_tool", {
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
        "gen_ai.tool.call.arguments": json.dumps(args),
    }, run)


def run_agent(mode: str):
    RECORDED.clear()
    sentry_sdk.new_trace()
    try:
        sentry_sdk.ai.set_conversation_id(f"quotecheck-{mode}-demo")
    except Exception:
        pass
    task = "Buyer wants 2000x USB-C cable 1m braided, target <= $0.85/pc landed-ish. Verify best quote."
    stats = {"mode": mode, "model_calls": 0, "tool_calls": 0, "tool_errors": 0}

    def body(root):
        # 1) plan
        if mode == "buggy":
            context = json.dumps(CATALOG)  # BUG: full catalog in every prompt
        else:
            context = json.dumps(search_quotes("USB-C cable", 5))  # shortlist only
        plan_prompt = f"Task: {task}\nCatalog context:\n{context}\nPlan tool calls."
        model_call("plan", plan_prompt,
                   "Plan: search_quotes -> fx_rate -> check_moq -> verdict.")
        stats["model_calls"] += 1

        # 2) quotes
        quotes = tool_call("search_quotes", {"product": "USB-C cable", "limit": 5})
        stats["tool_calls"] += 1
        best = quotes[0]

        # 3) FX — buggy mode hallucinates a tool that does not exist
        if mode == "buggy":
            try:
                tool_call("live_fx_rate", {"pair": "USD_CNY"})
            except KeyError:
                stats["tool_errors"] += 1
            stats["tool_calls"] += 1
        fx = tool_call("fx_rate", {"pair": "USD_CNY"})
        stats["tool_calls"] += 1
        usd = round(best["price_cny"] / fx["rate"], 3)

        # 4) MOQ / certs
        moq = tool_call("check_moq", {"supplier": best["supplier"], "qty": 2000})
        stats["tool_calls"] += 1

        # 5) verdict — buggy mode re-stuffs the catalog again
        verdict_prompt = (f"Task: {task}\nBest: {json.dumps(best)} = ${usd} "
                          f"(FX {fx['rate']} {fx['source']}), MOQ check {json.dumps(moq)}.")
        if mode == "buggy":
            verdict_prompt += "\nCatalog context:\n" + json.dumps(CATALOG)
        verdict = (f"Best quote {best['supplier']}: CNY {best['price_cny']} = ${usd}/pc "
                   f"at cached FX {fx['rate']}; MOQ {moq['moq']} "
                   f"{'OK' if moq['ok'] else 'NOT MET'} for 2000 pcs; "
                   f"certs {', '.join(moq['certs'])}. "
                   f"{'Within' if usd <= 0.85 else 'Above'} $0.85 target before freight.")
        model_call("verdict", verdict_prompt, verdict)
        stats["model_calls"] += 1
        root.set_attribute("gen_ai.output.messages", json.dumps(
            [{"role": "assistant", "parts": [{"type": "text", "content": verdict}]}]))
        return verdict

    verdict = span("invoke_agent QuoteCheck", "gen_ai.invoke_agent", {
        "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "QuoteCheck",
        "gen_ai.input.messages": json.dumps(
            [{"role": "user", "parts": [{"type": "text", "content": task}]}]),
        "quotecheck.mode": mode,
    }, body)

    stats["input_tokens"] = sum(r["attributes"].get("gen_ai.usage.input_tokens", 0)
                                if False else 0 for r in RECORDED)
    # token totals from chat spans (recorded via prompt length recompute below)
    stats["spans"] = len(RECORDED)
    stats["verdict"] = verdict
    return stats, list(RECORDED)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["buggy", "fixed", "both"], default="both")
    args = ap.parse_args()

    dsn = os.environ.get("SENTRY_DSN")
    sentry_sdk.init(dsn=dsn, traces_sample_rate=1.0,
                    release="quotecheck@0.1.0")
    print("Sentry:", "DSN set, sending traces" if dsn else "no DSN, local recording only")

    modes = ["buggy", "fixed"] if args.mode == "both" else [args.mode]
    results = {}
    for mode in modes:
        stats, spans = run_agent(mode)
        # recompute token totals from recorded chat span prompts
        in_tok = out_tok = 0
        for r in spans:
            if r["op"] == "gen_ai.chat":
                msgs = json.loads(r["attributes"]["gen_ai.input.messages"])
                in_tok += est_tokens(msgs[0]["parts"][0]["content"])
        stats["input_tokens_est"] = in_tok
        results[mode] = stats
        os.makedirs("traces", exist_ok=True)
        with open(f"traces/trace-{mode}.json", "w") as f:
            json.dump({"stats": stats, "spans": spans}, f, indent=2)
        print(f"\n[{mode}] spans={stats['spans']} model_calls={stats['model_calls']} "
              f"tool_calls={stats['tool_calls']} tool_errors={stats['tool_errors']} "
              f"input_tokens~{in_tok}")
        print(" verdict:", stats["verdict"])

    if len(results) == 2:
        b, f = results["buggy"]["input_tokens_est"], results["fixed"]["input_tokens_est"]
        print(f"\nToken burn: buggy ~{b} vs fixed ~{f} input tokens "
              f"({b / max(f,1):.1f}x) for the identical verdict.")
    sentry_sdk.flush(timeout=5)


if __name__ == "__main__":
    main()
