#!/usr/bin/env python3
"""
perf_audit.py - read a Unity game with the Claude API and list phone-performance
problems, using your API credits (including free promotional credit, which Claude
Code itself cannot spend).

It only reads files. It never edits them. Output is Markdown reports you read.

Three kinds of reading ("modes"):
  source    C# files under Assets/Game, one at a time        (what you ran before)
  shaders   .shader / .hlsl files, one at a time             (per-pixel cost, SRP Batcher)
  settings  render pipeline + quality + build settings, plus a summary of how every
            texture, model and sound is imported (Read/Write, mipmaps, compression)
  all       settings, then shaders, then source

  1. pip install anthropic
  2. export ANTHROPIC_API_KEY="sk-ant-..."
  3. python3 perf_audit.py ~/FlightSim2026-phone --mode settings --dry-run   # free
  4. python3 perf_audit.py ~/FlightSim2026-phone --mode settings             # about 10 cents
  5. python3 perf_audit.py ~/FlightSim2026-phone --mode shaders --dry-run    # free
  6. python3 perf_audit.py ~/FlightSim2026-phone --mode shaders

Nothing is sent to the API without --dry-run being left off. Results are saved per
file, so stopping and restarting never charges twice for the same file.
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

# ---- Choices (labelled as choices, per the project's rule) -------------------
MODEL = "claude-sonnet-5-5"          # CHOICE: about half the price of Opus; plenty for reading code.
PRICE_IN_PER_M = 2.00                # USD per million input tokens, Sonnet 5.5 list price (Anthropic model table).
PRICE_OUT_PER_M = 10.00              # USD per million output tokens, same source.
CHARS_PER_TOKEN = 3.5                # CHOICE: rough, for the dry-run estimate only. Real usage is read from the API.
MAX_OUTPUT_TOKENS = 4000             # CHOICE: enough for a dozen findings per file.
SETTINGS_OUTPUT_TOKENS = 6000        # CHOICE: the settings reply covers many separate files.
MAX_FILE_CHARS = 800_000             # CHOICE: ~200k tokens. Bigger files are SKIPPED and listed, never silently cut.
DEFAULT_LIMIT = {"source": 40, "shaders": 100}   # CHOICE: how many of the highest-scoring files to read.
DEFAULT_SKIP = {"source": "CheckRunner",         # a developer test tool, not part of a phone flight
                "shaders": "Atmospherics,WeatherMaker"}   # third-party packages, not this project's own shaders
DEFAULT_BUDGET_USD = 15.0            # CHOICE: stop before spending more than this. Your credit is about $94.

# ---- What the model is told --------------------------------------------------
FINDING_FORMAT = """For each finding use exactly this format:

### <short title>
- **Where:** <file and line, or file and setting name> - `<the exact line or key: value, trimmed>`
- **Problem:** <what is wrong and when it costs>
- **Cost:** <GC alloc, CPU, GPU, bandwidth or memory - qualitative unless the text gives a number>
- **Fix:** <the smallest safe change>
- **Could it change how it looks?** no / maybe / yes - <one sentence>
- **Confidence:** high / medium / low - <why>
"""

PROJECT_RULES = """Rules of the project you must respect:
- "Derive, don't tune": every number is cited or labelled a choice. Do not invent figures.
- The game must not look worse on any device. Say whether each fix could change pixels.
- Only report what you can see in the text you are given. Quote the exact line or key.
- If a cost depends on how often something runs, or on a value you cannot see, say so and
  mark confidence "low". Never claim something is absent from the project.
- Never decode packed or hex values unless you are certain what they mean.
- If there is no real problem, reply with exactly: NO FINDINGS
"""

SOURCE_SYSTEM = f"""You are a Unity mobile-performance reviewer for a flight simulator called \
Flights of Fantasy (Unity 6, URP, targets phones).

{PROJECT_RULES}
SimCore (a separate assembly) has no UnityEngine; only the Game assembly is shown to you.

You are shown ONE C# file, with line numbers. Find real, specific performance problems that
cost milliseconds on a phone: per-frame allocations (new objects, string building, LINQ,
boxing, closures), synchronous GPU stalls, calls that should be cached (GetComponent, Find,
Camera.main), work done every frame that could run at a lower rate, MaterialPropertyBlock
use that breaks the SRP Batcher, needless redraw, and so on.

