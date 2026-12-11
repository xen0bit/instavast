#!/bin/bash
# Runs on the vast.ai instance (vast's onstart, on every start of the box).
# Installs LM Studio headless (llmster), starts its server, and dials home to
# ssh-tunnel, exposing it on the host's 127.0.0.1:8127. Models are downloaded
# and loaded by the vast service through that tunnel (LM Studio's REST API),
# which is how its page shows their progress. Kept small: vast caps the
# onstart text. Secrets arrive as env vars.
set -u
# Everything goes to our log file. fd 3 keeps vast's stdout (the container's
# log, which `vastai logs` reads): one "vast-step:" line per step there is
# what the page shows until the tunnel is up.
exec 3>&1 >>/var/log/instavast-onstart.log 2>&1
step() { echo "== $*"; echo "vast-step: $*" >&3; }
fail() { step "FAILED: $*"; }
step start
export HOME=/root PATH=/root/.lmstudio/bin:$PATH DEBIAN_FRONTEND=noninteractive
command -v autossh >/dev/null || { step apt; apt-get update -y && apt-get install -y --no-install-recommends ca-certificates curl autossh libatomic1 libgomp1 || fail apt; }
# nvidia-smi is visible here, so the installer picks the +cuda12 bundle.
# Not `curl | sh`: a failed download ran sh on nothing, which "succeeded".
# The installer's own bundle download has no retries, hence the loop.
for i in 1 2 3; do
  command -v lms >/dev/null && break
  step llmster
  curl -fsSL --retry 5 --retry-all-errors -o /tmp/lms-install.sh https://lmstudio.ai/install.sh &&
    sh /tmp/lms-install.sh --no-modify-path || sleep 10
done
command -v lms >/dev/null || { fail llmster; exit 1; }
# A Hugging Face token makes LM Studio's downloads authenticated (not throttled
# as anonymous). Off its proxy, so the token goes to huggingface.co only. The
# daemon fills in the rest of settings.json from its defaults.
[ -n "${HF_TOKEN:-}" ] && (umask 077; printf '{"useHFProxy":false,"hfDownloadToken":"%s"}\n' "$HF_TOKEN" >~/.lmstudio/settings.json)
step daemon
lms daemon up || fail daemon
# The daemon lists no runtimes until it has indexed extensions/ (~40s cold).
step runtime
for _ in $(seq 180); do lms runtime ls 2>&1 | grep -q llama.cpp && break; sleep 1; done
# The x64 bundle comes with a CUDA engine; the arm64 one (GB10) does not.
sleep 5; lms runtime ls | grep -q cuda || lms runtime get llama.cpp:cuda --yes || fail runtime-get
# Pick the CUDA engine by hand: the default can be the CPU one (no GPU seen at
# all). No `runtime update`: it selected the CPU engine it had just updated.
lms runtime select "$(lms runtime ls | grep -o 'llama[^ @]*cuda[^ @]*' | head -1)" --latest || fail runtime
lms runtime survey
step server
lms server start --port 1234 --bind 127.0.0.1 || fail server
# Tunnel as soon as the server answers. haproxy's check on fe-vast passes only
# once a model is loaded, so no traffic is sent here before then.
umask 077; mkdir -p ~/.ssh
echo "$TUNNEL_KEY_B64" | base64 -d >~/.ssh/instavast_tunnel
echo "$TUNNEL_KNOWN_HOSTS_B64" | base64 -d >~/.ssh/known_hosts_instavast
# autossh restarts ssh when it dies. The loop restarts autossh when it gives up,
# e.g. ExitOnForwardFailure while sshd still holds the previous session's port.
export AUTOSSH_GATETIME=0
nohup bash -c 'while :; do
  autossh -M 0 -N -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
    -o ConnectTimeout=10 -o ExitOnForwardFailure=yes -o BatchMode=yes \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$HOME/.ssh/known_hosts_instavast \
    -i $HOME/.ssh/instavast_tunnel -p "$TUNNEL_PORT" "root@$TUNNEL_HOST" \
    -R "127.0.0.1:$TUNNEL_LISTEN:127.0.0.1:1234"
  sleep 5
done' >>/var/log/instavast-tunnel.log 2>&1 &
step tunnel
