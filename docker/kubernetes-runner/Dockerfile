# syntax=docker/dockerfile:1
# Build context: this file, install.py and exactly one candidate wheel.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base

FROM base AS runtime
ARG TARGETARCH
WORKDIR /build
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN apt-get update && apt-get install -y --no-install-recommends 'zstd=1.5.*' \
    && rm -rf /var/lib/apt/lists/*

RUN <<'SH'
set -eu
case "$TARGETARCH" in
    amd64) arch=x86_64; sha=a7b4b216a8d2dbe46adbd18abc51099b572d92d532dee3d82c2576f7378d5458 ;;
    arm64) arch=aarch64; sha=b716d364a0e3e9fb58ae3cecbf2aec018f501ee2cde40106086ce2df0c5f15f9 ;;
    *) echo "Unsupported runner architecture" >&2; exit 1 ;;
esac
release=https://github.com/astral-sh/python-build-standalone/releases/download/20261215
file="cpython-3.12.16%2B20261215-${arch}-unknown-linux-musl-lto%2Bstatic-full.tar.zst"
python -I -B -S - "$release/$file" <<'PY'
import shutil, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=60) as response, open("runtime.zst", "xb") as out:
    shutil.copyfileobj(response, out)
PY
echo "$sha  runtime.zst" | sha256sum -c -
tar --zstd -xf runtime.zst python/install python/licenses python/PYTHON.json
SH

# The static libc's notices are not included in Astral's licenses directory.
ADD --checksum=sha256:d585fd3b613c66151fc3249e8ed44f77020cb5e6c1e635a616d3f9f82460512a https://musl.libc.org/releases/musl-1.2.6.tar.gz /build/musl.tar.gz
RUN tar -xOf musl.tar.gz musl-1.2.6/COPYRIGHT > python/licenses/COPYRIGHT.musl \
    && cp musl.tar.gz python/licenses/ && chmod 644 python/licenses/musl.tar.gz
COPY <<'EOF' /build/python/licenses/NOTICE
This distribution includes Astral python-build-standalone 20261215 (CPython
3.12.16, Linux musl static LTO). Conductor relocates the install tree without
changing Python code. See PYTHON.json and the accompanying license texts.
This software is based in part on the work of the FreeType Team (https://freetype.org).

Source for Berkeley DB 6.0.19:
https://ftp.osuosl.org/pub/blfs/conglomeration/db/db-6.0.19.tar.gz
For the complete sources of CPython and the linked modules, download the
source archives listed by URL and SHA-256 in pythonbuild/downloads.json
(cpython-3.12, bdb, musl-static and dependencies). The manifest, patches
and Unix build recipes are available at:
https://github.com/astral-sh/python-build-standalone/tree/e71e6429170678ded6b7c5033cb9a71254df6260
The Conductor script is provided as Python source alongside the runtime.
EOF

FROM base
COPY --from=runtime /build/python/install/ /opt/conductor/python/
COPY --from=runtime /build/python/licenses/ /opt/conductor/licenses/
COPY --from=runtime /build/python/PYTHON.json /opt/conductor/licenses/
COPY --chmod=644 install.py /opt/conductor/install.py
RUN --mount=type=bind,target=/candidate python -I -B -S - <<'PY'
import subprocess, sys, zipfile
from pathlib import Path
candidate, = Path("/candidate").glob("*.whl")
if candidate.is_symlink() or not candidate.name.startswith("conductor_cli-"):
    raise SystemExit("Expected a single Conductor wheel")
with zipfile.ZipFile(candidate) as wheel:
    script = wheel.read("conductor/runner/script.py")
subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", candidate],
               check=True, timeout=600)
Path("/opt/conductor/script.py").write_bytes(script)
PY

# Exercise the relocated, isolated interpreter as a non-root init user. Do
# not leave a second copy in the image or put the runtime on the step PATH.
USER 65532:65532
RUN <<'SH'
set -eu
volume="$(mktemp -d)"
trap 'rm -rf "$volume"' EXIT
python -I -B -S - "$volume" <<'PY'
import runpy, sys
from pathlib import Path
install = runpy.run_path("/opt/conductor/install.py")["install"]
install(Path("/opt/conductor"), Path(sys.argv[1]))
PY
"$volume/python/bin/python3" -I -B -S - "$volume" <<'PY'
import hashlib, runpy, subprocess, sys
from pathlib import Path
script = Path(sys.argv[1]) / "script.py"
assert sys.version_info[:3] == (3, 12, 16)
assert Path(sys.prefix) == script.parent / "python"
assert hashlib.sha256(b"abc").hexdigest() == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
assert script.read_bytes() == Path("/opt/conductor/script.py").read_bytes()
runpy.run_path(str(script))
subprocess.run([sys.executable, "-I", "-B", "-S", "-c", "import selectors"], check=True, timeout=30)
PY
SH
