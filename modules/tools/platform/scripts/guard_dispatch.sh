#!/usr/bin/env bash
set -euo pipefail

case "${1:-}" in
  definition)
    test "$GITHUB_REF" = refs/heads/main
    if [[ "${ADP_TOOLS_MODE:-release}" == drift ]]; then
      test "${ADP_TOOLS_ENVIRONMENT:-dev}" = dev
    fi
    if [ "$GITHUB_EVENT_NAME" = push ] || [ "$GITHUB_EVENT_NAME" = schedule ]; then
      exit 0
    fi
    test "$GITHUB_EVENT_NAME" = workflow_dispatch
    if [ -n "${ADP_MANUAL_SOURCE:-}" ]; then
      [[ "$ADP_MANUAL_SOURCE" =~ ^[0-9a-f]{40}$ ]]
      test -z "${ADP_CORRELATION:-}${ADP_SOURCE:-}${ADP_DEFINITION:-}"
    else
      [[ "${ADP_CORRELATION:-}" =~ ^([0-9a-f]{64}|orch:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$ ]]
      [[ "${ADP_SOURCE:-}" =~ ^[0-9a-f]{40}$ ]]
      [[ "${ADP_DEFINITION:-}" =~ ^[0-9a-f]{40}$ ]]
      test "$ACTUAL_DEFINITION" = "$ADP_DEFINITION"
    fi
    ;;
  source)
    if [ "$GITHUB_EVENT_NAME" = push ] || [ "$GITHUB_EVENT_NAME" = schedule ]; then
      candidate="$GITHUB_SHA"
    else
      candidate="${ADP_MANUAL_SOURCE:-${ADP_SOURCE:-}}"
    fi
    test -n "$candidate"
    git cat-file -e "${candidate}^{commit}"
    git merge-base --is-ancestor "$candidate" refs/remotes/origin/main
    ;;
  *)
    exit 2
    ;;
esac
