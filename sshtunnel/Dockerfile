# Pinned, not :latest: 26.04 ships OpenSSH 10.2, which has the post-quantum
# hybrid key exchange (mlkem768x25519-sha256) that KexAlgorithms below lists first.
FROM ubuntu:26.04

RUN apt-get update -y
RUN DEBIAN_FRONTEND=noninteractive apt-get install -y unminimize
RUN yes | unminimize

RUN apt-get update -y
RUN apt install -y openssh-server locales

RUN sed -i 's/^# *\(en_US.UTF-8\)/\1/' /etc/locale.gen

RUN locale-gen

RUN echo "export LC_ALL=en_US.UTF-8" >> ~/.bashrc
RUN echo "export LANG=en_US.UTF-8" >> ~/.bashrc
RUN echo "export LANGUAGE=en_US.UTF-8" >> ~/.bashrc

RUN mkdir -p /run/sshd

# Host keys live in the ssh-hostkeys volume (mounted at /etc/ssh/hostkeys),
# not in the image, so they survive rebuilds. Clients pin them: the vast boxes
# get them in known_hosts with StrictHostKeyChecking=yes, so a new set would
# lock every box out. The ones the package generated are dropped; the
# entrypoint creates any that are missing from the mount on first start.
RUN rm -f /etc/ssh/ssh_host_* && mkdir -p /etc/ssh/hostkeys
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh
RUN mkdir -p /root/.ssh && chmod 700 /root/.ssh

COPY authorized_keys /root/.ssh/authorized_keys

RUN chmod 600 /root/.ssh/authorized_keys

# Expects
# autossh -M 0 -N -o "ObscureKeystrokeTiming=no" -o "ServerAliveInterval 15" -o "ServerAliveCountMax 3" -o "ConnectTimeout 10" -o "ExitOnForwardFailure yes" -i ~/.ssh/id_rsa -p 61235 root@example.com -R 127.0.0.1:8089:127.0.0.1:11434
# The vast service (vast/) also rents GPU boxes that connect in with
#   -R 127.0.0.1:8127:127.0.0.1:1234
# using a per-instance key it writes to /etc/ssh/vast/authorized_keys (a named
# volume shared with it; root-owned, which StrictModes requires). Those keys
# carry restrict,port-forwarding,permitlisten="127.0.0.1:8127",command="/bin/false"
# (no shell: restrict alone still allows commands) and are removed
# when the instance is destroyed.
#
# Keys only, and only the -R forwards above: no -L/-D, which would hand any
# key a SOCKS proxy onto every loopback service in haproxy's netns.
#
# ClientAlive* drops a dead client within ~45s and frees its -R listener, so
# the client's reconnect (ExitOnForwardFailure=yes) can bind the port again.
# KexAlgorithms: post-quantum hybrids first, classical X25519 kept as a
# fallback so that clients without ML-KEM/sntrup still connect.
ENTRYPOINT [ "/usr/local/bin/entrypoint.sh", "/usr/sbin/sshd", "-D", "-u", "0", "-p", "61235", \
  "-o", "KexAlgorithms=mlkem768x25519-sha256,sntrup761x25519-sha512,curve25519-sha256,curve25519-sha256@libssh.org", \
  "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no", \
  "-o", "PermitRootLogin=prohibit-password", "-o", "AllowTcpForwarding=remote", \
  "-o", "X11Forwarding=no", "-o", "AllowAgentForwarding=no", \
  "-o", "AuthorizedKeysFile=/root/.ssh/authorized_keys /etc/ssh/vast/authorized_keys", \
  "-o", "ClientAliveInterval=15", "-o", "ClientAliveCountMax=3", \
  "-h", "/etc/ssh/hostkeys/ssh_host_ed25519_key", \
  "-h", "/etc/ssh/hostkeys/ssh_host_ecdsa_key", \
  "-h", "/etc/ssh/hostkeys/ssh_host_rsa_key" ]