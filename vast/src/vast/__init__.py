"""Rent one vast.ai GPU running LM Studio, tunneled home.

The page lists vast offers, creates a single instance from one, and destroys
it. The instance installs LM Studio from onstart.sh, starts its server and
connects back to the ssh-tunnel service with autossh, which makes LM Studio
appear on 127.0.0.1:TUNNEL_LISTEN in haproxy's netns. haproxy serves that as
fe-vast, and its health check only passes once a model is loaded.

Everything after that is driven from here, through the tunnel, by a
background reconciler (see `reconcile`). It downloads the chosen model with
LM Studio's REST API, loads it with the chosen context, then downloads any
extra models. Each step is checked against what the box reports, so a reboot
of the box or a restart of this service picks up where things stand. The
reconciler's progress is what the page polls.

Each instance gets its own ed25519 key. The public half goes into a volume
that ssh-tunnel reads as a second AuthorizedKeysFile, restricted to remote
forwarding of that one port. The file is emptied when the instance is
destroyed.
"""

import base64
import binascii
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from importlib import resources
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from vastai import VastAI

LABEL = os.environ.get("VAST_LABEL", "instavast")
LISTEN = os.environ.get("LISTEN", "127.0.0.1:8129")
# The origin the manager is served from. Browsers send it as `Origin` on
# POSTs; anything else is refused (see same_origin_posts). If you front the
# manager with a reverse proxy or TLS, this must be the public URL.
PUBLIC_ORIGIN = os.environ.get("PUBLIC_ORIGIN", "http://localhost:8080")
# HTTP Basic auth for the manager. There is no Authelia in front of this
# standalone setup, and the page can rent and destroy machines, so it must not
# be open. /healthz stays unauthenticated for the container healthcheck.
AUTH_USERNAME = os.environ.get("AUTH_USERNAME", "admin").strip()
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
if not AUTH_USERNAME or not AUTH_PASSWORD:
    raise SystemExit("AUTH_USERNAME/AUTH_PASSWORD are not set: choose a login for the "
                     "manager UI in .env (AUTH_USERNAME defaults to admin)")
KEYS_FILE = Path(os.environ.get("KEYS_FILE", "/keys/authorized_keys"))
# What the reconciler is doing for the current instance; see State.
STATE_FILE = Path(os.environ.get("STATE_FILE", "/data/state.json"))
# Where the rented box dials back in. This is the *public* name or address of
# the machine running this compose stack, not localhost: from the box,
# localhost is the box itself.
TUNNEL_HOST = os.environ.get("TUNNEL_HOST", "").strip()
if not TUNNEL_HOST:
    raise SystemExit("TUNNEL_HOST is not set: put the public hostname or IP of this "
                     "machine in .env (the one the vast.ai box should ssh back to)")
TUNNEL_PORT = int(os.environ.get("TUNNEL_PORT", "61235"))
TUNNEL_LISTEN = int(os.environ.get("TUNNEL_LISTEN", "8127"))
# Where the manager reaches sshd itself to read its host key: the same netns.
KEYSCAN_ADDR = os.environ.get("KEYSCAN_ADDR", "127.0.0.1")
# LM Studio on the box. The tunnel's listener directly, not fe-vast: fe-vast
# only passes traffic once a model is loaded, and loading one is our job.
API_URL = os.environ.get("API_URL", f"http://127.0.0.1:{TUNNEL_LISTEN}")
IMAGE = os.environ.get("VAST_IMAGE", "nvidia/cuda:12.4.1-runtime-ubuntu22.04")
# LM Studio picks its CUDA bundle only on drivers >= 550.54.14, which is CUDA 12.4.
# Asked of vast as driver_version, not cuda_max_good: vast's cuda_max_good>=12.4
# drops every GB10 (which report 13.0+), while driver_version works for all.
MIN_DRIVER = os.environ.get("VAST_MIN_DRIVER", "550.54.14")
DEFAULT_MODEL = os.environ.get("VAST_DEFAULT_MODEL", "qwen/qwen3-30b-a3b")
# A read-only Hugging Face token, optional. The box's LM Studio downloads with
# it (Hugging Face throttles anonymous downloads; it also opens gated repos the
# account has access to), and the search checks a repo with it. It reaches the
# box as an instance env var, so the host can read it: read-only, dedicated.
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
# onstart.sh puts it in a JSON file unescaped, so only these characters.
assert not HF_TOKEN or re.fullmatch(r"hf_[A-Za-z0-9]{20,100}", HF_TOKEN), "HF_TOKEN does not look like hf_..."
# Context to load the main model with unless the form says otherwise (256k).
# Capped at what the model supports when LM Studio says so; see step_box.
DEFAULT_CTX = int(os.environ.get("VAST_DEFAULT_CTX", "262144"))
TICK = float(os.environ.get("RECONCILE_SECONDS", "3"))
# vast's instance list is asked for only while someone has the page open (or
# right after a create or destroy), and then at most this often. With no one
# looking, the reconciler talks only to the box, through the tunnel.
VAST_EVERY = float(os.environ.get("VAST_POLL_SECONDS", "15"))
# How long after the page's last request (it polls /live every 3s) it counts as open.
VIEWER_SECONDS = float(os.environ.get("VIEWER_SECONDS", "10"))
# Offers asked of vast per search, and shown per page of the results.
OFFERS_LIMIT = 1000
OFFERS_PAGE = 50
# vast rejects onstart scripts longer than this.
ONSTART_LIMIT = 4048
# Download job states after which a model is on the box.
DONE = {"completed", "already_downloaded"}
MAX_ATTEMPTS = 3

