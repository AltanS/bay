#!/usr/bin/env bash
# Make a Redis with `appendonly yes` load a dump.rdb that was just restored.
#
#   restore-redis-aof.sh <container> <databases> <appendfilename> [<appenddirname>]
#
# With `appendonly yes` Redis reads only its append-only file (AOF) at start and
# ignores dump.rdb, so a restored dump.rdb alone brings the old data back. This
# script runs while <container> is stopped and /data/dump.rdb is in place:
#
#   1. it moves the old AOF aside (/data/<name>.pre-restore-<time>),
#   2. it starts a one-shot server from the same image on the same volumes, with
#      no network and `--appendonly no`, so that server loads dump.rdb,
#   3. it turns `appendonly` on there, which writes a new AOF from that data,
#   4. it stops that server and removes its container.
#
# The last line of stdout is `keys=<n> expires=<n> aside=<time>`: the keys of the
# snapshot, how many of them expire, and the suffix of the old AOF.
#
# On any failure the old AOF goes back, so <container> starts with the data it
# had before. <appenddirname> is empty for Redis 6 and older (one AOF file).
set -euo pipefail

CONTAINER=$1
DATABASES=$2
AOF_FILE=$3
AOF_DIR=${4:-}

HELPER="bay-restore-aof-${CONTAINER}"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
# Seconds between two looks at the one-shot server, and how many looks.
POLL=${BAY_RESTORE_AOF_POLL:-2}
TRIES=1800
MOVED=""

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

# No -v: the helper has the volumes of the real container.
drop_helper() {
  docker rm -f "$HELPER" > /dev/null 2>&1 || true
}

# The options every helper container gets. The user of the real container, so
# that the new files belong to it (the image entrypoint does that for root).
IMAGE=$(docker inspect --format '{{.Image}}' "$CONTAINER")
RUN_AS=$(docker inspect --format '{{.Config.User}}' "$CONTAINER")
OPTIONS=(--name "$HELPER" --network none --volumes-from "$CONTAINER")
if [ -n "$RUN_AS" ]; then
  OPTIONS+=(--user "$RUN_AS")
fi

# in_data <sh script> [args...]: run a short script in /data of the volume.
in_data() {
  local script=$1
  shift
  drop_helper
  docker run "${OPTIONS[@]}" --entrypoint sh "$IMAGE" -ec "cd /data; $script" sh "$@"
}

# What is at the old name now is the unfinished file of the one-shot server.
put_back() {
  # shellcheck disable=SC2016  # the script expands in the container
  in_data 'stamp=$1; shift
    for name in "$@"; do
      if [ -e "$name.pre-restore-$stamp" ]; then
        rm -rf "$name"
        mv "$name.pre-restore-$stamp" "$name"
      fi
    done' "$STAMP" "${AOF_DIR:-appendonlydir}" "$AOF_FILE"
}

finish() {
  local rc=$?
  if [ "$rc" -ne 0 ] && [ -n "$MOVED" ]; then
    if put_back; then
      echo "The old append-only file is back in place; ${CONTAINER} keeps the data it had." >&2
    else
      echo "ERROR: could not put the old append-only file back. It is in the volume of ${CONTAINER} as /data/*.pre-restore-${STAMP}." >&2
    fi
  fi
  drop_helper
  exit "$rc"
}
trap finish EXIT

cli() {
  docker exec "$HELPER" redis-cli "$@"
}

helper_runs() {
  [ "$(docker inspect --format '{{.State.Running}}' "$HELPER" 2> /dev/null)" = true ]
}

# ── 1. The old AOF goes aside ──────────────────────────────────────────────

MOVED=yes
# shellcheck disable=SC2016  # the script expands in the container
in_data 'stamp=$1; shift
  [ -f dump.rdb ] || { echo "ERROR: no dump.rdb in /data" >&2; exit 1; }
  for name in "$@"; do
    [ ! -e "$name" ] || mv "$name" "$name.pre-restore-$stamp"
  done' "$STAMP" "${AOF_DIR:-appendonlydir}" "$AOF_FILE"

# ── 2. A one-shot server loads dump.rdb ────────────────────────────────────

SERVER=(redis-server --dir /data --dbfilename dump.rdb --appendonly no --save ""
  --databases "$DATABASES" --appendfilename "$AOF_FILE")
if [ -n "$AOF_DIR" ]; then
  SERVER+=(--appenddirname "$AOF_DIR")
fi
drop_helper
docker run -d "${OPTIONS[@]}" "$IMAGE" "${SERVER[@]}" > /dev/null

LOADED=""
for _ in $(seq 1 "$TRIES"); do
  if ! helper_runs; then
    docker logs --tail 20 "$HELPER" >&2 || true
    fail "the one-shot server stopped while it loaded dump.rdb"
  fi
  # It answers LOADING until the whole file is in memory.
  if [ "$(cli PING 2> /dev/null || true)" = PONG ]; then
    LOADED=yes
    break
  fi
  sleep "$POLL"
done
[ -n "$LOADED" ] || fail "the one-shot server did not load dump.rdb in time"

# `db0:keys=3,expires=1,...`, one line per database that holds keys.
COUNTS=$(cli INFO keyspace | awk -F '[=,]' '/^db[0-9]+:keys=/ { k += $2; e += $4 }
  END { printf "keys=%d expires=%d", k, e }')

# ── 3. It writes the new AOF ───────────────────────────────────────────────

REPLY=$(cli CONFIG SET appendonly yes)
[ "$REPLY" = OK ] || fail "the one-shot server refused appendonly yes: ${REPLY}"

WRITTEN=""
for _ in $(seq 1 "$TRIES"); do
  helper_runs || fail "the one-shot server stopped while it wrote the append-only file"
  STATE=$(cli INFO persistence | tr -d '\r')
  case "$STATE" in
    *aof_last_bgrewrite_status:err*) fail "the one-shot server could not write the append-only file (disk full?)" ;;
    *aof_rewrite_in_progress:1* | *aof_rewrite_scheduled:1*) ;;
    *aof_enabled:1*)
      WRITTEN=yes
      break
      ;;
  esac
  sleep "$POLL"
done
[ -n "$WRITTEN" ] || fail "the one-shot server did not write the append-only file in time"

# ── 4. It stops cleanly ────────────────────────────────────────────────────

docker stop -t 120 "$HELPER" > /dev/null
CODE=$(docker inspect --format '{{.State.ExitCode}}' "$HELPER")
[ "$CODE" = 0 ] || fail "the one-shot server ended with exit code ${CODE}"

echo "${COUNTS} aside=${STAMP}"