{FINDING_FORMAT}"""

SHADER_SYSTEM = f"""You are a Unity mobile-GPU reviewer for a flight simulator called \
Flights of Fantasy (Unity 6, URP, targets phones: tile-based mobile GPUs, Mali, Adreno, Apple).

{PROJECT_RULES}
You are shown ONE shader file (ShaderLab, HLSL or an included .hlsl), with line numbers. Find
real, specific costs on a phone GPU, for example:
- the CBUFFER named UnityPerMaterial missing or incomplete, which makes the shader
  incompatible with the SRP Batcher (every material becomes its own draw);
- per-fragment work that could be per-vertex: pow, exp, sin/cos, normalize, many texture
  samples, dependent texture reads, loops with many iterations, branches on non-uniform values;
- `float` where `half` would do, on a mobile target;
- discard / clip / alpha-to-coverage (defeats early-Z and tile-based hidden-surface removal),
  and alpha blending that causes overdraw (large transparent surfaces, stacked layers);
- multi_compile / shader_feature lines that multiply variants (more build size, load time and
  first-use compile hitches) when shader_feature or a local keyword would do;
- missing instancing support where objects are drawn in large numbers;
- extra passes (shadow caster, depth, depth-normals) the shader does not need.
Mention an item only if you can point at it in the text.

{FINDING_FORMAT}"""

SETTINGS_SYSTEM = f"""You are a Unity mobile-performance reviewer for a flight simulator called \
Flights of Fantasy (Unity 6, URP, targets phones: tile-based mobile GPUs).

{PROJECT_RULES}
You are shown settings files (Unity YAML) or a machine-made summary of how assets are
imported. These assets may be overridden by code at runtime (for example a phone render-scale
setting or a quality tier picked per device); when a value could be overridden, say so.

Look for settings that cost frame time, bandwidth or memory on a phone, especially ones that
change nothing a player can see. For the pipeline and quality files consider: HDR, MSAA,
render scale, depth texture, opaque texture, shadow distance / cascades / resolution / soft
shadows, additional lights and their shadows, post-processing and renderer features (SSAO,
screen-space effects), SRP Batcher and dynamic batching, GPU instancing, LOD bias and
maximum LOD, texture mip limit, anisotropic filtering, vSync and frame rate, realtime
reflection probes, particle budgets, async upload settings. For build settings consider:
graphics APIs (Vulkan against GLES3, Metal), scripting backend and IL2CPP configuration,
managed stripping level, incremental GC, graphics jobs, multithreaded rendering, texture
compression format.
For the asset-import summary consider: Read/Write enabled (keeps a second CPU copy of the
asset in memory), mipmaps off on textures that are viewed at a distance, textures far larger
than needed, uncompressed textures, missing streaming mipmaps, mesh compression, blend shapes
and animation imported on models that have none, tangents imported where no normal map is
used, audio load types and formats (decompress-on-load of long clips costs memory), and so on.
Name the specific files from the lists you are given.

