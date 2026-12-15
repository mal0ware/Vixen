#!/usr/bin/env bash
# One-time hardening for a fresh Ubuntu 24.04 server. Read it before running.
# Run as root from the server console or the first SSH session:
#   bash bootstrap.sh "ssh-ed25519 AAAA... mal@pc"
# Afterwards: SSH only as `vixen`, by key, and only over Tailscale.
set -euo pipefail
pubkey="${1:?pass your SSH public key as the first argument}"

apt-get update
apt-get -y upgrade
apt-get -y install ca-certificates curl ufw unattended-upgrades fail2ban git
dpkg-reconfigure -f noninteractive unattended-upgrades

# A non-root user that owns the app and can run docker.
id vixen >/dev/null 2>&1 || adduser --disabled-password --gecos "" vixen
install -d -m 700 -o vixen -g vixen /home/vixen/.ssh
echo "$pubkey" > /home/vixen/.ssh/authorized_keys
chown vixen:vixen /home/vixen/.ssh/authorized_keys && chmod 600 /home/vixen/.ssh/authorized_keys

# SSH: keys only, no root, no passwords.
cat > /etc/ssh/sshd_config.d/10-vixen.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers vixen
CONF
systemctl reload ssh

# Docker (official repository).
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update && apt-get -y install docker-ce docker-ce-cli containerd.io docker-compose-plugin
usermod -aG docker vixen

# Tailscale; finish with `tailscale up` (opens a login link).
curl -fsSL https://tailscale.com/install.sh | sh

# Firewall: nothing comes in except SSH. Public SSH stays open for now so this
# session isn't cut off; close it once Tailscale works (README step 3).
ufw default deny incoming
ufw default allow outgoing
ufw allow in on tailscale0 to any port 22 proto tcp
ufw allow OpenSSH
ufw --force enable

install -d -m 700 /etc/vixen
install -d -o vixen -g vixen /opt/vixen
echo "Done. Next: tailscale up, then follow deploy/hetzner/README.md from step 4."
