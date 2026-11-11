"""Tail a session's event stream from the gateway and print a compact view.
usage: python dev/watch_events.py <sid> [--url http://localhost:8310] """
import argparse, json, os, sys
import httpx

ap = argparse.ArgumentParser()
ap.add_argument("sid")
ap.add_argument("--url", default=os.environ.get("GATEWAY_URL", "http://localhost:8080"))
ap.add_argument("--token", default=os.environ.get("EVENTS_TOKEN", ""))
ap.add_argument("--once", action="store_true", help="print history and exit")
a = ap.parse_args()

def show(ev):
    if ev.get("type") != "llm_call":
        print(f"#{ev['seq']} {ev.get('type')} {ev}"); return
    msgs = ev["request"]["messages"] or []
    tools = [t["name"] for t in ev["request"].get("tools") or []]
    u = ev.get("usage") or {}
    print(f"#{ev['seq']} llm_call status={ev['status']} model={ev['model']} "
          f"{ev['latency_ms']}ms msgs={len(msgs)} tools={tools} "
          f"in={u.get('input_tokens')} out={u.get('output_tokens')}")
    for b in (ev.get("response") or {}).get("content", []):
        if b["type"] == "text":
            print(f"    text: {b['text'][:160]!r}")
        elif b["type"] == "tool_use":
            print(f"    tool_use {b['name']}: {json.dumps(b['input'], ensure_ascii=False)[:160]}")
    if ev.get("error"):
        print(f"    error: {json.dumps(ev['error'], ensure_ascii=False)[:300]}")
    sys.stdout.flush()

url = f"{a.url}/events/{a.sid}"
with httpx.stream("GET", url, headers={"Authorization": f"Bearer {a.token}"}, timeout=None) as r:
    r.raise_for_status()
    for line in r.iter_lines():
        if line.startswith("data: "):
            show(json.loads(line[6:]))
        elif a.once and line.startswith(": keepalive"):
            break
