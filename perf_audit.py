#!/usr/bin/env python3
"""
perf_audit.py - read a Unity game's C# files with the Claude API and list
phone-performance problems, using your API credits (including free promotional
credit, which Claude Code itself cannot spend).

It reads files; it never edits them. Output is a Markdown report you read and
decide on.

  1. pip install anthropic
  2. export ANTHROPIC_API_KEY="sk-ant-..."        (the key from your Console)
  3. python3 perf_audit.py ~/FlightSim2026-phone --dry-run     # free: shows the plan and cost
  4. python3 perf_audit.py ~/FlightSim2026-phone --limit 1     # one real file, a few cents
  5. python3 perf_audit.py ~/FlightSim2026-phone               # the full run, capped by --budget

Nothing is sent to the API until step 4.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# ---- Choices (labelled as choices, per the project's rule) -------------------
MODEL = "claude-sonnet-5-5"          # CHOICE: about half the price of Opus; plenty for reading code.
PRICE_IN_PER_M = 2.00                # USD per million input tokens, Sonnet 5.5 list price (Anthropic model table).
PRICE_OUT_PER_M = 10.00              # USD per million output tokens, same source.
CHARS_PER_TOKEN = 3.5                # CHOICE: rough, for the dry-run estimate only. Real usage is read from the API.
MAX_OUTPUT_TOKENS = 4000             # CHOICE: enough for a dozen findings per file.
MAX_FILE_CHARS = 800_000             # CHOICE: ~200k tokens. Bigger files are SKIPPED and listed, never silently cut.
DEFAULT_LIMIT = 40                   # CHOICE: how many of the highest-scoring files to read.
DEFAULT_BUDGET_USD = 15.0            # CHOICE: stop before spending more than this. Your credit is about $94.

# How suspicious a file looks, from cheap text patterns. A CHOICE: it only decides
# which files are read first. The model, not these patterns, decides what is wrong.
SIGNALS = [
    (r"\bvoid\s+(Update|LateUpdate|FixedUpdate|OnGUI)\s*\(", 6),
    (r"new\s+MaterialPropertyBlock\s*\(", 5),
    (r"new\s+GUIStyle\s*\(", 5),
    (r"\b(GetComponent|GetComponentInChildren|FindObjectOfType|FindObjectsOfType|GameObject\.Find|Camera\.main)\b", 4),
    (r"\.(ReadPixels|GetPixel|GetPixels|Apply)\s*\(", 5),
    (r"\.(Select|Where|ToList|ToArray|OrderBy|Any|First)\s*\(", 3),
    (r"\bstring\.Format\s*\(|\$\"", 2),
    (r"\bnew\s+(List|Dictionary|HashSet)<", 2),
    (r"\bnew\s+\w+(\[\]|\[[^\]]+\])", 2),
    (r"\bDebug\.Log", 1),
]

SYSTEM = """You are a Unity mobile-performance reviewer for a flight simulator called \
Flights of Fantasy (Unity 6, URP, targets phones).

Rules of the project you must respect:
- "Derive, don't tune": every number is cited or labelled a choice. Do not invent figures.
- The game must not look worse on any device. Say whether each fix could change pixels.
- SimCore (a separate assembly) has no UnityEngine; only the Game assembly is shown to you.

You are shown ONE file, with line numbers. Find real, specific performance problems that
cost milliseconds on a phone: per-frame allocations (new objects, string building, LINQ,
boxing, closures), synchronous GPU stalls, calls that should be cached (GetComponent, Find,
Camera.main), work done every frame that could run at a lower rate, MaterialPropertyBlock
use that breaks the SRP Batcher, needless redraw, and so on.

Be honest and conservative:
- Only report what you can see in THIS file. Quote the exact line and give its line number.
- If a cost depends on how often something is called and the file does not show that, say so
  and mark confidence "low". Do not guess frequencies.
- If the file has no real problem, reply with exactly: NO FINDINGS
- Never claim something is absent from the project; you can only see this file.

For each finding use exactly this format:

