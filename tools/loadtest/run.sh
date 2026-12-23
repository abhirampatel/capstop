#!/usr/bin/env bash
# Capstop load test (T3-17 / SPEC-slice3 check 11). Local only: prebuilt local images, the
# zero-delay fake as every provider upstream, loopback ports, torn down with `down -v` on exit.
#   ./run.sh sqlite            1 instance, SQLite,              100 req/s x 60 s  (A13: p95 overhead <= 25 ms)
#   ./run.sh multi             3 instances + Postgres 17, 300 req/s total x 60 s  (A13: p95 overhead <= 40 ms)
#   ./run.sh multi --dry-run   Postgres only: up, healthy, select version(), down
# Env: LOADTEST_RATE, LOADTEST_DURATION, LOADTEST_WARMUP (5 s, discarded), LOADTEST_IMAGE (capstop:s3),
#      LOADTEST_IMAGE_MULTI (capstop:s3-test), LOADTEST_PORT/LOADTEST_FAKE_PORT (sqlite: 18787/19999), LOADTEST_RESULTS (default <project>/loadtest/results),
#      LOADTEST_READY_TRIES (default 90, one /readyz poll per second).
# Exit: 0 pass, 1 ran but missed A13 / invariant, 2 setup error, 3 instances not ready.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$(cd "$HERE/../.." && pwd)"
RES="${LOADTEST_RESULTS:-$(cd "$BACKEND/.." && pwd)/loadtest/results}"
STAMP="$(date +%Y%m%d-%H%M%S)"  # box clock is IST
mkdir -p "$RES"
die() { echo "loadtest: error: $*" >&2; exit 2; }
dk() { if [ -w /var/run/docker.sock ]; then docker "$@"; else sudo -n docker "$@"; fi; }
port_free() { ! ss -ltn "sport = :$1" | grep -q LISTEN; }
PY="${LOADTEST_PYTHON:-python3}"
"$PY" -c 'import aiohttp' 2>/dev/null || die "$PY needs aiohttp (set LOADTEST_PYTHON)"

ENVF="$HERE/.env.loadtest"
mkenv() {  # throwaway local secrets, mode 600, gitignored, never printed
  ( umask 077
    { printf 'LOADTEST_PG_PASSWORD=%s\n' "$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
      printf 'LOADTEST_TOKEN=%s\n' "$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
      # compose interpolates every service, so non-multi runs get an inert placeholder
      if [ "$1" = multi ]; then printf 'LOADTEST_LICENSE=%s\n' "$("$PY" "$HERE/mklicense.py")"
      else printf 'LOADTEST_LICENSE=unused-outside-multi\n'; fi
      # sudo drops the caller's env, so compose interpolation reads everything from this file
      printf 'LOADTEST_PORT=%s\nLOADTEST_FAKE_PORT=%s\n' "${LOADTEST_PORT:-18787}" "${LOADTEST_FAKE_PORT:-19999}"
      for v in LOADTEST_IMAGE LOADTEST_IMAGE_MULTI; do [ -z "${!v:-}" ] || printf '%s=%s\n' "$v" "${!v}"; done
    } >"$ENVF" )
}
C=(compose -p capstop-loadtest -f "$HERE/compose.yml" --env-file "$ENVF")
W="$(mktemp -d /tmp/capstop-loadtest.XXXXXX)"
HDR="$W/auth.hdr"
cleanup() { dk "${C[@]}" --profile "$PROFILE" down -v -t 5 >/dev/null 2>&1 || true; rm -rf "$W" "$ENVF"; }