{FINDING_FORMAT}"""

# How suspicious a file looks, from cheap text patterns. A CHOICE: it only decides which
# files are read first. The model, not these patterns, decides what is wrong.
SOURCE_SIGNALS = [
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
SHADER_SIGNALS = [
    (r"\b(pow|exp|exp2|log|sin|cos|tan|atan2|sqrt|normalize|refract|reflect)\s*\(", 2),
    (r"\b(tex2D|SAMPLE_TEXTURE2D\w*|SAMPLE_TEXTURECUBE\w*|SAMPLE_TEXTURE3D\w*|tex3D)\s*\(", 3),
    (r"\b(discard|clip)\s*\(|AlphaToMask|alphatest", 4),
    (r"#pragma\s+(multi_compile|shader_feature)", 5),
    (r"\bfor\s*\(|\bwhile\s*\(|\[loop\]|\[unroll", 4),
    (r"Blend\s+\w+\s+\w+", 3),
    (r"\bfloat[234]?\b", 1),
]

SETTINGS_FILES = [
    "ProjectSettings/QualitySettings.asset",
    "ProjectSettings/GraphicsSettings.asset",
    "ProjectSettings/TimeManager.asset",
]
# ProjectSettings.asset also holds signing and account details, so only lines whose key
# matches this ALLOW list are sent (plus the indented lines that belong to them).
PROJECT_KEEP = re.compile(
    r"(?i)(scripting|il2cpp|strip|graphicsapi|graphicsjobs|mtrendering|gcincremental|colorspace|"
    r"hdr|architecture|stacktrace|renderingpath|vulkan|metal|framerate|apicompat|defaultscreen|"
    r"resolutionscaling|blittype|texture|etc2|astc|preloadedassets|runinbackground|virtualtexturing|"
    r"gpuskin|skinongpu|vsync|deferred|lightmap|accelerometerfrequency|allowedautorotate|"
    r"useosautorotation|muteotheraudio|androidminsdk|androidtargetsdk|iostargetosversion)")
PROJECT_DENY = re.compile(r"(?i)(keystore|password|alias|teamid|signing|guid|bundleidentifier|"
                          r"applicationidentifier|organization|cloudproject|companyname|productname)")


def score(text, signals):
    return sum(w * len(re.findall(p, text)) for p, w in signals)


def numbered(text):
    return "\n".join(f"{i:5d}| {line}" for i, line in enumerate(text.splitlines(), 1))


def estimate_cost(chars, out_tokens=MAX_OUTPUT_TOKENS):
    tokens_in = chars / CHARS_PER_TOKEN + 900           # 900 = the system prompt, roughly
    tokens_out = out_tokens * 0.4                       # CHOICE: most replies use well under the cap
    return tokens_in, (tokens_in * PRICE_IN_PER_M + tokens_out * PRICE_OUT_PER_M) / 1e6


def count_findings(reply):
    if reply == "NO FINDINGS":
        return 0
    return reply.count("\n### ") + (1 if reply.startswith("### ") else 0)


# ---- Collecting what to read -------------------------------------------------
def collect_files(root, patterns, signals, leave_out):
    files, skipped = [], []
    for pattern in patterns:
        for p in sorted(root.rglob(pattern)):
            rel = str(p.relative_to(root))
            if any(s in rel for s in leave_out):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                skipped.append((rel, f"unreadable: {e}"))
                continue
            if len(text) > MAX_FILE_CHARS:
                skipped.append((rel, f"too large ({len(text):,} chars)"))
                continue
            s = score(text, signals)
            if s > 0:
                files.append((s, rel, text))
    files.sort(key=lambda t: -t[0])
    return files, skipped


def keep_project_settings(text):
    """Keep only the build-performance lines of ProjectSettings.asset (no signing or account data)."""
    out, lines, i = [], text.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*)([A-Za-z_][\w.]*):", line)
        if m and PROJECT_KEEP.search(m.group(2)) and not PROJECT_DENY.search(line):
            indent = len(m.group(1))
            out.append(line)
            i += 1
            while i < len(lines):
                nxt = lines[i]
                stripped = nxt.lstrip()
                child = (len(nxt) - len(stripped)) > indent or stripped.startswith("- ")
                if stripped and child and not PROJECT_DENY.search(nxt):
                    out.append(nxt)
                    i += 1
                elif stripped and child:
                    i += 1
                else:
                    break
        else:
            i += 1
    return "\n".join(out)


def settings_bundle(repo):
    parts = []
    for rel in SETTINGS_FILES:
        p = repo / rel
        if p.is_file():
            parts.append(f"===== {rel} =====\n{p.read_text(encoding='utf-8', errors='replace')}")
    for p in sorted((repo / "Assets/Settings").glob("*.asset")) if (repo / "Assets/Settings").is_dir() else []:
        if "SampleScene" in p.name:
            continue
        parts.append(f"===== Assets/Settings/{p.name} =====\n{p.read_text(encoding='utf-8', errors='replace')}")
    ps = repo / "ProjectSettings/ProjectSettings.asset"
    if ps.is_file():
        parts.append("===== ProjectSettings/ProjectSettings.asset (only the performance-related lines) =====\n"
                     + keep_project_settings(ps.read_text(encoding="utf-8", errors="replace")))
    return "\n\n".join(parts)


# ---- Asset import summary (made locally, free) -------------------------------
def first(text, key, default=None):
    m = re.search(rf"^\s*{re.escape(key)}:\s*(.+?)\s*$", text, re.M)
    return m.group(1) if m else default


def platform_blocks(text):
    """The platformSettings entries of a TextureImporter meta, as small dicts."""
    m = re.search(r"^  platformSettings:\n(.*?)(?=^  [A-Za-z]|\Z)", text, re.M | re.S)
    blocks = []
    if not m:
        return blocks
    for chunk in re.split(r"^  - ", m.group(1), flags=re.M):
        if "buildTarget:" in chunk:
            blocks.append({k: first(chunk, k) for k in
                           ("buildTarget", "maxTextureSize", "textureFormat", "textureCompression",
                            "crunchedCompression", "overridden")})
    return blocks


def mb(n):
    return f"{n / 1e6:.2f} MB"


def import_summary(repo):
    assets = repo / "Assets"
    tex, mod, aud = [], [], []
    for meta in assets.rglob("*.meta"):
        try:
            text = meta.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(meta.relative_to(repo))[:-5]
        src = meta.with_suffix("")
        size = src.stat().st_size if src.is_file() else 0
        if re.search(r"^TextureImporter:", text, re.M):
            blocks = platform_blocks(text)
            default = next((b for b in blocks if b["buildTarget"] == "DefaultTexturePlatform"), {})
            overrides = [f"{b['buildTarget']}:fmt={b['textureFormat']}"
                         for b in blocks if b["buildTarget"] != "DefaultTexturePlatform" and b["overridden"] == "1"]
            tex.append(dict(path=rel, size=size, type=first(text, "textureType"), mips=first(text, "enableMipMap"),
                            readable=first(text, "isReadable"), streaming=first(text, "streamingMipmaps"),
                            maxsize=default.get("maxTextureSize") or first(text, "maxTextureSize"),
                            compression=default.get("textureCompression"), crunch=default.get("crunchedCompression"),
                            overrides=",".join(overrides) or "-"))
        elif re.search(r"^ModelImporter:", text, re.M):
            mod.append(dict(path=rel, size=size, **{k: first(text, k) for k in (
                "isReadable", "meshCompression", "importBlendShapes", "importAnimation", "animationType",
                "importCameras", "importLights", "tangentImportMode", "normalImportMode", "optimizeGameObjects",
                "indexFormat", "weldVertices", "meshOptimizationFlags", "skinWeightsMode")}))
        elif re.search(r"^AudioImporter:", text, re.M):
            aud.append(dict(path=rel, size=size, **{k: first(text, k) for k in (
                "loadType", "compressionFormat", "quality", "sampleRateSetting", "preloadAudioData",
                "forceToMono", "loadInBackground")}))

    def dist(rows, key):
        return ", ".join(f"{k}={v}" for k, v in sorted(Counter(r[key] for r in rows).items(), key=lambda kv: str(kv[0])))

    out = ["Unity import settings, read from the .meta files. Values are Unity's raw numbers.",
           "File sizes are the source file on disk, not the size in memory.\n"]
    # textures
    out.append(f"## TEXTURES: {len(tex)} files, {mb(sum(t['size'] for t in tex))} of source files")
    out.append(f"textureType: {dist(tex, 'type')}  (0 = default, 1 = normal map, 2 = GUI, 8 = sprite)")
    out.append(f"enableMipMap: {dist(tex, 'mips')}   streamingMipmaps: {dist(tex, 'streaming')}   isReadable: {dist(tex, 'readable')}")
    out.append(f"default-platform maxTextureSize: {dist(tex, 'maxsize')}")
    out.append(f"default-platform textureCompression: {dist(tex, 'compression')}  (0 = none, 1 = normal, 2 = high, 3 = low)")
    out.append(f"crunchedCompression: {dist(tex, 'crunch')}   platform overrides present: {sum(1 for t in tex if t['overrides'] != '-')}")
    out.append("\nLargest 25 textures by source-file size:")
    out.append("path | size | type | mips | readable | streaming | maxsize | compression | overrides")
    for t in sorted(tex, key=lambda t: -t["size"])[:25]:
        out.append(f"{t['path']} | {mb(t['size'])} | {t['type']} | {t['mips']} | {t['readable']} | {t['streaming']} | "
                   f"{t['maxsize']} | {t['compression']} | {t['overrides']}")
    risky = [t for t in tex if t["readable"] == "1"]
    out.append(f"\nTextures with isReadable=1 ({len(risky)}):")
    for t in sorted(risky, key=lambda t: -t["size"])[:25]:
        out.append(f"{t['path']} | {mb(t['size'])} | maxsize {t['maxsize']}")
    nomip = [t for t in tex if t["mips"] == "0" and t["type"] in ("0", None)]
    out.append(f"\nDefault-type textures with mipmaps OFF ({len(nomip)}):")
    for t in sorted(nomip, key=lambda t: -t["size"])[:25]:
        out.append(f"{t['path']} | {mb(t['size'])} | maxsize {t['maxsize']}")
    # models
    out.append(f"\n## MODELS: {len(mod)} files, {mb(sum(m['size'] for m in mod))} of source files")
    for key in ("isReadable", "meshCompression", "importBlendShapes", "importAnimation", "animationType",
                "importCameras", "importLights", "tangentImportMode", "normalImportMode", "optimizeGameObjects",
                "indexFormat", "weldVertices", "meshOptimizationFlags", "skinWeightsMode"):
        out.append(f"{key}: {dist(mod, key)}")
    out.append("(meshCompression: 0 = off, 1 = low, 2 = medium, 3 = high. isReadable=1 keeps a CPU copy of the mesh.)")
    out.append("\nLargest 15 models by source-file size:")
    for m in sorted(mod, key=lambda m: -m["size"])[:15]:
        out.append(f"{m['path']} | {mb(m['size'])} | readable {m['isReadable']} | compression {m['meshCompression']} | "
                   f"blendshapes {m['importBlendShapes']} | animation {m['importAnimation']} | tangents {m['tangentImportMode']}")
    risky = [m for m in mod if m["isReadable"] == "1"]
    out.append(f"\nModels with isReadable=1 ({len(risky)}):")
    for m in sorted(risky, key=lambda m: -m["size"])[:20]:
        out.append(f"{m['path']} | {mb(m['size'])}")
    # audio
    out.append(f"\n## AUDIO: {len(aud)} files, {mb(sum(a['size'] for a in aud))} of source files")
    out.append(f"loadType: {dist(aud, 'loadType')}  (0 = decompress on load, 1 = compressed in memory, 2 = streaming)")
    out.append(f"compressionFormat: {dist(aud, 'compressionFormat')}  (0 = PCM, 1 = Vorbis, 2 = ADPCM)")
    out.append(f"preloadAudioData: {dist(aud, 'preloadAudioData')}   forceToMono: {dist(aud, 'forceToMono')}   "
               f"sampleRateSetting: {dist(aud, 'sampleRateSetting')}")
    out.append("\nLargest 15 audio files by source-file size:")
    for a in sorted(aud, key=lambda a: -a["size"])[:15]:
        out.append(f"{a['path']} | {mb(a['size'])} | loadType {a['loadType']} | format {a['compressionFormat']} | "
                   f"mono {a['forceToMono']} | preload {a['preloadAudioData']}")
    return "\n".join(out)


# ---- Talking to the API ------------------------------------------------------
class Stop(Exception):
    """The API refused a request; stop the whole run."""


def ask(client, anthropic, system, content, max_tokens):
    try:
        resp = client.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            # Effort is a top-level output_config setting; sent via extra_body so any SDK version accepts it.
            extra_body={"output_config": {"effort": "medium"}},  # CHOICE: medium, to keep cost down
        )
    except anthropic.APIConnectionError as e:
        print(f"network problem, skipped ({e})")
        return None
    except anthropic.APIStatusError as e:
        print(f"\nThe API refused the request ({e.status_code}): {e.message}")
        print("If this mentions credit, check which organization the key belongs to.")
        raise Stop()
    cost = (resp.usage.input_tokens * PRICE_IN_PER_M + resp.usage.output_tokens * PRICE_OUT_PER_M) / 1e6
    reply = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
    if resp.stop_reason == "refusal":
        reply = "(the model declined to answer this)"
    elif resp.stop_reason == "max_tokens":
        reply += "\n\n(OUTPUT CUT OFF at the token limit: there may be more findings.)"
    return reply, cost


def safe_name(rel):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", rel) + ".json"


def run_items(client, anthropic, items, system, cache_dir, state, budget, redo=False):
    """items: list of (score, rel, text). Saves one JSON per item so a rerun never pays twice."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    for n, (s, rel, text) in enumerate(items, 1):
        cache = cache_dir / safe_name(rel)
        if cache.exists() and not redo:
            print(f"[{n}/{len(items)}] {rel}: already done, skipping")
            continue
        _, est_one = estimate_cost(len(text))
        if state["spent"] + est_one > budget:
            print(f"Stopping: the next item could take the total past the ${budget:.2f} budget "
                  f"(spent ${state['spent']:.2f}).")
            return False
        print(f"[{n}/{len(items)}] {rel} ...", end=" ", flush=True)
        t0 = time.time()
        # Source and shader files get line numbers; settings text is sent as given.
        content = f"File: {rel}\n\n{numbered(text) if s is not None else text}"
        got = ask(client, anthropic, system, content, SETTINGS_OUTPUT_TOKENS if s is None else MAX_OUTPUT_TOKENS)
        if got is None:
            continue
        reply, cost = got
        state["spent"] += cost
        state["findings"] += count_findings(reply)
        cache.write_text(json.dumps({"file": rel, "score": s or 0, "cost": cost, "reply": reply}, indent=1),
                         encoding="utf-8")
        print(f"{count_findings(reply)} finding(s), ${cost:.3f}, {time.time() - t0:.0f}s (total ${state['spent']:.2f})")
    return True


