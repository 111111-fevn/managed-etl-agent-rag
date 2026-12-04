#!/usr/bin/env bash
set -euo pipefail

# Dedicated integration-test database, isolated from local application records.
createdb --username "$POSTGRES_USER" --owner "$POSTGRES_USER" knowledge_test
psql -X --username "$POSTGRES_USER" --dbname knowledge_test \
  --set ON_ERROR_STOP=1 --file /docker-entrypoint-initdb.d/010-extensions.sql
