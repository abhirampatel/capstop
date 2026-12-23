#!/bin/sh
# Fetch + verify the G1 test-image .debs against Debian's signed index. Local use only.
set -eu
cd "$(dirname "$0")"
M=https://deb.debian.org/debian
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
curl -fsS -o "$T/InRelease" "$M/dists/bookworm/InRelease"
mkdir -m700 "$T/gh"
gpg --homedir "$T/gh" --no-default-keyring --keyring /usr/share/keyrings/debian-archive-keyring.gpg \
    --batch --output "$T/Release" --decrypt "$T/InRelease" 2>/dev/null
curl -fsS -o "$T/Packages.xz" "$M/dists/bookworm/main/binary-amd64/Packages.xz"
want=$(awk '/^SHA256:/{f=1;next} /^[A-Z]/{f=0} f && $3=="main/binary-amd64/Packages.xz"{print $1}' "$T/Release")
[ "$want" = "$(sha256sum "$T/Packages.xz" | cut -d' ' -f1)" ]
xz -dc "$T/Packages.xz" > "$T/Packages"
while read -r sum file; do
  grep -q "^SHA256: $sum\$" "$T/Packages" || { echo "not in signed index: $file" >&2; exit 1; }
  curl -fsS -o "$file" "$M/pool/main/f/faketime/$file"
done < SHA256SUMS
sha256sum -c SHA256SUMS
