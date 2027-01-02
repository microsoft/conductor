#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
work="$PWD/.build/tests-$$"
mkdir -p "$work"
trap 'rm -rf "$work"' EXIT
export TMPDIR="$work"
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' ../../pyproject.toml)
./build.sh "$version" "$work/conductor-apple"
compile() {
    xcrun --sdk macosx swiftc -swift-version 6 -target arm64-apple-macosx27.0 \
        -module-cache-path "$PWD/.build/cache" -parse-as-library "$@"
}
compile ../../src/conductor/providers/_apple/swift/{Protocol,Host}.swift Tests/Fake.swift -o "$work/fake"
python3 -I -B Tests/wire.py "$work/fake"
if [[ ${CONDUCTOR_APPLE_REAL:-0} == 1 ]]; then
    compile Tests/Probe.swift -o "$work/probe"
    "$work/probe"
    python3 -I -B Tests/wire.py "$work/conductor-apple" "$version"
fi