log = logging.getLogger("vast")

ONSTART = resources.files(__package__).joinpath("onstart.sh").read_text()
assert len(ONSTART) < ONSTART_LIMIT, f"onstart.sh is {len(ONSTART)} chars, vast caps it at {ONSTART_LIMIT}"


@asynccontextmanager
async def lifespan(_app):
    if os.environ.get("RECONCILER", "1") == "1":
        threading.Thread(target=reconcile_forever, name="reconciler", daemon=True).start()
    yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
templates = Jinja2Templates(directory=str(resources.files(__package__).joinpath("templates")))
# Create and destroy each check and then change the single slot; serialise them.
slot_lock = threading.Lock()
_vast: VastAI | None = None


def vast() -> VastAI:
    global _vast
    if _vast is None:
        _vast = VastAI(api_key=os.environ["VAST_API_KEY"], raw=True, quiet=True)
    return _vast


@app.middleware("http")
async def same_origin_posts(request: Request, call_next):
    # If a reverse proxy shares a cookie domain across several apps, a page on
    # another host could post here with that cookie. Every POST must come from
    # the origin the manager is served from.
    if request.method != "GET":
        origin = request.headers.get("origin") or request.headers.get("referer", "")
        if origin != PUBLIC_ORIGIN and not origin.startswith(PUBLIC_ORIGIN + "/"):
            return PlainTextResponse("cross-origin request refused", status_code=403)
    return await call_next(request)


def basic_auth_ok(request: Request) -> bool:
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    username, sep, password = decoded.partition(":")
    if not sep:
        return False
    # compare_digest keeps the comparison independent of where it differs.
    return (secrets.compare_digest(username.encode(), AUTH_USERNAME.encode())
            and secrets.compare_digest(password.encode(), AUTH_PASSWORD.encode()))


# Declared after same_origin_posts so it is the outer layer (Starlette makes the
# last-added middleware outermost): nothing but /healthz is reachable without
# credentials, and an unauthenticated request gets a 401 challenge rather than
# a cross-origin refusal.
@app.middleware("http")
async def require_basic_auth(request: Request, call_next):
    if request.url.path == "/healthz" or basic_auth_ok(request):
        return await call_next(request)
    return PlainTextResponse(
        "authentication required", status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="instavast", charset="UTF-8"'},
    )


