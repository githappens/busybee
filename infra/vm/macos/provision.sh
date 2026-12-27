#!/usr/bin/env bash
# Runs as the image's account (passwordless sudo) in a candidate cloned from
# the pinned public image. Unattended: installs the pinned Command Line Tools
# through softwareupdate and Nix from its pinned installer, names the host
# neutrally, and leaves the run's keys as the only way in: the image's
# published password no longer opens SSH, and Screen Sharing is off.
# Usage: provision.sh <clt label> <hostname> <host key> <nix url> <nix sha256>
set -euo pipefail
label=$1 name=$2 hostkey=$3 nix_url=$4 nix_sha256=$5

# First: until this is done anyone who reaches the guest can log in.
sudo -n tee /etc/ssh/sshd_config.d/010-busybee-lab.conf >/dev/null <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
EOF
sudo -n launchctl disable system/com.apple.screensharing
sudo -n launchctl bootout system/com.apple.screensharing 2>/dev/null || true

if ! xcode-select -p >/dev/null 2>&1; then
  # softwareupdate offers the Command Line Tools only while this marker exists.
  marker=/private/tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  sudo -n touch "$marker"
  listed=$(softwareupdate --list 2>&1 || true)
  if ! grep -qF "Label: $label" <<<"$listed"; then
    echo "provision.sh: softwareupdate does not offer '$label'" >&2
    exit 1
  fi
  sudo -n softwareupdate --install "$label"
  sudo -n rm -f "$marker"
fi
xcode-select -p >/dev/null

# The store stays unencrypted: an encrypted one waits for a password at boot.
installer=$(mktemp /private/tmp/nix-installer.XXXXXX)
curl -fsSL -o "$installer" "$nix_url"
echo "$nix_sha256  $installer" | shasum -a 256 -c - >/dev/null
chmod 0700 "$installer"
sudo -n "$installer" install macos --no-confirm --encrypt false \
  --extra-conf "experimental-features = nix-command flakes"
rm -f "$installer"

for kind in HostName LocalHostName ComputerName; do
  sudo -n scutil --set "$kind" "$name"
done

sudo -n install -m 0600 -o root -g wheel "$hostkey" /etc/ssh/ssh_host_ed25519_key
sudo -n ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key | sudo -n tee /etc/ssh/ssh_host_ed25519_key.pub >/dev/null
rm -rf "$(dirname "$hostkey")"
