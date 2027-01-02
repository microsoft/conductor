#!/bin/bash
set -euo pipefail

if [[ $# != 2 || ! $1 =~ ^[0-9][0-9A-Za-z.+-]*$ || -z $2 ]]; then
    echo "usage: build.sh VERSION OUTPUT_PATH" >&2
    exit 2
fi
root=$(cd "$(dirname "$0")" && pwd)
work="$root/.build/build-$$"
mkdir -p "$work" "$(dirname "$2")"
trap 'rm -rf "$work"' EXIT
export TMPDIR="$work"
printf 'let buildVersion = "%s"\n' "$1" > "$work/Version.swift"
xcrun --sdk macosx swiftc -swift-version 6 -target arm64-apple-macosx27.0 \
    -module-cache-path "$root/.build/cache" -O -parse-as-library \
    "$root"/../../src/conductor/providers/_apple/swift/*.swift "$work/Version.swift" -o "$2"