# --------------------------------------------------------------------------
# State: what we asked of the current instance, persisted so a restart of
# this service carries on. Reality (what is downloaded or loaded) is always
# read back from the box; this only holds intent and job ids.
#
#   {"instance_id": 123, "model": "qwen/qwen3-30b-a3b", "context_length": 32768,
#    "prefetch": ["google/gemma-3-12b"],
#    "downloads": {"<model>": {"job_id": "...", "status": "...", "attempts": 1,
#                              "error": "...", "role": "main|prefetch|manual"}},
#    "load": {"attempts": 0, "error": null}}
# --------------------------------------------------------------------------
state_lock = threading.RLock()


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_FILE.parent, prefix=".state.")
    with os.fdopen(fd, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


# What the page shows, refreshed by the reconciler every TICK. "instances" is
# None until vast is first asked (see vast_wanted).
snapshot: dict = {"checked": None, "instances": None, "vast_at": 0.0, "viewed_at": 0.0, "vast_poked": False}


def ours() -> list[dict]:
    return [i for i in vast().show_instances() or [] if i.get("label") == LABEL]


def tunnel_up() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", TUNNEL_LISTEN), timeout=1):
            return True
    except OSError:
        return False


def lms_api(method: str, path: str, body: dict | None = None, timeout: float = 5) -> dict:
    """LM Studio's native REST API (0.4+) on the vast box, through the tunnel."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"LM Studio {e.code}: {e.read().decode(errors='replace')[:300]}") from None


def valid_model_id(m: str) -> bool:
    # A catalog id (publisher/name) or a Hugging Face URL, as LM Studio's
    # download endpoint takes them. Never whitespace.
    return bool(m) and len(m) <= 300 and not any(c.isspace() for c in m)


def start_download(st: dict, model: str, role: str) -> dict:
    """Ask the box to download `model`; records the job in st["downloads"]."""
    d = st.setdefault("downloads", {}).setdefault(model, {"role": role, "attempts": 0})
    d["attempts"] = d.get("attempts", 0) + 1
    for k in ("downloaded_bytes", "bytes_per_second", "estimated_completion"):
        d.pop(k, None)
    try:
        body = {"model": model}
        if model == st.get("model") and st.get("quantization"):
            body["quantization"] = st["quantization"]  # Hugging Face links only
        r = lms_api("POST", "/api/v1/models/download", body, timeout=60)
        d.update(job_id=r.get("job_id"), status=r.get("status", "?"), error=None,
                 total_size_bytes=r.get("total_size_bytes"), done_at=None)
        mark_done(d)
        log.info("download %s (%s, attempt %d): %s, job %s, %s bytes", model, role, d["attempts"],
                 d["status"], d.get("job_id"), d.get("total_size_bytes"))
    except Exception as e:
        d.update(status="failed", error=str(e))
        log.warning("download %s (%s, attempt %d) failed to start: %s", model, role, d["attempts"], e)
    return d


def refresh_download(d: dict) -> None:
    if not d.get("job_id") or d.get("status") in DONE | {"failed"}:
        return
    try:
        r = lms_api("GET", f"/api/v1/models/download/status/{quote(d['job_id'], safe='')}")
    except Exception as e:
        # LM Studio forgets jobs when it restarts (a reboot of the box). Ask
        # again: the endpoint says already_downloaded or starts a new job.
        log.warning("download job %s lost: %s", d["job_id"], e)
        d["status"] = "lost"
        return
    before = d.get("status")
    for k in ("status", "total_size_bytes", "downloaded_bytes", "bytes_per_second", "estimated_completion"):
        if k in r:
            d[k] = r[k]
    if d.get("status") != before:
        log.info("download job %s: %s -> %s %s", d["job_id"], before, d.get("status"),
                 r.get("error") or r.get("message") or "")
        if d.get("status") == "failed":
            d["error"] = str(r.get("error") or r.get("message") or "LM Studio says the download failed")
    elif d.get("status") == "downloading" and int(time.time()) % 60 < TICK:
        log.info("download job %s: %.0f / %.0f MB at %.1f MB/s", d["job_id"], (d.get("downloaded_bytes") or 0) / 1e6,
                 (d.get("total_size_bytes") or 0) / 1e6, (d.get("bytes_per_second") or 0) / 1e6)
    mark_done(d)


def mark_done(d: dict) -> None:
    if d.get("status") in DONE and not d.get("done_at"):
        d["done_at"] = time.time()


def downloads_needing_start(st: dict, model: str) -> bool:
    d = st.get("downloads", {}).get(model)
    if d is None:
        return True
    if d.get("status") == "lost":
        return True
    return d.get("status") == "failed" and d.get("attempts", 0) < MAX_ATTEMPTS


# The load request blocks until the weights are on the GPU (minutes), so it
# runs in a thread of its own and the reconciler keeps ticking meanwhile.
load_job: dict | None = None


def run_load(job: dict, model: str, context_length: int | None) -> None:
    log.info("loading %s with context %s", model, context_length)
    t0 = time.time()
    try:
        r = lms_api("POST", "/api/v1/models/load", {"model": model, "context_length": context_length}, timeout=1800)
        log.info("loaded %s in %.0fs: %s", model, time.time() - t0, json.dumps(r)[:300])
    except Exception as e:
        job["error"] = str(e)
        log.warning("load of %s failed after %.0fs: %s", model, time.time() - t0, e)


HF_PREFIX = "https://huggingface.co/"
# A quantization as LM Studio's download takes it, e.g. Q4_K_M; as typed, it
# goes into a JSON body and a regex, so only these characters.
QUANT_RE = re.compile(r"[A-Za-z0-9_]{1,32}")
# What follows the quantization in a GGUF file name: a shard number, then .gguf.
GGUF_TAIL = r"(?:-\d{5}-of-\d{5})?\.gguf$"
# A LoRA adapter shipped next to the weights, e.g. Qwen4-35B-A3B-Uncensored-LoRA.gguf.
LORA_RE = re.compile(r"(?i)(?:^|[-_.])lora(?:[-_.]|$)")
# Two-letter country codes, as vast's geolocation filter takes them.
COUNTRY_RE = re.compile(r"[A-Z]{2}")
# Hosts in China were slow to reach LM Studio's and Hugging Face's servers.
DEFAULT_EXCLUDE = os.environ.get("VAST_EXCLUDE_COUNTRIES", "CN")


def countries(text: str) -> list[str] | None:
    """Country codes typed comma or space separated; None if one is not a code."""
    codes = list(dict.fromkeys(text.upper().replace(",", " ").split()))
    return codes if all(COUNTRY_RE.fullmatch(c) for c in codes) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib follows a redirect as a GET with the same headers, which would
    # fetch the file from Hugging Face's CDN and hand it the token.
    def redirect_request(self, *args, **kwargs):
        return None


NO_REDIRECTS = urllib.request.build_opener(_NoRedirect)


def hf_ggufs(link: str) -> tuple[list[str] | None, str | None]:
    """The GGUF files in the Hugging Face repo `link` points at, or an error
    that makes it no use to rent a box for it. (None, None) if Hugging Face
    could not be asked: then nothing is checked. Asked on a search only."""
    repo = "/".join(link.removeprefix(HF_PREFIX).split("/")[:2])
    headers = {"User-Agent": "vast-manager"}
    if HF_TOKEN:
        headers["Authorization"] = f"Bearer {HF_TOKEN}"
    try:
        req = urllib.request.Request(f"https://huggingface.co/api/models/{quote(repo)}", headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            info = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            return None, f"Hugging Face has no {'' if HF_TOKEN else 'public '}repo {repo}"
        return None, None
    except Exception:
        return None, None
    # Not the model: vision projectors (mmproj) and LoRA adapters.
    files = [f["rfilename"] for f in info.get("siblings", [])
             if f.get("rfilename", "").endswith(".gguf") and "mmproj" not in f["rfilename"].lower()
             and not LORA_RE.search(f["rfilename"].rsplit("/", 1)[-1])]
    if not files:
        return None, f"{repo} has no GGUF files; LM Studio on the box runs GGUF models"
    if info.get("gated") or info.get("private"):
        if not HF_TOKEN:
            return None, f"{repo} is gated or private; the box has no Hugging Face token to download it"
        # The repo's page lists for anyone; whether the token may download is
        # only seen on a file. (A HEAD: Hugging Face answers it without a body.)
        try:
            req = urllib.request.Request(f"https://huggingface.co/{quote(repo)}/resolve/main/{quote(files[0])}",
                                         headers=headers, method="HEAD")
            with NO_REDIRECTS.open(req, timeout=10):
                pass
        except urllib.error.HTTPError as e:  # a 3xx too: the redirect to the file is access granted
            if e.code in (401, 403):
                return None, f"{repo} is gated; the Hugging Face token's account has not been granted access"
        except Exception:
            pass
    return files, None


def quants_of(files: list[str]) -> list[str]:
    """The quantizations in GGUF file names: the part before the shard and
    .gguf, after the last '-' (LFM3-1.7B-Q4_K_M.gguf: Q4_K_M)."""
    return sorted({re.sub(GGUF_TAIL, "", f.rsplit("/", 1)[-1]).rsplit("-", 1)[-1] for f in files})
# How long after a Hugging Face download finishes to wait for LM Studio to list it.
LIST_GRACE = 60


def main_key(st: dict, keys: dict) -> str | None:
    """The key LM Studio lists the main model under, None while not known.

    A catalog id is its own key. For a Hugging Face link LM Studio says
    nothing about the key it files the download under, so take the LLM that
    was not listed before the download started (st["keys_before"]), or,
    failing that, the one whose key or name contains the repo's name."""
    main = st["model"]
    if "://" not in main:
        return main
    if st.get("model_key") in keys:
        return st["model_key"]
    if (st.get("downloads", {}).get(main) or {}).get("status") not in DONE:
        return None
    llms = {k: m for k, m in keys.items() if m.get("type") == "llm"}
    new = [k for k in llms if k not in st.get("keys_before", [])]
    if len(new) != 1:
        repo = main.rstrip("/").rsplit("/", 1)[-1].lower().removesuffix("-gguf")
        new = [k for k in (new or llms)
               if repo in k.lower() or repo in (llms[k].get("display_name") or "").lower()]
    if len(new) != 1:
        return None
    st["model_key"] = new[0]
    return new[0]


def step_box(st: dict, models: list[dict]) -> str:
    """Advance the current instance one step. Returns the phase to show."""
    global load_job
    for d in st.get("downloads", {}).values():
        refresh_download(d)
    main = st.get("model")
    keys = {m.get("key"): m for m in models}
    # A catalog id is also the key LM Studio lists the model under. One we
    # downloaded that the box no longer lists (its disk was replaced) is fetched
    # again, within the attempt limit. URLs list under keys of LM Studio's
    # choosing: checked only for the main model, once main_key has found it.
    for model, d in st.get("downloads", {}).items():
        listed_as = model if "://" not in model else st.get("model_key") if model == main else None
        # (Only well after it finished: the listing can lag the job by a moment.)
        if (listed_as and listed_as not in keys and d.get("status") in DONE
                and time.time() - (d.get("done_at") or 0) > 30
                and d.get("attempts", 0) < MAX_ATTEMPTS):
            d["status"] = "lost"
            if model == main:
                st.pop("model_key", None)  # placed again after the new download
    if not main:
        return "ready" if any(m.get("loaded_instances") for m in models) else "unmanaged"

    # 1. The main model: downloaded, then loaded with the chosen context.
    key = main_key(st, keys)
    if not (keys.get(key) or {}).get("loaded_instances"):
        md = st.get("downloads", {}).get(main)
        if key not in keys and (md or {}).get("status") not in DONE:
            if downloads_needing_start(st, main):
                if "://" in main:
                    st["keys_before"] = sorted(keys)  # see main_key
                md = start_download(st, main, "main")
                st["load"] = {"attempts": 0, "error": None}  # a fresh copy gets fresh tries
            return "error" if md.get("status") == "failed" else "downloading"
        ld = st.setdefault("load", {"attempts": 0, "error": None})
        if key is None:  # a Hugging Face download, done, that main_key cannot place yet
            if time.time() - (md.get("done_at") or 0) < LIST_GRACE:
                return "loading"
            ld["error"] = (f"{main} downloaded, but LM Studio does not list exactly one new "
                           "model for it (see Models on the GPU), so it is unclear which to load")
            return "error"
        job_key = (st.get("instance_id"), key)
        if load_job and load_job["key"] == job_key:
            if load_job["thread"].is_alive():
                return "loading"
            finished, load_job = load_job, None
            ld["error"] = finished["error"]
            if finished["error"] is None:
                return "loading"  # the next listing shows it loaded
        if ld["attempts"] >= MAX_ATTEMPTS:
            return "error"
        ld["attempts"] += 1
        job = {"key": job_key, "error": None}
        # A context past the model's maximum fails the load, so ask for at most that.
        ctx, cap = st.get("context_length"), (keys.get(key) or {}).get("max_context_length")
        if ctx and cap:
            ctx = min(ctx, cap)
        job["thread"] = threading.Thread(target=run_load, args=(job, key, ctx),
                                         name="lms-load", daemon=True)
        load_job = job
        job["thread"].start()
        return "loading"
    st.setdefault("load", {}).update(attempts=0, error=None)

    # 2. Extra models, only once the main one is serving, so they do not
    # compete with it for bandwidth.
    for m in st.get("prefetch", []):
        if downloads_needing_start(st, m):
            start_download(st, m, "prefetch")
    return "ready"


def vast_wanted(now: float) -> bool:
    """Whether to ask vast for the instance list on this tick: after a create
    or destroy, or while the page is open, at most every VAST_EVERY seconds."""
    if snapshot["vast_poked"]:
        return True
    if now - snapshot["viewed_at"] > VIEWER_SECONDS:
        return False
    return now - snapshot["vast_at"] >= VAST_EVERY or (
        snapshot["instances"] is None and not snapshot.get("vast_error"))


def refresh_vast(now: float) -> None:
    snapshot["vast_poked"], snapshot["vast_at"] = False, now
    try:
        snapshot["instances"], snapshot["vast_error"] = ours(), None
    except Exception as e:
        snapshot["vast_error"] = f"vast API: {e}"


STEP_RE = re.compile(r"vast-step: (.+)")
# What onstart.sh is doing, from the box's container log; see install_steps.
STEP_LABELS = {"start": "onstart running", "apt": "installing packages (autossh)",
               "llmster": "downloading LM Studio (llmster)", "daemon": "starting the LM Studio daemon",
               "runtime": "selecting the CUDA runtime", "server": "starting the LM Studio server",
               "tunnel": "opening the tunnel home"}


def install_steps(now: float, instance_id: int) -> None:
    """While the box sets up (before the tunnel), read onstart.sh's step lines
    from vast's copy of its container log. Like the instance list, only while
    the page is open, at most every VAST_EVERY seconds."""
    if now - snapshot["viewed_at"] > VIEWER_SECONDS or now - snapshot.get("steps_at", 0) < VAST_EVERY:
        return
    snapshot["steps_at"] = now
    try:
        text = vast().logs(instance_id=instance_id, tail="2000", filter="vast-step") or ""
    except Exception as e:
        log.warning("vast logs for %s: %s", instance_id, e)
        return
    if not isinstance(text, str):
        return
    steps = [m.group(1).strip() for m in STEP_RE.finditer(text)]
    if steps != snapshot.get("steps"):
        log.info("instance %s onstart steps: %s", instance_id, " > ".join(steps) or "(none yet)")
    snapshot["steps"] = steps


def reconcile_once() -> None:
    now = time.time()
    if vast_wanted(now):
        refresh_vast(now)
    instances = snapshot["instances"]
    up = tunnel_up()
    models = None
    if up:
        try:
            models = lms_api("GET", "/api/v1/models").get("models", [])
        except Exception:
            models = None
    with state_lock:
        st = load_state()
        if instances is None:
            # vast not asked since start: go by the instance we last created.
            current = {"id": st["instance_id"]} if st.get("instance_id") else None
        else:
            current = instances[0] if instances else None
        if current and st.get("instance_id") not in (None, current["id"]):
            st = {}  # state from an instance that no longer exists
        if not current:
            phase, st = "none", {}
        elif models is None and current.get("actual_status", "running") != "running":
            phase = "provisioning"
        elif models is None:
            # Running (or not known, vast not asked lately), but LM Studio is not
            # answering through the tunnel yet: the box is installing it (first
            # minutes), or the tunnel is down.
            phase = "installing"
        else:
            # LM Studio answering means the box runs, whatever vast last said.
            phase = step_box(st, models)
        if phase in ("provisioning", "installing") and current:
            install_steps(now, current["id"])
        elif phase == "none":
            snapshot["steps"] = None
        if phase != snapshot.get("phase"):
            log.info("instance %s: %s -> %s (tunnel %s)", (current or {}).get("id"), snapshot.get("phase"),
                     phase, "up" if up else "down")
            if phase == "error":
                log.warning("error: load %s, downloads %s", st.get("load"),
                            {m: d.get("error") for m, d in st.get("downloads", {}).items() if d.get("error")})
        if st:
            st["phase"] = phase
            save_state(st)
        snapshot.update(tunnel_up=up, models=models, phase=phase, state=st, checked=time.time())


def reconcile_forever() -> None:
    while True:
        try:
            reconcile_once()
        except Exception as e:  # never let the loop die
            if snapshot.get("reconcile_error") != repr(e):
                log.exception("reconcile")
            snapshot["reconcile_error"] = repr(e)
        else:
            snapshot["reconcile_error"] = None
        time.sleep(TICK)


def poke_vast() -> None:
    """Make the next tick re-read vast's instance list (after create/destroy)."""
    snapshot["vast_poked"] = True


# --------------------------------------------------------------------------
# Keys
# --------------------------------------------------------------------------

def write_authorized_keys(content: str) -> None:
    KEYS_FILE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=KEYS_FILE.parent, prefix=".authorized_keys.")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, KEYS_FILE)


