# instavast

Rent one GPU from [vast.ai](https://vast.ai), run headless [LM Studio](https://lmstudio.ai)
on it, and use it as if it were a model server on your own machine.

A small manager rents the box, waits for LM Studio to install itself, downloads
and loads a model through a reverse SSH tunnel, and then tells you when it is
serving. haproxy fronts the endpoint and only reports it healthy once a model is
actually loaded, so clients never hit a half-ready box. The whole setup is three
containers: `haproxy`, `ssh-tunnel`, and `vast`. The manager UI is behind HTTP
Basic auth; the GPU endpoint itself is not, which is why it stays on loopback.

It was extracted from a larger homelab stack; see [Provenance](#provenance).

---

## How it works

```
┌─ vast.ai box ────────────────────────────┐   ┌─ your machine (docker compose) ───────────────────────┐
│                                          │   │ haproxy's network namespace                           │
│  LM Studio server                        │   │                                                       │
│    127.0.0.1:1234                        │   │   sshd :61235  ◀──── autossh -R 127.0.0.1:8127:1234   │
│         ▲                                │   │     │                                                 │
│         │                                │   │     └─ 127.0.0.1:8127                                 │
│  autossh ────────────────────────────────┼───┼──────▶ be-vast  (HTTP check: /api/v1/models)           │
│  (per-instance key, one -R port only)    │   │              │                                        │
└──────────────────────────────────────────┘   │              ▼                                        │
                                               │        fe-vast :8128  ──▶ OpenCode / curl             │
                                               │                                                       │
                                               │   vast manager (127.0.0.1:8129)                       │
                                               │     └─ POST /create, /destroy                         │
                                               │   haproxy :8080 ──▶ manager UI                        │
                                               └───────────────────────────────────────────────────────┘
```

1. You open the manager, search vast.ai offers, pick a model and a context
   length, and rent one.
2. The manager creates the instance with a small `onstart.sh` and a fresh
   ed25519 key. The key is written into a volume that sshd reads as a second
   `AuthorizedKeysFile`; it is restricted to forwarding exactly
   `127.0.0.1:8127` and cannot run a command.
3. On the box, `onstart.sh` installs LM Studio (`llmster`), starts its server on
   `127.0.0.1:1234`, and starts `autossh` back to this machine. sshd's host key
   is pinned in the instance's `known_hosts` at create time.
4. The manager talks to LM Studio **through the tunnel** and drives it with its
   REST API: download the model, load it with the chosen context, then download
   any extras. Progress is checked against what the box actually reports, so a
   reboot or a manager restart picks up where it left off.
5. haproxy's `be-vast` health check asks LM Studio for `/api/v1/models` and only
   passes when the response contains a non-empty `loaded_instances` array. That
   is the trick that makes `fe-vast` safe to point clients at: sshd's `-R`
   listener accepts TCP connections long before a model exists, so a plain TCP
   check would report "up" too early.

Nothing on the box is exposed to the internet. LM Studio binds loopback, and the
only inbound thing the box accepts is the one forwarded port on your sshd.

## Requirements

- Docker with Compose v2.
- A vast.ai account, credit, and an API key
  ([cloud.vast.ai/manage-keys](https://cloud.vast.ai/manage-keys/)).
- A machine the box can reach at `TUNNEL_HOST:61235`. If this compose stack is
  behind NAT, forward TCP 61235 to it; if it is a VPS, open it in the firewall.
  The box dials out, so no inbound access to the box is needed.
- Optional but recommended: a read-only Hugging Face token. LM Studio downloads
  with it instead of anonymously (faster, and gated repos work).
- Free ports `8080`, `8128`, and `61235` on the host (the first two are bound to
  loopback only).

The manager defaults to offers with an NVIDIA driver >= 550.54.14, at least
200 Mbps down, and reliability >= 0.98. The instance's disk defaults to 80 GB;
model weights are tens of GB, so check the size before renting.

## Quick start

```bash
git clone git@github.com:xen0bit/instavast.git
cd instavast

cp .env.example .env
$EDITOR .env          # at minimum: TUNNEL_HOST, AUTH_PASSWORD, VAST_API_KEY

docker compose up -d --build
```

Open <http://localhost:8080>. The browser asks for the `AUTH_USERNAME` /
`AUTH_PASSWORD` you set; the page shows "idle" until you rent something.

> Use `localhost`, not `127.0.0.1`: `PUBLIC_ORIGIN` must match the URL exactly,
> and rent/destroy POSTs are refused otherwise.

In the UI:

1. Set the offer filters (VRAM, price/hour, disk, country excludes).
2. Enter the model: an LM Studio catalog id like `qwen/qwen3-30b-a3b`, or a
   `https://huggingface.co/...` link to a GGUF repo. For a Hugging Face link you
   can also pick a quantization (e.g. `Q4_K_M`); search will tell you which ones
   the repo has.
3. Pick a context length. It is capped at the model's maximum; a long context
   needs VRAM for the KV cache on top of the weights.
4. **Search offers**, then **Rent** on one.

The status card walks through `Provision → Install LM Studio → Download → Load
on GPU → Serving`. The first boot takes a few minutes (installing LM Studio is
the slow part); the page shows `onstart.sh`'s steps while it waits. Downloads
show size and speed, and the page shows the hourly rate and running spend.

When it says **Serving**, the endpoint is up:

```bash
curl -s http://127.0.0.1:8128/v1/models | jq
```

**Destroy the instance when you are done.** You pay by the hour until you do.

## Using it from OpenCode

`opencode/bootstrap-opencode.sh` writes the endpoint into OpenCode's config once
the box is serving:

```bash
./opencode/bootstrap-opencode.sh
```

It needs `curl`, `jq`, and `python3`. It asks the native LM Studio API for the
model list and the context each model was loaded with, then merges a native
OpenCode 2 provider named `vast` into `~/.config/opencode/opencode.jsonc`,
leaving every other provider and setting in that file alone. With no instance
serving it prints a message and changes nothing.

Restart OpenCode (or reload its config), then pick a `vast/...` model. The
generated block looks like this:

```jsonc
{
  "providers": {
    "vast": {
      "name": "vast.ai GPU",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8128/v1",
        "timeout": 21600000,
        "headerTimeout": 21600000,
        "chunkTimeout": 21600000
      },
      "models": {
        "qwen/qwen3-30b-a3b": {
          "name": "Qwen3 30B A3B",
          "limit": { "context": 262144, "output": 64000 }
        }
      }
    }
  }
}
```

The six-hour timeouts matter: a long prompt is processed before the first byte
comes back, and OpenCode's default chunk timeout is far shorter than a slow GPU
run. Run the script again after renting a different model (the manager is the
source of truth; the bootstrap only mirrors what is loaded).

If OpenCode runs in another container on this compose network, point it at
`http://haproxy:8128` and run the bootstrap with
`VAST_API=http://haproxy:8128`. From another machine you would have to change
the `ports:` entry in `docker-compose.yml` to publish 8128 more widely, which
also exposes an unauthenticated model server: do that only behind a VPN or an
authenticating proxy.

You can also just use the API directly:

```bash
curl -s http://127.0.0.1:8128/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"qwen/qwen3-30b-a3b",
       "messages":[{"role":"user","content":"hello"}]}' | jq
```

## Configuration

All of it lives in `.env` (gitignored). `docker compose` reads it for
interpolation, and the manager receives it via `env_file`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TUNNEL_HOST` | *(required)* | Public hostname/IP the box SSHes back to. Not `localhost`. |
| `TUNNEL_PORT` | `61235` | sshd port. Must match the publish in `docker-compose.yml` and the `-p` in `sshtunnel/Dockerfile`. |
| `TUNNEL_LISTEN` | `8127` | Loopback port the box forwards LM Studio to. `be-vast` checks it. |
| `PUBLIC_ORIGIN` | `http://localhost:8080` | URL the manager is served at; used for the same-origin POST check. |
| `AUTH_USERNAME` | `admin` | HTTP Basic auth user for the manager UI. |
| `AUTH_PASSWORD` | *(required)* | HTTP Basic auth password. The manager refuses to start without it. |
| `VAST_API_KEY` | *(required)* | vast.ai API key. |
| `HF_TOKEN` | empty | Optional read-only Hugging Face token for model downloads on the box. |
| `VAST_DEFAULT_MODEL` | `qwen/qwen3-30b-a3b` | Prefilled model in the rent form. |
| `VAST_DEFAULT_CTX` | `262144` | Prefilled context length. |
| `VAST_EXCLUDE_COUNTRIES` | `CN` | Comma/space separated country codes excluded from offer search. |
| `VAST_IMAGE` | `nvidia/cuda:12.4.1-runtime-ubuntu22.04` | Base image for the instance. |
| `VAST_MIN_DRIVER` | `550.54.14` | Minimum NVIDIA driver (LM Studio's CUDA engine needs 12.4). |
| `VAST_LABEL` | `instavast` | Label applied to the instance; the manager only manages instances with it. |

Other knobs (`RECONCILE_SECONDS`, `VAST_POLL_SECONDS`, `VIEWER_SECONDS`) are
read by the manager with sane defaults; see `vast/src/vast/__init__.py`.

The bootstrap script accepts `VAST_API`, `OPENCODE_CONFIG`,
`OPENCODE_CONTEXT_LIMIT`, and `OPENCODE_OUTPUT_LIMIT`.

## Operations

- **One instance at a time.** The manager refuses a second create; destroy the
  current one first.
- **State survives restarts.** The model/context/download intent is in the
  `vast-state` volume, but what is downloaded or loaded is always re-read from
  the box. Restarting the manager (or rebooting the box) resumes; it does not
  re-rent.
- **The tunnel reconnects on its own.** `autossh` and a restart loop on the box
  survive sshd restarts and dropped connections.
- **Destroy revokes the key.** The per-instance public key is removed from the
  volume; a destroyed box cannot reconnect even if it still has its private
  half.
- **Host keys persist** in the `ssh-hostkeys` volume. Do not delete it while an
  instance exists: the box pins the host key, and a new set locks it out.
- **Logs:** `docker compose logs -f vast` (reconciler and download progress),
  `docker compose logs -f ssh-tunnel` (sshd). The manager UI shows
  `onstart.sh`'s step lines while the box installs. haproxy stats are at
  `http://127.0.0.1:8404/hapstats` inside the namespace:
  `docker compose exec haproxy curl -s 127.0.0.1:8404/hapstats`.
- **Stopping the stack does not stop billing.** If you `docker compose stop` /
  `down` with an instance running, the box keeps running and charging. Bring the
  stack back up (the named volumes survive `down`) and destroy from the UI, or
  destroy it in vast.ai's console. Do not `docker compose down -v` with an
  instance alive: that deletes the key and state volumes.
- **Cost:** shown live in the UI (rate × uptime). Destroying the instance stops
  billing; its disk and models go with it.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `vast` container exits immediately | `TUNNEL_HOST` or `AUTH_PASSWORD` is unset. The log names the missing variable. |
| Manager returns 401 / browser keeps prompting | Wrong `AUTH_USERNAME`/`AUTH_PASSWORD`. With curl, pass `-u user:password`. |
| Rent/destroy POST returns 403 | `PUBLIC_ORIGIN` does not match the browser's URL. Use `http://localhost:8080` or update `.env`. |
| Page shows `vast API: ...` | Bad/expired `VAST_API_KEY`, or no credit. |
| No offers | Loosen VRAM/price/reliability/disk filters, allow unverified hosts, or clear the country excludes. Driver >= `VAST_MIN_DRIVER` is required. |
| Stuck on `Provision` | vast is pulling the image/starting the container. Give it a few minutes. |
| Stuck on `Install LM Studio`, tunnel down | The box cannot reach `TUNNEL_HOST:61235` (firewall, DNS, wrong host). Check `docker compose logs ssh-tunnel` and the box's `/var/log/instavast-tunnel.log`. |
| Tunnel listening, `be-vast` still DOWN | No model is loaded yet, or the load failed. Check the status card; `docker compose exec haproxy curl -s 127.0.0.1:8127/api/v1/models` shows what LM Studio reports. |
| `503` from `127.0.0.1:8128` | Expected: the backend is down because no instance is serving. `be-vast` only passes with a loaded model. |
| Download fails | Check disk size and the model/quantization. With a gated Hugging Face repo, `HF_TOKEN` must have access. |
| "downloaded, but LM Studio does not list exactly one new model" | A Hugging Face link that LM Studio filed under an unexpected key. Use a catalog id, or download the model by hand from the UI and load it there. |
| `no tunnel key on file` | The `vast-tunnel-keys` volume was removed. That instance can never reconnect: destroy and rent again. |
| OpenCode has no `vast` model | Run the bootstrap once the manager says Serving, then restart OpenCode. |
| `ssh-keyscan found no host keys` on create | `ssh-tunnel` is not up yet or crashed. `docker compose ps`, then retry. |

## Security notes

- LM Studio has **no authentication**. It binds `127.0.0.1` on the box and is
  reachable only through the SSH tunnel. The tunnel listener (`8127`) is not
  published.
- Instance keys are locked down with
  `restrict,port-forwarding,permitlisten="127.0.0.1:8127",command="/bin/false"`.
  They cannot open local (`-L`) or dynamic (`-D`) forwards, so they cannot turn
  your sshd into a proxy for anything else on the loopback.
- sshd allows key auth only, with host keys pinned on the client side.
- The manager UI is protected by HTTP Basic auth (`AUTH_USERNAME` /
  `AUTH_PASSWORD`). `/healthz` is the only unauthenticated path and returns just
  `{"ok": true}` for the container healthcheck. Basic auth is only as private as
  the transport: over plain HTTP the password is readable on the wire, so keep
  it on loopback or terminate TLS at a reverse proxy.
- `fe-vast` (and LM Studio behind it) has no authentication. Both are published
  on host loopback only. If you need the endpoint remotely, put an
  authenticating proxy or a VPN in front; do not publish it directly.
- `.env` contains spend-capable credentials. It is gitignored; keep it that way.
  The Hugging Face token reaches the box's environment, where the host can read
  it: use a dedicated read-only token.
- Anyone with the `vast-tunnel-keys` volume can forward that one port. Treat the
  Docker volumes like the credentials they are.

## What is not included

This is the GPU-rental path only. The original stack also had TLS/certbot,
Authelia forward-auth (replaced here by the manager's HTTP Basic auth), HTTP/3
tuning, local Ollama/vLLM/LM Studio fallbacks, a ttyd + OpenCode image full of
unrelated tooling, and MCP servers. None of that is needed to rent a GPU and use
it, and leaving it out keeps the moving parts visible. If you add a reverse
proxy, remember to update `PUBLIC_ORIGIN`, and keep `fe-vast` out of any
unauthenticated public listener.

## Files

```
docker-compose.yml            haproxy + sshd + manager, shared netns
.env.example                  copy to .env
haproxy/
  Dockerfile                  official haproxy + curl for the healthcheck
  haproxy.cfg                 be-vast (model-aware check), fe-vast, manager UI
sshtunnel/
  Dockerfile                  sshd on 61235, keys only, remote forwarding only
  entrypoint.sh               generates host keys on first start
  authorized_keys             optional extra keys (the manager writes its own)
vast/                         the manager
  src/vast/__init__.py        rent/destroy, reconciler, LM Studio REST client
  src/vast/onstart.sh         runs on the box: install and start LM Studio + tunnel
  src/vast/templates/         the web UI
opencode/
  bootstrap-opencode.sh       writes the vast provider into OpenCode's config
```

## Provenance

Extracted from the homelab `infrastructure` repo's `vast/`, `sshtunnel/`,
`haproxy/`, and `ttyd/bootstrap-opencode.sh`. The manager, `onstart.sh`, the SSH
key restrictions, and the `be-vast` health check are the same code; the rest of
the stack (other services, TLS, auth, local model fallbacks, OpenCode tooling)
was stripped. The ttyd container was replaced by the bootstrap script, because
that was the only part of it this flow needed.
