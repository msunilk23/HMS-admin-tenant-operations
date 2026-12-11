#!/usr/bin/env bash
# A-37: fail when the Alembic migration graph has more than one head.
# Run from the directory that holds alembic.ini (backend/). Does not connect to the database.
set -euo pipefail

heads="$(alembic heads)"
count="$(grep -c '(head)' <<<"$heads" || true)"
if [ "$count" -ne 1 ]; then
  echo "Expected exactly one Alembic head, found $count:" >&2
  echo "$heads" >&2
  echo "Merge the branches (alembic merge heads) or rebase the new migration onto the current head." >&2
  exit 1
fi
echo "Alembic: single head ($heads)"