def host_known_hosts() -> str:
    """ssh-tunnel's host keys, written for the name and port the instance dials."""
    out = subprocess.run(
        ["ssh-keyscan", "-T", "5", "-p", str(TUNNEL_PORT), KEYSCAN_ADDR],
        capture_output=True, text=True, timeout=15,
    ).stdout
    lines = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            lines.append(f"[{TUNNEL_HOST}]:{TUNNEL_PORT} {parts[1]} {parts[2]}")
    if not lines:
        raise RuntimeError(f"ssh-keyscan found no host keys on {KEYSCAN_ADDR}:{TUNNEL_PORT}; is ssh-tunnel up?")
    return "\n".join(lines) + "\n"


def new_keypair(comment: str) -> tuple[str, str]:
    with tempfile.TemporaryDirectory() as d:
        key = Path(d) / "k"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(key)], check=True)
        return key.read_text(), (Path(d) / "k.pub").read_text().strip()


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------

def back(msg: str) -> RedirectResponse:
    return RedirectResponse("/?msg=" + quote(msg), status_code=303)


def view() -> dict:
    """The snapshot, shaped for the templates. Called for the page and its
    polls, so it also marks the page open (see vast_wanted)."""
    now = time.time()
    snapshot["viewed_at"] = now
    # extra_env holds the tunnel's private key and the Hugging Face token.
    instances = [{k: v for k, v in i.items() if k != "extra_env"} for i in snapshot.get("instances") or []]
    for i in instances:
        start = i.get("start_date") or now
        i["_hours"] = max(0.0, (now - start) / 3600)
        i["_cost"] = i["_hours"] * (i.get("dph_total") or 0)
    models = [dict(m) for m in snapshot.get("models") or []] if snapshot.get("models") is not None else None
    for m in models or []:
        inst = m.get("loaded_instances") or []
        m["_ctx"] = (inst[0].get("config") or {}).get("context_length") if inst else None
        m["_gb"] = (m.get("size_bytes") or 0) / 1e9
    st = snapshot.get("state") or {}
    downloads = []
    for model, d in (st.get("downloads") or {}).items():
        total, done = d.get("total_size_bytes") or 0, d.get("downloaded_bytes") or 0
        pct = (100.0 if d.get("status") in DONE else
               100 * done / total if total and d.get("status") == "downloading" else None)
        downloads.append({"model": model, **d, "_pct": pct})
    key_present = KEYS_FILE.exists() and KEYS_FILE.stat().st_size > 0
    return {
        "checked": snapshot.get("checked"), "phase": snapshot.get("phase"),
        "vast_error": snapshot.get("vast_error"), "reconcile_error": snapshot.get("reconcile_error"),
        "instances": instances, "tunnel_up": snapshot.get("tunnel_up"), "models": models,
        "downloads": downloads, "state": st, "key_missing": bool(instances) and not key_present,
        "tunnel_listen": TUNNEL_LISTEN, "steps": snapshot.get("steps"), "step_labels": STEP_LABELS,
        "main_download": next((d for d in downloads if d["model"] == st.get("model")), None),
    }


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, msg: str = ""):
    if snapshot["instances"] is None:
        refresh_vast(time.time())  # first look since start: do not show "idle" until the next tick
    return templates.TemplateResponse(request, "index.html", {
        **view(), "msg": msg, "default_model": DEFAULT_MODEL, "default_ctx": DEFAULT_CTX, "min_driver": MIN_DRIVER,
        "default_exclude": DEFAULT_EXCLUDE,
    })


