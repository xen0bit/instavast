#!/bin/sh
# Creates sshd's host keys in the ./data/sshtunnel/hostkeys bind mount the
# first time, then runs sshd (the arguments, see the Dockerfile). Existing
# keys are never replaced: tunnel clients pin them.
set -eu
dir=/etc/ssh/hostkeys
for t in ed25519 ecdsa rsa; do
  if [ ! -s "$dir/ssh_host_${t}_key" ]; then
    echo "entrypoint: generating $t host key in $dir"
    ssh-keygen -q -t "$t" -N "" -C "" -f "$dir/ssh_host_${t}_key"
  fi
done
exec "$@"
