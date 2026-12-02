#!/usr/bin/env bash
# Differential SQL harness: run the same .sql files against pgrust and the official
# postgres:18 from docker/compose.yaml, then diff the outputs.
#
# Usage: docker/sql-diff.sh [options] [FILE.sql|DIR ...]
#
#   FILE/DIR          .sql files, or directories of them; default docker/sql-diff/
#   -o, --out DIR     where outputs and diffs go; default docker/sql-diff/results
#   -k, --keep-db     keep the per-file databases (default: dropped afterwards)
#   -q, --quiet       print only the summary line per file
#   -h, --help
#
# How it compares:
#   - One client for both servers: the psql inside the postgres18 container, so
#     any difference comes from the server, not from the client's formatting.
#   - Each file runs in a fresh database on each server, created from template0
#     with LOCALE 'C' and UTF8, so collation order does not differ (pgrust's
#     cluster is --no-locale, the official one is en_US.utf8).
#   - Session settings mirror pg_regress: PGTZ=America/Los_Angeles,
#     PGDATESTYLE='Postgres, MDY', lc_messages=C, and psql -a (echo statements)
#     with errors not stopping the script, so the diff shows statement + result.
#
# Output per file NAME.sql in the out dir:
#   NAME.postgres.out   official postgres 18
#   NAME.pgrust.out     pgrust
#   NAME.diff           unified diff (only when they differ)
#
# Exit status: 0 all files identical, 1 at least one differs, 2 usage/setup error.
#
# Start the servers first:
#   docker compose -f docker/compose.yaml up -d --wait
set -Eeuo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
out_dir="$script_dir/sql-diff/results"
keep_db=0
quiet=0
inputs=()

die() { echo "sql-diff: $*" >&2; exit 2; }
usage() { sed -n '2,/^set -Eeuo/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
	case "$1" in
		-o|--out)     out_dir="${2:?}"; shift 2 ;;
		-k|--keep-db) keep_db=1; shift ;;
		-q|--quiet)   quiet=1; shift ;;
		-h|--help)    usage; exit 0 ;;
		-*)           die "unknown option: $1 (see --help)" ;;
		*)            inputs+=("$1"); shift ;;
	esac
done
[ ${#inputs[@]} -gt 0 ] || inputs=("$script_dir/sql-diff")

files=()
for i in "${inputs[@]}"; do
	if [ -d "$i" ]; then
		while IFS= read -r f; do files+=("$f"); done < <(find "$i" -maxdepth 1 -name '*.sql' | sort)
	elif [ -f "$i" ]; then
		files+=("$i")
	else
		die "no such file or directory: $i"
	fi
done
[ ${#files[@]} -gt 0 ] || die "no .sql files found in: ${inputs[*]}"

# Client container (official psql) and the two server hosts as it sees them.
client=postgres18
for c in postgres18 pgrust; do
	[ "$(docker inspect -f '{{.State.Health.Status}}' "$c" 2>/dev/null)" = healthy ] \
		|| die "container $c is not running/healthy; run: docker compose -f docker/compose.yaml up -d --wait"
done
host_of() { case "$1" in postgres) echo 127.0.0.1 ;; pgrust) echo pgrust ;; esac; }

psql_on() { # server db [psql args...]  (stdin = script)
	local server="$1" db="$2"; shift 2
	docker exec -i \
		-e PGPASSWORD=postgres \
		-e PGTZ=America/Los_Angeles \
		-e PGDATESTYLE='Postgres, MDY' \
		-e PGOPTIONS='-c lc_messages=C -c intervalstyle=postgres_verbose' \
		"$client" sh -c 'exec psql "$@" 2>&1' psql \
		-X -h "$(host_of "$server")" -U postgres -d "$db" "$@"
}
# stderr is merged inside the container (one fd, like pg_regress): docker exec
# carries stdout and stderr as separate streams, which reorders errors vs. echo.

mkdir -p "$out_dir"
n_same=0; n_diff=0; failed=()
for f in "${files[@]}"; do
	name="$(basename "$f" .sql)"
	db="sqldiff_$(tr -c 'a-zA-Z0-9_\n' _ <<< "$name" | tr 'A-Z' 'a-z')"
	for s in postgres pgrust; do
		psql_on "$s" postgres -q -v ON_ERROR_STOP=1 >/dev/null <<-SQL
			SET client_min_messages = warning;
			DROP DATABASE IF EXISTS $db;
			CREATE DATABASE $db TEMPLATE template0 ENCODING 'UTF8' LOCALE 'C';
		SQL
		# -a echoes each statement; no ON_ERROR_STOP so later statements still run.
		psql_on "$s" "$db" -a -v VERBOSITY=default -P pager=off < "$f" > "$out_dir/$name.$s.out" 2>&1 || true
		[ "$keep_db" = 1 ] || psql_on "$s" postgres -q -c "DROP DATABASE IF EXISTS $db" >/dev/null 2>&1 || true
	done
	if diff -u --label "postgres18/$name" --label "pgrust/$name" \
		"$out_dir/$name.postgres.out" "$out_dir/$name.pgrust.out" > "$out_dir/$name.diff"; then
		rm -f "$out_dir/$name.diff"
		n_same=$((n_same + 1))
		echo "same  $name"
	else
		n_diff=$((n_diff + 1)); failed+=("$name")
		echo "DIFF  $name  ($(grep -c '^[-+][^-+]' "$out_dir/$name.diff") lines)  $out_dir/$name.diff"
		[ "$quiet" = 1 ] || sed -n '3,40p' "$out_dir/$name.diff"
	fi
done

summary="sql-diff: ${#files[@]} files, $n_same same, $n_diff differ"
[ "$n_diff" = 0 ] || summary="$summary (${failed[*]})"
echo "$summary"
[ "$n_diff" = 0 ]