@app.get("/live", response_class=HTMLResponse)
def live(request: Request):
    """The status part of the page, re-fetched every few seconds by index.html."""
    return templates.TemplateResponse(request, "live.html", view())


@app.get("/offers", response_class=HTMLResponse)
def offers(request: Request, gpu_ram: int = 24, num_gpus: int = 1, max_dph: float = 1.5,
           min_reliability: float = 0.98, disk_gb: int = 80, gpu_name: str = "",
           model: str = DEFAULT_MODEL, context_length: int = DEFAULT_CTX, prefetch: str = "",
           include_unverified: bool = False, quantization: str = "",
           only_countries: str = "", exclude_countries: str = ""):
    # verified=any also lists hosts vast hasn't vetted, e.g. every GB10 (verified: null).
    verified = "any" if include_unverified else "true"
    q = (f"rentable=true verified={verified} driver_version>={MIN_DRIVER} inet_down>=200 "
         f"gpu_ram>={gpu_ram} num_gpus={num_gpus} dph_total<={max_dph} "
         f"reliability>={min_reliability} disk_space>={disk_gb}")
    if gpu_name.strip():
        q += f" gpu_name={gpu_name.strip().replace(' ', '_')}"
    error, rows, quants = None, [], None
    only, exclude = countries(only_countries), countries(exclude_countries)
    if only is None or exclude is None:
        error = "countries must be two-letter codes like US, DE, comma or space separated"
    else:
        if only:
            q += f" geolocation in [{','.join(only)}]"
        if exclude:
            q += f" geolocation notin [{','.join(exclude)}]"
    model, quantization = model.strip(), quantization.strip()
    # A Hugging Face main model is checked here, before a box is rented for it.
    if error is None and quantization and not model.startswith(HF_PREFIX):
        error = "a quantization can only be chosen for a https://huggingface.co/ link"
    elif error is None and quantization and not QUANT_RE.fullmatch(quantization):
        error = "quantization must look like Q4_K_M"
    elif error is None and model.startswith(HF_PREFIX):
        files, error = hf_ggufs(model)
        if files is not None:
            quants = quants_of(files)
            if quantization:
                hits = [m.group(1) for f in files
                        if (m := re.search(rf"(?i)(?:^|[-_./])({quantization}){GGUF_TAIL}", f))]
                if hits:
                    quantization = hits[0]  # spelled as in the file name, for LM Studio
                else:
                    error = f"no {quantization} file in that repo; it has {', '.join(quants)}"
    if error is None:
        try:
            # vast has no offset, so take them all in one call (a broad search is
            # a few hundred) and let the page show them OFFERS_PAGE at a time.
            rows = vast().search_offers(query=q, order="dph_total", limit=OFFERS_LIMIT, storage=disk_gb) or []
        except Exception as e:
            error = f"vast API: {e}"
    return templates.TemplateResponse(request, "offers.html", {
        "rows": rows, "error": error, "query": q, "limit": OFFERS_LIMIT, "page_size": OFFERS_PAGE, "disk_gb": disk_gb, "quants": quants,
        "model": model, "context_length": context_length, "prefetch": prefetch, "quantization": quantization,
        "form": dict(gpu_ram=gpu_ram, num_gpus=num_gpus, max_dph=max_dph,
                     min_reliability=min_reliability, gpu_name=gpu_name,
                     include_unverified=include_unverified, only_countries=only_countries,
                     exclude_countries=exclude_countries),
    })


