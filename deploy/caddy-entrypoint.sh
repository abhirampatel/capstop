#!/bin/sh
# Map CAPSTOP_TLS to Caddy snippets under /tmp (writable tmpfs).
# internal → tls internal, local_certs, no HSTS.
# auto|public|acme, or unset/empty → automatic TLS (Caddy defaults, no
# tls internal), HSTS on. Used so `caddy adapt` with only
# CAPSTOP_DOMAIN=capstop.example.com is the public profile (check 42).
set -eu
TLS_SNIP=/tmp/caddy-tls
HSTS_SNIP=/tmp/caddy-hsts
GLOBAL_SNIP=/tmp/caddy-global
printf '# none\n' > "$TLS_SNIP"
printf '# none\n' > "$HSTS_SNIP"
printf '# none\n' > "$GLOBAL_SNIP"

mode=$(printf '%s' "${CAPSTOP_TLS:-}" | tr 'A-Z' 'a-z')
case "$mode" in
	internal)
		printf 'local_certs\n' > "$GLOBAL_SNIP"
		printf 'tls internal\n' > "$TLS_SNIP"
		;;
	auto|public|acme|"")
		printf 'header Strict-Transport-Security "max-age=31536000; includeSubDomains"\n' > "$HSTS_SNIP"
		;;
	*)
		echo "caddy: unknown CAPSTOP_TLS=${CAPSTOP_TLS} (want internal|auto|public|acme)" >&2
		exit 1
		;;
esac

if [ "${1:-}" = "caddy" ]; then
	shift
fi
exec caddy "$@"