def write_report(cache_dir, report, title, skipped):
    parts = [f"# {title}\n",
             f"Model `{MODEL}`. Each finding is **a claim to check against the code**, not a fact: "
             "the model saw one file at a time and could not measure anything.\n"]
    done = [json.loads(f.read_text(encoding="utf-8")) for f in sorted(cache_dir.glob("*.json"))] \
        if cache_dir.is_dir() else []
    done.sort(key=lambda d: -d["score"])
    for d in done:
        if d["reply"] != "NO FINDINGS":
            parts.append(f"\n---\n\n## {d['file']}\n\n{d['reply']}\n")
    clean = [d["file"] for d in done if d["reply"] == "NO FINDINGS"]
    if clean:
        parts.append("\n---\n\n## Files with no findings\n\n" + "\n".join(f"- {c}" for c in clean) + "\n")
    if skipped:
        parts.append("\n## Skipped files\n\n" + "\n".join(f"- {r}: {why}" for r, why in skipped) + "\n")
    report.write_text("\n".join(parts), encoding="utf-8")
    return report


# ---- Planning (free) and running each mode -----------------------------------
def plan_files(repo, mode, args):
    root = repo / ("Assets/Game" if mode == "source" else "Assets")
    if mode == "source":
        root = repo / args.dir
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    skip_text = args.skip if args.skip is not None else DEFAULT_SKIP[mode]
    leave_out = [s.strip() for s in skip_text.split(",") if s.strip()]
    patterns, signals = (["*.cs"], SOURCE_SIGNALS) if mode == "source" else (["*.shader", "*.hlsl", "*.cginc"], SHADER_SIGNALS)
    files, skipped = collect_files(root, patterns, signals, leave_out)
    limit = args.limit if args.limit is not None else DEFAULT_LIMIT[mode]
    chosen = files[:limit]
    return root, files, skipped, chosen, limit