@app.post("/create")
def create(offer_id: int = Form(...), model: str = Form(...), context_length: int = Form(DEFAULT_CTX),
           disk_gb: int = Form(80), prefetch: str = Form(""), quantization: str = Form("")):
    model, quantization = model.strip(), quantization.strip()
    # A catalog id (publisher/name), or a Hugging Face link; see main_key.
    if not valid_model_id(model) or "/" not in model or (
            "://" in model and not model.startswith(HF_PREFIX)):
        return back("model must be an LM Studio catalog id like qwen/qwen3-30b-a3b "
                    "or a link like https://huggingface.co/LiquidAI/LFM3-1.7B-GGUF")
    if quantization and not (model.startswith(HF_PREFIX) and QUANT_RE.fullmatch(quantization)):
        return back("a quantization (like Q4_K_M) can only be chosen for a Hugging Face link")
    # Extra models to download (not load) once the box is serving; comma or space separated.
    extra = [m for m in dict.fromkeys(prefetch.replace(",", " ").split()) if m != model]
    if not all(valid_model_id(m) for m in extra):
        return back("pre-download models must be LM Studio model ids or Hugging Face URLs")
    if not slot_lock.acquire(blocking=False):
        return back("another create/destroy is in progress")
    try:
        existing = ours()
        if existing:
            return back(f"instance {existing[0]['id']} already exists; destroy it first (one at a time)")
        known_hosts = host_known_hosts()
        private, public = new_keypair(f"vast-{LABEL}-{int(time.time())}")
        # restrict alone still allows running commands, i.e. a root shell in
        # haproxy's netns. The forced command closes that; the tunnel runs with
        # -N and never asks for one.
        write_authorized_keys(
            f'restrict,port-forwarding,permitlisten="127.0.0.1:{TUNNEL_LISTEN}",'
            f'command="/bin/false" {public}\n')
        env = {
            "TUNNEL_KEY_B64": base64.b64encode(private.encode()).decode(),
            "TUNNEL_KNOWN_HOSTS_B64": base64.b64encode(known_hosts.encode()).decode(),
            "TUNNEL_HOST": TUNNEL_HOST,
            "TUNNEL_PORT": str(TUNNEL_PORT),
            "TUNNEL_LISTEN": str(TUNNEL_LISTEN),
        }
        if HF_TOKEN:
            env["HF_TOKEN"] = HF_TOKEN  # onstart.sh hands it to LM Studio
        try:
            r = vast().create_instance(id=offer_id, image=IMAGE, disk=disk_gb, env=env, label=LABEL,
                                       onstart_cmd=ONSTART, ssh=True)
        except Exception:
            write_authorized_keys("")
            raise
        if not r.get("success"):
            write_authorized_keys("")
            log.warning("create on offer %s refused: %s", offer_id, r)
            return back(f"vast refused: {r}")
        log.info("created instance %s on offer %s: model %s %s, ctx %s, prefetch %s", r.get("new_contract"),
                 offer_id, model, quantization or "", context_length, extra)
        with state_lock:
            save_state({"instance_id": r.get("new_contract"), "model": model, "quantization": quantization or None,
                        "context_length": context_length, "prefetch": extra,
                        "downloads": {}, "load": {"attempts": 0, "error": None}})
        poke_vast()
        return back(f"created instance {r.get('new_contract')}; progress shows below")
    except Exception as e:
        log.exception("create on offer %s", offer_id)
        return back(f"create failed: {e}")
    finally:
        slot_lock.release()