need_image() { dk image inspect "$1" >/dev/null 2>&1 || die "image $1 missing; build it locally first (see backend/BUILD.md)"; }
ready() {  # port — L5 /readyz is status-only via published ports; wait for status==ready (not healthz "ok")
  local body="" last_reason="" st="" reason="" i n="${LOADTEST_READY_TRIES:-90}"
  for i in $(seq 1 "$n"); do
    body="$(curl -s -m 2 "http://127.0.0.1:$1/readyz" || true)"
    st="$("$PY" -c 'import json,sys
try:
    j=json.loads(sys.stdin.read() or "")
except Exception:
    print("\t"); raise SystemExit
r=j.get("reason")
print(str(j.get("status") or "") + "\t" + ("" if r is None else str(r)))
' <<<"$body" 2>/dev/null || printf '\t')"
    reason="${st#*$'\t'}"; st="${st%%$'\t'*}"
    [ -n "$reason" ] && last_reason="$reason"
    [ "$st" = "ready" ] && return 0
    [ "$i" -lt "$n" ] && sleep 1
  done
  echo "loadtest: :$1 not ready (got: ${body:-no answer}${last_reason:+; reason: $last_reason})" >&2; return 1
}

scrape() {  # port -> $W/metrics/<port>.prom (bearer token from a 600 header file, never on argv)
  mkdir -p "$W/metrics"
  curl -s -H @"$HDR" "http://127.0.0.1:$1/metrics" >"$W/metrics/$1.prom" || true
}
leg() { "$PY" "$HERE/loadgen.py" --rate "$RATE" --duration "$DUR" --warmup "$WARM" "$@"; }
report() {  # scenario prefix ledger samples
  "$PY" "$HERE/postcheck.py" "$1" "$2.via.json" "$3" "$4" "$W/metrics" "$BUILD" >"$2.extra.json"
  local rc=0; "$PY" "$HERE/report.py" "$1" "$2.direct.json" "$2.via.json" "$2.extra.json" "$2" || rc=$?
  ln -sfn "$(basename "$2").md" "$RES/$1-latest.md"
  return $rc
}
BUILD="backend $(git -C "$BACKEND" rev-parse --abbrev-ref HEAD)@$(git -C "$BACKEND" rev-parse --short HEAD)"

sqlite() {
  RATE="${LOADTEST_RATE:-100}" DUR="${LOADTEST_DURATION:-60}" WARM="${LOADTEST_WARMUP:-5}" PROFILE=sqlite
  local IMG="${LOADTEST_IMAGE:-capstop:s3}"; need_image "$IMG"
  export LOADTEST_PORT="${LOADTEST_PORT:-18787}" LOADTEST_FAKE_PORT="${LOADTEST_FAKE_PORT:-19999}"
  local CP="$LOADTEST_PORT" FP="$LOADTEST_FAKE_PORT"
  for p in "$CP" "$FP"; do port_free "$p" || die "port $p busy (set LOADTEST_PORT / LOADTEST_FAKE_PORT)"; done
  BUILD="$BUILD, image $IMG $(dk image inspect -f '{{.Id}}' "$IMG" | cut -c8-19) (src label: $(dk image inspect -f '{{index .Config.Labels "org.forge.capstop.src"}}' "$IMG" 2>/dev/null || echo none))"
  mkenv sqlite; ( umask 077; printf 'Authorization: Bearer %s\n' "$(sed -n 's/^LOADTEST_TOKEN=//p' "$ENVF")" >"$HDR" )
  trap cleanup EXIT INT TERM
  dk "${C[@]}" --profile sqlite up -d >&2
  ready "$CP" || exit 3
  echo "loadtest: sqlite: $RATE req/s x ${DUR}s, $BUILD" >&2
  local P="$RES/sqlite-$STAMP"
  leg --mode direct --target "http://127.0.0.1:$FP/v1/chat/completions" --out "$P.direct.json"
  leg --mode capstop --run-prefix "lt-$STAMP" --target "http://127.0.0.1:$CP/v1/chat/completions" --out "$P.via.json"
  scrape "$CP"
  dk "${C[@]}" exec -T capstop-s python -c 'import sqlite3; c=sqlite3.connect("/data/capstop.db")
r=c.execute("select count(*), coalesce(sum(spent_nano),0), coalesce(sum(reserved_nano),0) from runs").fetchone()
o=c.execute("select count(*) from reservations where state=\"reserved\"").fetchone()[0]
print("|".join(map(str, (*r, o))))' >"$W/ledger.txt" 2>&1 || true
  dk "${C[@]}" logs --no-color capstop-s >"$P.capstop.log" 2>&1 || true
  report sqlite "$P" "$W/ledger.txt" -
}

