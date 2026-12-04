#!/usr/bin/env bash
# Pre-commit guard: refuse to commit secrets, keys, databases or personal data files.
set -euo pipefail

status=0
for f in "$@"; do
  case "$f" in
    .env.example) ;;
    .env|.env.*|*.pem|*.key|*.p12|*.db|*.db-*|*.sqlite*|*.xls|*.xlsx|*.csv|*.ofx|*.mcpb|demo_data/*|data/*|*.local.yaml|secrets/*)
      echo "BLOCKED: $f must never be committed" >&2
      status=1
      ;;
  esac
done

# IBANs in staged content (fixtures use ES00… placeholders only).
if [ "$#" -gt 0 ] && grep -nE '\b[A-Z]{2}[0-9]{2}[ ]?([0-9A-Z]{4}[ ]?){3,7}' -- "$@" 2>/dev/null | grep -vE 'ES00|ZZDEMO' ; then
  echo "BLOCKED: possible real IBAN found" >&2
  status=1
fi

exit $status
