#!/usr/bin/env bash
# Visits the free API host while Render deploys a new version.
# The free plan stops a server after 15 minutes without visitors. On 24 Dec 2026 that stop came 5 seconds after
# "Deploying..." and the new version was never started ("Port scan timeout"), so the deploy failed.
# usage: keep_api_awake.sh [minutes] ; the last visit must succeed.
set -u
url="${API_HEALTH_URL:-https://aml-cycle-api.onrender.com/api/health}"
visits=$(( ${1:-8} * 2 ))
for i in $(seq "$visits"); do
  echo "$(date -u +%T) $(curl -s -o /dev/null -m 60 -w '%{http_code}' "$url")"
  sleep "${VISIT_PAUSE_S:-30}"
done
curl -sf -m 90 --retry 3 --retry-delay 10 --retry-all-errors "$url"