multi() {
  PROFILE=multi
  if [ "${1:-}" = "--dry-run" ]; then
    PROFILE=pg; mkenv sqlite; trap cleanup EXIT INT TERM
    dk "${C[@]}" --profile pg up -d --wait postgres >&2
    dk "${C[@]}" exec -T postgres psql -U capstop -d capstop -Atc 'select version()'
    return
  fi
  RATE="${LOADTEST_RATE:-300}" DUR="${LOADTEST_DURATION:-60}" WARM="${LOADTEST_WARMUP:-5}"
  local IMG="${LOADTEST_IMAGE_MULTI:-capstop:s3-test}"; need_image "$IMG"
  for p in 18791 18792 18793 19991 19992 19993; do port_free "$p" || die "port $p busy"; done
  BUILD="$BUILD, image $IMG $(dk image inspect -f '{{.Id}}' "$IMG" | cut -c8-19) (src label: $(dk image inspect -f '{{index .Config.Labels "org.forge.capstop.src"}}' "$IMG" 2>/dev/null || echo none))"
  mkenv multi; ( umask 077; printf 'Authorization: Bearer %s\n' "$(sed -n 's/^LOADTEST_TOKEN=//p' "$ENVF")" >"$HDR" )
  trap cleanup EXIT INT TERM
  dk "${C[@]}" --profile multi up -d >&2
  for i in 1 2 3; do ready "1879$i" || { dk "${C[@]}" logs --no-color --tail 20 "capstop-$i" >&2; exit 3; }; done
  echo "loadtest: multi: $RATE req/s x ${DUR}s over 3 instances, $BUILD" >&2
  local P="$RES/multi-$STAMP" T=() D=()
  for i in 1 2 3; do T+=(--target "http://127.0.0.1:1879$i/v1/chat/completions"); D+=(--target "http://127.0.0.1:1999$i/v1/chat/completions"); done
  leg --mode direct "${D[@]}" --out "$P.direct.json"
  # check 8 invariant sampled inside the Postgres container every 50 ms during the via leg
  local Q="select count(*) from scopes where cap_nano is not null and spent_nano + reserved_nano > cap_nano"
  dk "${C[@]}" exec -T -d postgres sh -c "rm -f /tmp/inv; while [ ! -f /tmp/inv.stop ]; do psql -U capstop -d capstop -Atc '$Q' >>/tmp/inv; sleep 0.05; done"
  leg --mode capstop --run-prefix "lt-$STAMP" "${T[@]}" --out "$P.via.json"
  dk "${C[@]}" exec -T postgres sh -c 'touch /tmp/inv.stop; sleep 0.3; cat /tmp/inv' >"$W/samples.txt" || true
  for i in 1 2 3; do scrape "1879$i"; done
  dk "${C[@]}" exec -T postgres psql -U capstop -d capstop -Atc "select
    (select count(*) from scopes where kind='run'),
    (select coalesce(sum(spent_nano),0) from scopes where kind='run'),
    (select coalesce(sum(reserved_nano),0) from scopes),
    (select coalesce(sum(spent_nano),0) from scopes where kind='global'),
    (select count(*) from reservations where state='reserved'),
    ($Q)" >"$W/ledger.txt" 2>&1 || true
  dk "${C[@]}" logs --no-color postgres 2>&1 | grep -c 'deadlock detected' >"$P.deadlocks.txt" || true
  for i in 1 2 3; do dk "${C[@]}" logs --no-color "capstop-$i" >"$P.capstop-$i.log" 2>&1 || true; done
  report multi "$P" "$W/ledger.txt" "$W/samples.txt"
}

mode="${1:-}"; [ $# -gt 0 ] && shift
PROFILE=sqlite
case "$mode" in
  sqlite) sqlite "$@" ;;
  multi) multi "$@" ;;
  *) sed -n '2,9p' "$0"; exit 2 ;;
esac