@app.post("/download")
def download(model: str = Form(...)):
    """Have the running box download a model (it is not loaded; JIT loads it on first use)."""
    model = model.strip()
    if not valid_model_id(model):
        return back("model must be an LM Studio model id or a Hugging Face URL")
    if snapshot.get("models") is None:
        return back("LM Studio on the box is not answering yet; wait for it to come up")
    with state_lock:
        st = load_state()
        if not st:
            st = {"instance_id": (snapshot.get("instances") or [{}])[0].get("id"), "downloads": {}}
        st.get("downloads", {}).pop(model, None)  # an explicit retry starts afresh
        d = start_download(st, model, "manual")
        save_state(st)
    return back(f"{model}: {d.get('status')}" + (f" ({d['error']})" if d.get("error") else ""))


@app.post("/retry")
def retry():
    """Out of the error phase: forget the attempt counts and failures, try again."""
    with state_lock:
        st = load_state()
        st["load"] = {"attempts": 0, "error": None}
        for d in st.get("downloads", {}).values():
            if d.get("status") == "failed":
                d.update(status="lost", attempts=0, error=None)
            else:
                d["attempts"] = 0
        save_state(st)
    return back("retrying")


@app.post("/destroy")
def destroy(instance_id: int | None = Form(None)):
    with slot_lock:
        try:
            ids = [i["id"] for i in ours()]
            if instance_id is not None:
                ids = [i for i in ids if i == instance_id]
            for i in ids:
                vast().destroy_instance(id=i)
        except Exception as e:
            # Still revoke the key: a box we cannot see must not keep a way in.
            write_authorized_keys("")
            return back(f"destroy failed ({e}); tunnel key revoked anyway")
        write_authorized_keys("")
        log.info("destroyed %s", ids)
        with state_lock:
            save_state({})
        poke_vast()
        return back(f"destroyed {ids or 'nothing'}; tunnel key revoked")


@app.get("/api/status")
def status():
    return JSONResponse({k: v for k, v in view().items()})


class _QuietPolls(logging.Filter):
    # The page polls /live every 3s and docker checks /healthz: not worth a line each.
    def filter(self, record):
        return not any(f'"GET {p}' in record.getMessage() for p in ("/live ", "/healthz ", "/api/status "))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("uvicorn.access").addFilter(_QuietPolls())
    host, port = LISTEN.rsplit(":", 1)
    uvicorn.run(app, host=host, port=int(port), proxy_headers=False)
