#!/usr/bin/env bash
# Start pgrust + official postgres:18 (docker/compose.yaml) and run the Python
# differential harness (docker/sql_compare.py) against both.
#
# Usage: docker/run_pyacidtest_harness.sh [wrapper options] [sql_compare.py args...]
#
# Wrapper options:
#   --build            rebuild the pgrust image before starting (after code changes)
#   --down             stop the containers when done (data volumes are kept)
#   --pgrust-port N    host port for pgrust     (default: running container's, else 5433,
#                      else the next free port)
#   --postgres-port N  host port for postgres18 (default: same rule, from 5434)
#   -h, --help
#
# Everything else goes to sql_compare.py, e.g.:
#   docker/run_pyacidtest_harness.sh                              # docker/sql-diff/*.sql
#   docker/run_pyacidtest_harness.sh docker/sql-diff/planner.sql --verbose-plans
#   docker/run_pyacidtest_harness.sh ~/my-tests/ --snapshot write --fail-on-worse
#   docker/run_pyacidtest_harness.sh --build --down               # CI-style full run
#   docker/sql_compare.py --help                                  # harness options
#
# Results: docker/sql-diff/results/ (NAME.compare.json, NAME.compare.csv, summary.json).
# Exit status: sql_compare.py's (0 identical, 1 diverged, 2 setup error).
set -Eeuo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
compose_file="$script_dir/compose.yaml"
build=0
down=0
pgrust_port="${PGRUST_PORT:-}"
postgres_port="${POSTGRES18_PORT:-}"
passthrough=()

die() { echo "run_pyacidtest_harness: $*" >&2; exit 2; }
log() { echo "run_pyacidtest_harness: $*" >&2; }
usage() { sed -n '2,/^set -Eeuo/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
	case "$1" in
		--build)         build=1; shift ;;
		--down)          down=1; shift ;;
		--pgrust-port)   pgrust_port="${2:?}"; shift 2 ;;
		--postgres-port) postgres_port="${2:?}"; shift 2 ;;
		-h|--help)       usage; exit 0 ;;
		*)               passthrough+=("$1"); shift ;;
	esac
done

command -v docker >/dev/null || die "docker not found"
docker info >/dev/null 2>&1 || die "docker engine not reachable (is Rancher Desktop running?)"
command -v uv >/dev/null || die "uv not found; install it: brew install uv  (or: curl -LsSf https://astral.sh/uv/install.sh | sh)"

port_busy() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

# Host port a running compose container already publishes, if any.
current_port() { docker port "$1" 5432/tcp 2>/dev/null | sed -n 's/.*:\([0-9][0-9]*\)$/\1/p' | head -1; }

pick_port() { # container default
	local p
	p="$(current_port "$1")"
	if [ -n "$p" ]; then echo "$p"; return; fi
	p="$2"
	while port_busy "$p"; do
		log "port $p is in use, trying $((p + 1)) for $1"
		p=$((p + 1))
	done
	echo "$p"
}

[ -n "$pgrust_port" ]   || pgrust_port="$(pick_port pgrust 5433)"
[ -n "$postgres_port" ] || postgres_port="$(pick_port postgres18 5434)"
[ "$pgrust_port" != "$postgres_port" ] || die "pgrust and postgres18 cannot share port $pgrust_port"
export PGRUST_PORT="$pgrust_port" POSTGRES18_PORT="$postgres_port"

# A running container bound to another port than requested must be recreated.
for c in pgrust:"$pgrust_port" postgres18:"$postgres_port"; do
	name="${c%%:*}" want="${c##*:}" have="$(current_port "${c%%:*}")"
	if [ -n "$have" ] && [ "$have" != "$want" ]; then
		log "$name runs on port $have, requested $want: compose will recreate it"
	fi
done

up_args=(up -d --wait)
[ "$build" = 1 ] && up_args+=(--build)
log "starting servers: pgrust 127.0.0.1:$pgrust_port, postgres18 127.0.0.1:$postgres_port"
docker compose -f "$compose_file" "${up_args[@]}"

status=0
"$script_dir/sql_compare.py" "${passthrough[@]+"${passthrough[@]}"}" || status=$?

if [ "$down" = 1 ]; then
	log "stopping servers (volumes kept)"
	docker compose -f "$compose_file" down
fi

case "$status" in
	0) log "PASS: pgrust matched postgres:18 on every statement and table snapshot" ;;
	1) log "FAIL: divergence found; details above and in $script_dir/sql-diff/results/" ;;
	*) log "ERROR: harness exited with $status" ;;
esac
exit "$status"
