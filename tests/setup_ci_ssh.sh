#!/usr/bin/env bash
set -euo pipefail

mkdir -p ~/.ssh
chmod 700 ~/.ssh
fixture_dir=$(mktemp -d "$HOME/.ssh/orca-offload.XXXXXX")
port=22222
ssh-keygen -q -t ed25519 -N '' -f "$fixture_dir/client"
ssh-keygen -q -t ed25519 -N '' -f "$fixture_dir/host"
cp "$fixture_dir/client.pub" "$fixture_dir/authorized_keys"
chmod 600 "$fixture_dir/authorized_keys"
printf '[127.0.0.1]:%s %s\n' "$port" "$(cut -d ' ' -f 1,2 "$fixture_dir/host.pub")" > "$fixture_dir/known_hosts"

cat >> ~/.ssh/config <<EOF

Host orca-offload-ci
  HostName 127.0.0.1
  Port $port
  User $(id -un)
  UserKnownHostsFile $fixture_dir/known_hosts
  StrictHostKeyChecking yes
  IdentityFile $fixture_dir/client
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config

cat > "$fixture_dir/sshd_config" <<EOF
ListenAddress 127.0.0.1
Port $port
HostKey $fixture_dir/host
AuthorizedKeysFile $fixture_dir/authorized_keys
AllowUsers $(id -un)
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowTcpForwarding no
AllowAgentForwarding no
PermitTTY no
X11Forwarding no
PidFile $fixture_dir/sshd.pid
UsePAM yes
EOF

sudo install -d -m 0755 /run/sshd
sudo /usr/sbin/sshd -t -f "$fixture_dir/sshd_config"
sudo /usr/sbin/sshd -E "$fixture_dir/sshd.log" -f "$fixture_dir/sshd_config"
if ! ssh -o BatchMode=yes orca-offload-ci true; then
  sudo cat "$fixture_dir/sshd.log"
  exit 1
fi