def show_plan(mode, root, files, skipped, chosen, limit, budget):
    chars = sum(len(t) for _, _, t in chosen)
    _, est = estimate_cost(chars)
    print(f"\n[{mode}] {len(files)} files have at least one signal; reading the top {len(chosen)} (limit {limit}).")
    print(f"[{mode}] Estimated cost: about ${est:.2f} (a rough guess; the real figure is printed as it runs).")
    print(f"[{mode}] Budget cap: ${budget:.2f}. Skipped files: {len(skipped)}.")
    for s, rel, t in chosen[:12]:
        print(f"  score {s:5d}  {len(t):>8,} chars  {rel}")
    if len(chosen) > 12:
        print(f"  ... and {len(chosen) - 12} more")
    for rel, why in skipped:
        print(f"  SKIPPED {rel}: {why}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", help="path to the Unity project (the folder that contains Assets/)")
    ap.add_argument("--mode", choices=["source", "shaders", "settings", "all"], default="source",
                    help="what to read (default: source)")
    ap.add_argument("--dir", default="Assets/Game", help="source mode only: folder inside the repo (default Assets/Game)")
    ap.add_argument("--limit", type=int, default=None,
                    help="read at most this many files, highest score first (source 40, shaders 100)")
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET_USD,
                    help="stop before spending more than this many dollars")
    ap.add_argument("--skip", default=None,
                    help="comma-separated path fragments to leave out (source: CheckRunner; shaders: Atmospherics,WeatherMaker)")
    ap.add_argument("--redo", action="store_true", help="settings mode: ask again even if a saved answer exists")
    ap.add_argument("--out", default="perf-audit", help="folder for the reports and the per-file results")
    ap.add_argument("--dry-run", action="store_true", help="show the plan and an estimated cost; call nothing")
    args = ap.parse_args()

    repo = Path(args.repo).expanduser()
    if not (repo / "Assets").is_dir():
        sys.exit(f"{repo} has no Assets folder. Give the folder that contains Assets/.")
    modes = ["settings", "shaders", "source"] if args.mode == "all" else [args.mode]

    plans = {}
    for mode in modes:
        if mode == "settings":
            bundle, summary = settings_bundle(repo), import_summary(repo)
            plans[mode] = (bundle, summary)
            _, e1 = estimate_cost(len(bundle), SETTINGS_OUTPUT_TOKENS)
            _, e2 = estimate_cost(len(summary), SETTINGS_OUTPUT_TOKENS)
            print(f"\n[settings] config bundle: {len(bundle):,} chars; import summary: {len(summary):,} chars.")
            print(f"[settings] Estimated cost: about ${e1 + e2:.2f} for the two requests.")
            if args.dry_run:
                print("\n----- the import summary that would be sent (made locally, free) -----\n")
                print(summary)
        else:
            plans[mode] = plan_files(repo, mode, args)
            show_plan(mode, *plans[mode], args.budget)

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
    out.mkdir(parents=True, exist_ok=True)
    state = {"spent": 0.0, "findings": 0}
    reports = []
    try:
        for mode in modes:
            if mode == "settings":
                bundle, summary = plans[mode]
                items = [(None, "settings-files", bundle), (None, "asset-imports", summary)]
                ok = run_items(client, anthropic, items, SETTINGS_SYSTEM, out / "settings", state, args.budget, args.redo)
                reports.append(write_report(out / "settings", out / "settings-report.md",
                                            "Settings audit (render pipeline, quality, build, asset imports)", []))
            elif mode == "shaders":
                root, files, skipped, chosen, limit = plans[mode]
                ok = run_items(client, anthropic, chosen, SHADER_SYSTEM, out / "shaders", state, args.budget)
                reports.append(write_report(out / "shaders", out / "shader-report.md", "Shader audit", skipped))
            else:
                root, files, skipped, chosen, limit = plans[mode]
                # The source cache keeps its original folder name, so earlier runs are not charged again.
                ok = run_items(client, anthropic, chosen, SOURCE_SYSTEM, out / "files", state, args.budget)
                reports.append(write_report(out / "files", out / "perf-audit-report.md", "Performance audit (C# source)", skipped))
            if not ok:
                break
    except Stop:
        for mode, cdir, name, title in (("settings", "settings", "settings-report.md", "Settings audit"),
                                        ("shaders", "shaders", "shader-report.md", "Shader audit"),
                                        ("source", "files", "perf-audit-report.md", "Performance audit (C# source)")):
            if mode in modes and (out / cdir).is_dir():
                reports.append(write_report(out / cdir, out / name, title, []))

    print(f"\nSpent ${state['spent']:.2f} this run. {state['findings']} new finding(s).")
    for r in dict.fromkeys(reports):
        print(f"Report: {r}")


if __name__ == "__main__":
    main()
