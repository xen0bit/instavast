#!/bin/bash
# Point OpenCode at the GPU that the vast manager rented.
#
# This is the extracted, minimal form of the bootstrap that runs in the ttyd
# container of the original stack. It asks the endpoint for its model list and
# merges a `vast` provider into OpenCode's config; other providers and settings
# in that file are left alone.
#
# The endpoint is haproxy's fe-vast (127.0.0.1:8128). It only answers while an
# instance is up AND a model is loaded: run this after the manager says
# "Serving", and again after renting a different model.
#
# Needs curl, jq and python3 (all present on a normal Linux host).
#
# Overrides:
#   VAST_API=http://host:port        endpoint (default http://127.0.0.1:8128)
#   OPENCODE_CONFIG=/path/config     config file to merge into
#   OPENCODE_CONTEXT_LIMIT=120000    context fallback when the endpoint is silent
#   OPENCODE_OUTPUT_LIMIT=64000      output-token cap
set -e

CONFIG_FILE="${OPENCODE_CONFIG:-${HOME}/.config/opencode/opencode.jsonc}"
VAST_API="${VAST_API:-http://127.0.0.1:8128}"
VAST_API="${VAST_API%/}"

# 6 hours. A long CPU/GPU run can stay silent for a long time; OpenCode's
# defaults (15m chunk timeout) would cut it off.
REQUEST_TIMEOUT=21600000
CHUNK_TIMEOUT=21600000
DEFAULT_CONTEXT_LIMIT="${OPENCODE_CONTEXT_LIMIT:-120000}"
DEFAULT_OUTPUT_LIMIT="${OPENCODE_OUTPUT_LIMIT:-64000}"

TSV=$(mktemp)
trap 'rm -f "$TSV"' EXIT

echo "Fetching models from ${VAST_API}..."
# LM Studio's native API reports the type (so the bundled embedder can be
# skipped), a display name, and for a loaded model the context it was loaded
# with. Rows are "<id>\t<context>\t<display name>". A JIT-loaded model does not
# report its context; that is left empty and the fallback limit is used.
curl -sf -m 10 "$VAST_API/api/v1/models" 2>/dev/null \
  | jq -r '.models[] | select(.type != "embedding")
           | [.key, ((.loaded_instances // [])[0].config.context_length // ""),
              (.display_name // "")] | @tsv' \
    2>/dev/null > "$TSV" || true

# Fallback for an endpoint that only speaks the OpenAI-compatible API.
if [ ! -s "$TSV" ]; then
  curl -sf -m 10 "$VAST_API/v1/models" 2>/dev/null \
    | jq -r '.data[] | select(.id | test("embed"; "i") | not) | .id' \
      2>/dev/null > "$TSV" || true
fi

if [ ! -s "$TSV" ]; then
  echo "No model at ${VAST_API}."
  echo "Is an instance rented and serving? Check the manager UI, then run this again."
  echo "Leaving ${CONFIG_FILE} unchanged."
  exit 0
fi

CONFIG_PATH="$CONFIG_FILE" TSV_PATH="$TSV" VAST_API="$VAST_API" \
REQUEST_TIMEOUT="$REQUEST_TIMEOUT" CHUNK_TIMEOUT="$CHUNK_TIMEOUT" \
DEFAULT_CONTEXT_LIMIT="$DEFAULT_CONTEXT_LIMIT" DEFAULT_OUTPUT_LIMIT="$DEFAULT_OUTPUT_LIMIT" \
python3 <<'PYEOF'
import json
import os
from pathlib import Path

config_path = Path(os.environ["CONFIG_PATH"])
request_timeout = int(os.environ["REQUEST_TIMEOUT"])
chunk_timeout = int(os.environ["CHUNK_TIMEOUT"])
default_context = int(os.environ["DEFAULT_CONTEXT_LIMIT"])
default_output = int(os.environ["DEFAULT_OUTPUT_LIMIT"])

models = {}
labels = {}
with open(os.environ["TSV_PATH"]) as f:
    for line in f:
        if not line.strip():
            continue
        parts = line.rstrip("\n").split("\t")
        name = parts[0].strip()
        if not name:
            continue
        ctx = None
        if len(parts) > 1 and parts[1].strip():
            try:
                ctx = int(float(parts[1].strip()))
            except ValueError:
                pass
        models[name] = ctx
        if len(parts) > 2 and parts[2].strip():
            labels[name] = parts[2].strip()

# A label shared by several models (quants of one model, say) gets the model id
# appended, so the picker can tell them apart.
counts = {}
for label in labels.values():
    counts[label] = counts.get(label, 0) + 1

def limits(context):
    """Context/output limits OpenCode uses to track remaining context."""
    context = context if context and context > 0 else default_context
    # Output must fit inside the window; leave room for the prompt.
    output = min(default_output, max(1024, context // 2))
    return {"context": context, "output": output}

try:
    with open(config_path) as f:
        config = json.load(f)
except FileNotFoundError:
    config = {"$schema": "https://opencode.ai/config.json", "providers": {}}

# The config is written in OpenCode 2's native shape. Its docs and warnings
# speak native fields, and a provider must be entirely one shape or the other:
# https://opencode.ai/v2/docs/migrate-v1
providers = config.setdefault("providers", {})
existing = providers.get("vast", {}).get("models", {})
entries = dict(existing)
for name, ctx in models.items():
    entry = dict(entries.get(name, {}))
    label = labels.get(name)
    entry["name"] = f"{label} ({name})" if label and counts[label] > 1 else (label or name)
    entry["limit"] = limits(ctx)
    entries[name] = entry

providers["vast"] = {
    "name": "vast.ai GPU",
    "package": "@opencode/ai/providers/openai-compatible",
    "settings": {
        "baseURL": os.environ["VAST_API"] + "/v1",
        "timeout": request_timeout,
        "headerTimeout": request_timeout,
        "chunkTimeout": chunk_timeout,
    },
    "models": entries,
}

config_path.parent.mkdir(parents=True, exist_ok=True)
tmp = config_path.with_name(config_path.name + ".tmp")
with open(tmp, "w") as f:
    json.dump(config, f, indent=2)
    f.write("\n")
os.replace(tmp, config_path)

print(f"Wrote {config_path}: provider vast, {len(entries)} model(s)")
for name, entry in sorted(entries.items()):
    lim = entry["limit"]
    print(f"  vast/{name}: context={lim['context']}, output={lim['output']}")
print("Restart OpenCode (or reload its config) and pick a vast/ model.")
PYEOF