### <short title>
- **Where:** line <n> - `<the line, trimmed>`
- **Problem:** <what is wrong and when it runs>
- **Cost:** <GC alloc per call, CPU, or GPU - qualitative unless the code gives a number>
- **Fix:** <the smallest safe change>
- **Could it change how it looks?** no / maybe / yes - <one sentence>
- **Confidence:** high / medium / low - <why>
"""


def score(text):
    total = 0
    for pattern, weight in SIGNALS:
        total += weight * len(re.findall(pattern, text))
    return total


def numbered(text):
    return "\n".join(f"{i:5d}| {line}" for i, line in enumerate(text.splitlines(), 1))


def estimate_cost(chars):
    tokens_in = chars / CHARS_PER_TOKEN + 700           # 700 = the system prompt
    tokens_out = MAX_OUTPUT_TOKENS * 0.4                # CHOICE: most files use well under the cap
    return tokens_in, (tokens_in * PRICE_IN_PER_M + tokens_out * PRICE_OUT_PER_M) / 1e6


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", help="path to the Unity project (the folder that contains Assets/)")
    ap.add_argument("--dir", default="Assets/Game", help="folder inside the repo to read (default Assets/Game)")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="read at most this many files, highest score first")
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET_USD, help="stop before spending more than this many dollars")
    ap.add_argument("--skip", default="CheckRunner", help="comma-separated name fragments to leave out "
                    "(default: CheckRunner, a developer test tool that is not part of a phone flight)")
    ap.add_argument("--out", default="perf-audit", help="folder for the report and the per-file results")
    ap.add_argument("--dry-run", action="store_true", help="show the plan and an estimated cost; call nothing")
    args = ap.parse_args()

    root = Path(args.repo).expanduser() / args.dir
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")

    files, skipped = [], []
    leave_out = [s.strip() for s in args.skip.split(",") if s.strip()]
    for p in sorted(root.rglob("*.cs")):
        if any(s in p.name for s in leave_out):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            skipped.append((p, f"unreadable: {e}"))
            continue
        if len(text) > MAX_FILE_CHARS:
            skipped.append((p, f"too large ({len(text):,} chars)"))
            continue
        s = score(text)
        if s > 0:
            files.append((s, p, text))
    files.sort(key=lambda t: -t[0])
    chosen = files[: args.limit]

    total_chars = sum(len(t) for _, _, t in chosen)
    _, est = estimate_cost(total_chars)
    print(f"{len(files)} files have at least one signal; reading the top {len(chosen)} (limit {args.limit}).")
    print(f"Estimated cost: about ${est:.2f} (a rough guess; the real figure is printed as it runs).")
    print(f"Budget cap: ${args.budget:.2f}. Skipped files: {len(skipped)}.")
    for s, p, t in chosen[:15]:
        print(f"  score {s:5d}  {len(t):>8,} chars  {p.relative_to(root)}")
    if len(chosen) > 15:
        print(f"  ... and {len(chosen) - 15} more")
    for p, why in skipped:
        print(f"  SKIPPED {p.relative_to(root)}: {why}")

    if args.dry_run:
        print("\nDry run: nothing was sent to the API.")
        return

    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set. Run: export ANTHROPIC_API_KEY=\"sk-ant-...\"")
    try:
        import anthropic
    except ImportError:
        sys.exit("The anthropic package is missing. Run: pip install anthropic")

    client = anthropic.Anthropic(max_retries=4)
    out = Path(args.out)
    (out / "files").mkdir(parents=True, exist_ok=True)

    spent = 0.0
    findings_total = 0
    for n, (s, p, text) in enumerate(chosen, 1):
        rel = str(p.relative_to(root))
        cache = out / "files" / (re.sub(r"[^A-Za-z0-9_.-]", "_", rel) + ".json")
        if cache.exists():
            print(f"[{n}/{len(chosen)}] {rel}: already done, skipping")
            continue

        _, est_one = estimate_cost(len(text))
        if spent + est_one > args.budget:
            print(f"Stopping: the next file could take the total past the ${args.budget:.2f} budget (spent ${spent:.2f}).")
            break

        print(f"[{n}/{len(chosen)}] {rel} ...", end=" ", flush=True)
        t0 = time.time()
        try:
            resp = client.messages.create(
                model=MODEL,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=SYSTEM,
                messages=[{"role": "user", "content": f"File: {rel}\n\n{numbered(text)}"}],
                # Effort is a top-level output_config setting; sent via extra_body so any SDK version accepts it.
                extra_body={"output_config": {"effort": "medium"}},  # CHOICE: medium, to keep cost down
            )
        except anthropic.APIConnectionError as e:
            print(f"network problem, skipped ({e})")
            continue
        except anthropic.APIStatusError as e:
            print(f"\nThe API refused the request ({e.status_code}): {e.message}")
            print("If this mentions credit, check which organization the key belongs to.")
            break

        cost = (resp.usage.input_tokens * PRICE_IN_PER_M + resp.usage.output_tokens * PRICE_OUT_PER_M) / 1e6
        spent += cost
        reply = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        if resp.stop_reason == "refusal":
            reply = "(the model declined to answer this file)"
        elif resp.stop_reason == "max_tokens":
            reply += "\n\n(OUTPUT CUT OFF at the token limit: there may be more findings.)"
        count = 0 if reply == "NO FINDINGS" else reply.count("\n### ") + (1 if reply.startswith("### ") else 0)
        findings_total += count
        cache.write_text(json.dumps({"file": rel, "score": s, "cost": cost, "reply": reply}, indent=1), encoding="utf-8")
        print(f"{count} finding(s), ${cost:.3f}, {time.time() - t0:.0f}s (total ${spent:.2f})")

    # Assemble the report from everything saved, including earlier runs.
    parts = ["# Performance audit\n",
             f"Model `{MODEL}`. Each finding is **a claim to check against the code**, not a fact: "
             "the model saw one file at a time and could not measure anything.\n"]
    done = []
    for f in sorted((out / "files").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        done.append(d)
    done.sort(key=lambda d: -d["score"])
    for d in done:
        if d["reply"] == "NO FINDINGS":
            continue
        parts.append(f"\n---\n\n## {d['file']}\n\n{d['reply']}\n")
    clean = [d["file"] for d in done if d["reply"] == "NO FINDINGS"]
    if clean:
        parts.append("\n---\n\n## Files with no findings\n\n" + "\n".join(f"- {c}" for c in clean) + "\n")
    if skipped:
        parts.append("\n## Skipped files\n\n" + "\n".join(f"- {p.relative_to(root)}: {why}" for p, why in skipped) + "\n")
    report = out / "perf-audit-report.md"
    report.write_text("\n".join(parts), encoding="utf-8")
    print(f"\nSpent ${spent:.2f} this run. {findings_total} new finding(s). Report: {report}")


if __name__ == "__main__":
    main()
