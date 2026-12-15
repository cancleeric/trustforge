#!/bin/sh
# Release web builds must identify a real git commit and a semantic version.
# Empty, "dev", and malformed values previously passed the old non-empty checks.
set -eu

sha="${VITE_BUNDLE_GIT_SHA:-${VITE_GIT_SHA:-}}"
version="${VITE_FRONTEND_VERSION:-}"

if ! printf '%s\n' "$sha" | grep -Eq '^[0-9a-fA-F]{7,40}$'; then
  printf '%s\n' 'release build metadata invalid: VITE_BUNDLE_GIT_SHA or VITE_GIT_SHA must be a 7-40 hex commit SHA' >&2
  exit 1
fi

if ! printf '%s\n' "$version" | grep -Eq '^v?[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.-]+)?$'; then
  printf '%s\n' 'release build metadata invalid: VITE_FRONTEND_VERSION must be a semantic version such as v0.30.1' >&2
  exit 1
fi
