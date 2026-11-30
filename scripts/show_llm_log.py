"""Read the LLM request log (needs LLM_LOG=true on the backend; file: <data dir>/llm_log.jsonl).

  .venv/bin/python scripts/show_llm_log.py                 # the last 20 entries, one block each
  .venv/bin/python scripts/show_llm_log.py --conv <id>     # one conversation (the id is in the chat URL / messages API)
  .venv/bin/python scripts/show_llm_log.py --last 5 --full # include system prompts and every message sent to the model
  .venv/bin/python scripts/show_llm_log.py --file path     # another file, e.g. a copy of llm_log.jsonl.1

Read-only. The log holds your documents' text: do not share it."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
from app.config import get_settings  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--file")
ap.add_argument("--conv")
ap.add_argument("--last", type=int, default=20)
ap.add_argument("--full", action="store_true", help="show system prompts and all messages, not just the last message")
a = ap.parse_args()
path = Path(a.file) if a.file else get_settings().tripmate_data_dir / "llm_log.jsonl"
if not path.exists():
    raise SystemExit(f"{path} not found. Start the backend with LLM_LOG=true (one line in .env), then ask a question.")
rows = [json.loads(x) for x in path.read_text(encoding="utf8").splitlines() if x.strip()]
if a.conv:
    rows = [r for r in rows if r.get("conversation_id") == a.conv]
rows = rows[-a.last:]


def short(s, n=300):
    s = str(s).replace("\n", " ")
    return s if len(s) <= n else s[:n] + "..."


for r in rows:
    head = f"{r['ts'][11:23]}  {r.get('conversation_id', '-'):<12} {r.get('agent') or '-':<10}"
    if r["kind"] == "tool":
        print(f"{head} TOOL {r['name']}({short(json.dumps(r['args']), 160)}) ok={r['ok']}{' (prefetched)' if r.get('prefetched') else ''}")
        print(f"    result: {short(r['result'], 400 if not a.full else 4000)}")
    else:
        print(f"{head} LLM  model={r.get('model')} {r['seconds']}s tools_offered={r['tools_offered']}"
              f"{' FORCED=' + r['force_tool'] if r.get('force_tool') else ''}{'  ERROR: ' + r['error'] if r.get('error') else ''}")
        if a.full:
            print(f"    system: {r['system']}")
            for m in r["messages"]:
                print(f"    message: {m}")
        elif r["messages"]:
            print(f"    last message sent: {short(r['messages'][-1], 300)}")
        print(f"    reply: {short(r['reply_text'], 600 if not a.full else 6000) or '(no text)'}")
        for c in r["reply_tool_calls"]:
            print(f"    tool call: {c['name']}({short(json.dumps(c['input']), 200)})")
    print()
