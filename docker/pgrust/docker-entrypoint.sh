#!/usr/bin/env bash
# Minimal entrypoint for the pgrust Debian test image, compatible with the
# official postgres image's main env vars:
#   POSTGRES_PASSWORD (required unless POSTGRES_HOST_AUTH_METHOD=trust)
#   POSTGRES_USER (default postgres), POSTGRES_DB (default $POSTGRES_USER)
#   POSTGRES_INITDB_ARGS, POSTGRES_HOST_AUTH_METHOD (default scram-sha-256), PGDATA
#   /docker-entrypoint-initdb.d/*.sh|*.sql|*.sql.gz run once on first init.
set -Eeo pipefail

PGBIN=/usr/local/pgrust/bin
: "${PGDATA:=/var/lib/postgresql/data}"
: "${POSTGRES_USER:=postgres}"
: "${POSTGRES_DB:=$POSTGRES_USER}"
: "${POSTGRES_HOST_AUTH_METHOD:=scram-sha-256}"
export PGDATA POSTGRES_USER POSTGRES_DB
# Init scripts call plain `psql` (like with the official image); point it at our socket.
export PGHOST="${PGHOST:-/var/run/postgresql}"

# `docker run img -c foo=bar` -> postgres -c foo=bar
if [ "${1:0:1}" = '-' ]; then
	set -- postgres "$@"
fi

if [ "$1" != 'postgres' ]; then
	exec "$@"
fi

# Re-exec as the postgres user after fixing ownership.
if [ "$(id -u)" = '0' ]; then
	mkdir -p "$PGDATA" /var/run/postgresql
	chown -R postgres:postgres "$PGDATA" /var/run/postgresql
	chmod 700 "$PGDATA"
	exec gosu postgres "$BASH_SOURCE" "$@"
fi

# Deep-recursion headroom (README: ulimit -s 65520 KiB). Kubernetes has no
# per-pod ulimit knob, so raise the soft limit as far as the hard limit allows
# and say so when that is short of what pgrust wants.
want_stack=65520
hard_stack="$(ulimit -Hs)"
if [ "$hard_stack" = unlimited ] || [ "$hard_stack" -ge "$want_stack" ]; then
	ulimit -s "$want_stack"
else
	ulimit -s "$hard_stack"
	echo >&2 "warning: stack hard limit is ${hard_stack} KiB (< ${want_stack} KiB); deep recursion may hit max_stack_depth"
fi
cur_stack="$(ulimit -s)"
[ "$cur_stack" = unlimited ] && cur_stack=$want_stack
max_depth=$(( cur_stack - 1024 < 60000 ? cur_stack - 1024 : 60000 ))
echo "pgrust entrypoint: main-thread stack $(ulimit -s) KiB"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
	if [ -z "${POSTGRES_PASSWORD:-}" ] && [ "$POSTGRES_HOST_AUTH_METHOD" != trust ]; then
		echo >&2 'error: database is uninitialized and POSTGRES_PASSWORD is not set.'
		echo >&2 '       Set POSTGRES_PASSWORD, or POSTGRES_HOST_AUTH_METHOD=trust (testing only).'
		exit 1
	fi

	pwargs=()
	if [ -n "${POSTGRES_PASSWORD:-}" ]; then
		pwfile="$(mktemp)"
		printf '%s\n' "$POSTGRES_PASSWORD" > "$pwfile"
		pwargs=(--pwfile="$pwfile")
	fi
	# shellcheck disable=SC2086
	"$PGBIN/initdb" -D "$PGDATA" -U "$POSTGRES_USER" --encoding UTF8 --no-locale \
		--auth-local=trust --auth-host="$POSTGRES_HOST_AUTH_METHOD" \
		"${pwargs[@]}" $POSTGRES_INITDB_ARGS
	[ -n "${pwfile:-}" ] && rm -f "$pwfile"

	{
		echo
		echo "host all all all $POSTGRES_HOST_AUTH_METHOD"
	} >> "$PGDATA/pg_hba.conf"

	# Temporary socket-only server for POSTGRES_DB + init scripts.
	"$PGBIN/postgres" -D "$PGDATA" -k /var/run/postgresql -c listen_addresses= \
		-c io_method=sync -c max_stack_depth="$max_depth" &
	tmp_pid=$!
	for _ in $(seq 1 60); do
		"$PGBIN/psql" -h /var/run/postgresql -U "$POSTGRES_USER" -d postgres -Atqc 'select 1' >/dev/null 2>&1 && break
		sleep 1
	done

	psql_init=("$PGBIN/psql" -v ON_ERROR_STOP=1 -h /var/run/postgresql -U "$POSTGRES_USER" -d postgres -q)
	if [ "$POSTGRES_DB" != postgres ]; then
		"${psql_init[@]}" -c "CREATE DATABASE \"$POSTGRES_DB\""
	fi
	for f in /docker-entrypoint-initdb.d/*; do
		[ -e "$f" ] || continue
		case "$f" in
			*.sh)     echo "running $f"; . "$f" ;;
			*.sql)    echo "running $f"; "${psql_init[@]}" -d "$POSTGRES_DB" -f "$f" ;;
			*.sql.gz) echo "running $f"; gunzip -c "$f" | "${psql_init[@]}" -d "$POSTGRES_DB" ;;
			*)        echo "ignoring $f" ;;
		esac
	done

	kill -INT "$tmp_pid"
	wait "$tmp_pid" || true
	echo 'pgrust init process complete; ready for start up.'
fi

shift
exec "$PGBIN/postgres" -D "$PGDATA" -k /var/run/postgresql \
	-c listen_addresses='*' -c io_method=sync -c max_stack_depth="$max_depth" "$@"
