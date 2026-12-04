# syntax=docker/dockerfile:1.7
#
# pgrust on Debian (glibc), layered build for local testing. Same base distro as
# the official postgres:18 image (Debian 13 "trixie", glibc 2.41), so the two
# servers differ only in the engine.
#
#   docker build -f docker/pgrust/Dockerfile -t pgrust:debian-local .
#
# Stages:
#   toolchain  Debian + C/C++ build deps + rustup with the repo's pinned Rust
#   build      cargo build of postgres/initdb/psql (BuildKit caches registry + target)
#   runtime    debian:trixie-slim with the three binaries, their staged share/ dir,
#              pg_isready (for Kubernetes-style probes), and an entrypoint that
#              honours the official postgres image's main env vars
#
# Build args:
#   DEBIAN_VERSION  base Debian release (default matches postgres:18)
#   RUST_VERSION    must match rust-toolchain.toml
#   CARGO_PROFILE   release (default) | fast-profile (no LTO, faster to build) | dist (fat LTO, shipped)
#   PGRUST_BUILD_ID short commit stamped into version(); .git is not in the build context

ARG DEBIAN_VERSION=trixie
ARG RUST_VERSION=1.96.0

############################
FROM debian:${DEBIAN_VERSION}-slim AS toolchain
ARG RUST_VERSION
# perl + make: vendored OpenSSL's Configure. libre2-dev pulls libabsl-dev.
# pkg-config: regexp_alt resolves re2 and its abseil closure. git: optional build id.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential perl pkg-config ca-certificates curl git \
        libre2-dev libabsl-dev \
 && rm -rf /var/lib/apt/lists/*
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --no-modify-path --profile minimal \
        --default-toolchain "${RUST_VERSION}" \
 && rustc --version && cargo --version

############################
FROM toolchain AS build
ARG CARGO_PROFILE=release
ARG PGRUST_BUILD_ID=""
ENV PGRUST_BUILD_ID=${PGRUST_BUILD_ID} \
    CARGO_TERM_COLOR=never
WORKDIR /src
COPY . .
RUN --mount=type=cache,id=pgrust-cargo-registry,target=/usr/local/cargo/registry \
    --mount=type=cache,id=pgrust-cargo-git,target=/usr/local/cargo/git \
    --mount=type=cache,id=pgrust-target-debian,target=/src/target \
    set -eux; \
    cargo build --locked --profile "${CARGO_PROFILE}" -p main_main -p initdb -p psql; \
    outdir="target/${CARGO_PROFILE}"; \
    mkdir -p /out/bin; \
    cp "$outdir/postgres" "$outdir/initdb" "$outdir/psql" /out/bin/; \
    cp -a "$outdir/share" /out/bin/share; \
    /out/bin/postgres --version; \
    ldd /out/bin/postgres

############################
FROM debian:${DEBIAN_VERSION}-slim AS runtime
# libre2-11 pulls the abseil shared libs re2 links against. gosu drops root like the
# official image. postgresql-client-17 is installed only for pg_isready (version-agnostic
# readiness check, used by Kubernetes probes); psql on PATH is pgrust's own.
RUN set -eux; \
    groupadd -r -g 999 postgres; \
    useradd -r -u 999 -g postgres -d /var/lib/postgresql -s /bin/bash postgres; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        libre2-11 libstdc++6 tzdata gosu ca-certificates postgresql-client-17; \
    rm -rf /var/lib/apt/lists/*; \
    ln -s /usr/lib/postgresql/17/bin/pg_isready /usr/local/bin/pg_isready; \
    mkdir -p /var/lib/postgresql/data /var/run/postgresql /docker-entrypoint-initdb.d; \
    chown -R postgres:postgres /var/lib/postgresql /var/run/postgresql; \
    chmod 3777 /var/run/postgresql

COPY --from=build /out/bin /usr/local/pgrust/bin
COPY docker/pgrust/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh \
 && for b in postgres initdb psql; do ln -s /usr/local/pgrust/bin/$b /usr/local/bin/$b; done \
 && /usr/local/bin/postgres --version

# Deep-recursion headroom the README asks for (thread stacks); the main-thread stack
# is raised by the entrypoint up to the container's hard RLIMIT_STACK.
# PGHOST: pgrust's psql defaults to /tmp; the official image's clients use /var/run/postgresql,
# so `docker exec`/`kubectl exec ... psql` work the same way here.
ENV PGDATA=/var/lib/postgresql/data \
    PGHOST=/var/run/postgresql \
    RUST_MIN_STACK=33554432 \
    LANG=C.UTF-8

VOLUME /var/lib/postgresql/data
STOPSIGNAL SIGINT
EXPOSE 5432
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["postgres"]
