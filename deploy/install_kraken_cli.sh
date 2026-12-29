#!/usr/bin/env bash
# Installs the pinned Kraken CLI at ~/kraken-cli/kraken. Run once ON the
# quant box; runner/crypto.py cannot run without it. Upgrading means
# changing both lines below, so a new release is never picked up by itself.
set -euo pipefail

VERSION=v0.6.0
SHA256=c1a15f912e92f0a3cbe43684547a6db8fb64e0be8fa26178ce49746a1d64aafb
NAME=kraken-cli-x86_64-unknown-linux-gnu

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -sSfL -o "$tmp/kraken.tgz" \
  "https://github.com/krakenfx/kraken-cli/releases/download/${VERSION}/${NAME}.tar.gz"
echo "${SHA256}  $tmp/kraken.tgz" | sha256sum -c -
tar -xzf "$tmp/kraken.tgz" -C "$tmp"
mkdir -p "$HOME/kraken-cli"
install -m 755 "$tmp/${NAME}/kraken" "$HOME/kraken-cli/kraken"
"$HOME/kraken-cli/kraken" --version
