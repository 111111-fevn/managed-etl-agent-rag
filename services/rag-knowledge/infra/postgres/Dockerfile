# PostgreSQL official image mirrored by AWS; immutable linux/amd64 manifest.
ARG POSTGRES_BASE=public.ecr.aws/docker/library/postgres:17.11-bookworm@sha256:73bedc9eaa0121b92b9b26bb52e5141b3f6f37479c7ef913c0160455763ca80a
FROM ${POSTGRES_BASE} AS extensions

# Keep PostgreSQL itself at the exact version supplied by the pinned base.
RUN set -eux; \
    apt-mark hold postgresql-17 postgresql-client-17; \
    sed -i 's|http://deb.debian.org|http://mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources; \
    apt-get -o Acquire::Retries=3 update; \
    apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        gcc libc6-dev make ca-certificates curl; \
    cd /tmp; \
    apt-get -o Acquire::Retries=3 download postgresql-server-dev-17="${PG_VERSION}"; \
    dpkg-deb --extract /tmp/postgresql-server-dev-17_*.deb /; \
    rm -f /tmp/postgresql-server-dev-17_*.deb; \
    rm -rf /var/lib/apt/lists/*
# Only headers/PGXS are needed; extracting the exact signed-apt package avoids
# installing the optional LLVM toolchain. Disable bitcode in the pgvector build.

# Optional, ignored host cache is mounted read-only; every artifact is checked below.
RUN --mount=type=bind,source=.,target=/build-context set -eux; \
    test "$(pg_config --version)" = "PostgreSQL 17.11 (Debian ${PG_VERSION})"; \
    if [ -f /build-context/.implementation/pgvector-0.8.6.tar.gz ]; then \
        cp /build-context/.implementation/pgvector-0.8.6.tar.gz /tmp/pgvector.tar.gz; \
    else \
        curl --fail --location --retry 3 --retry-all-errors --connect-timeout 15 \
            https://codeload.github.com/pgvector/pgvector/tar.gz/8ee86c96f0fd72390f890aa8a336fda6d3ab4c6c \
            --output /tmp/pgvector.tar.gz; \
    fi; \
    echo 'd076a3098010905fd60256649327809651f6288327db6413f0938305f62ea299  /tmp/pgvector.tar.gz' | sha256sum --check -; \
    mkdir /tmp/pgvector; \
    tar -xzf /tmp/pgvector.tar.gz --strip-components=1 -C /tmp/pgvector; \
    grep -qx "default_version = '0.8.6'" /tmp/pgvector/vector.control; \
    make -C /tmp/pgvector -j2 OPTFLAGS='' with_llvm=no; \
    make -C /tmp/pgvector install DESTDIR=/extension-root with_llvm=no; \
    if [ -f /build-context/.implementation/pg_search-0.26.4.deb ]; then \
        cp /build-context/.implementation/pg_search-0.26.4.deb /tmp/pg_search.deb; \
    else \
        curl --fail --location --retry 3 --retry-all-errors --connect-timeout 15 \
            https://github.com/paradedb/paradedb/releases/download/v0.26.4/postgresql-17-pg-search_0.26.4-1PARADEDB-bookworm_amd64.deb \
            --output /tmp/pg_search.deb; \
    fi; \
    echo 'b53f5cf32ed36680c1a6f7911a3027433c27db96871f046da1329a68141abd67  /tmp/pg_search.deb' | sha256sum --check -; \
    test "$(dpkg-deb --field /tmp/pg_search.deb Version)" = '0.26.4'; \
    dpkg-deb --extract /tmp/pg_search.deb /extension-root; \
    rm -rf /tmp/pgvector /tmp/pgvector.tar.gz /tmp/pg_search.deb

FROM ${POSTGRES_BASE}
LABEL org.opencontainers.image.title="Knowledge Platform PostgreSQL" \
      knowledge-platform.postgres.version="17.11" \
      knowledge-platform.pgvector.version="0.8.6" \
      knowledge-platform.pg-search.version="0.26.4" \
      knowledge-platform.pg-search.commit="727a888fd2801f013d765b1936c6e8eb3a3edf15"
COPY --from=extensions /extension-root/usr/ /usr/
COPY initdb/ /docker-entrypoint-initdb.d/
COPY verify.sql /opt/knowledge-platform/verify.sql
RUN set -eu; \
    postgres --version; \
    test -f /usr/lib/postgresql/17/lib/vector.so; \
    test -f /usr/lib/postgresql/17/lib/pg_search.so; \
    ! ldd /usr/lib/postgresql/17/lib/pg_search.so | grep 'not found'
CMD ["postgres", "-c", "shared_preload_libraries=pg_search"]
