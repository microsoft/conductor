# syntax=docker/dockerfile:1
ARG RUNNER=regular
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS regular
RUN apt-get update && apt-get install -y --no-install-recommends 'mawk=1.3.*' \
    && rm -rf /var/lib/apt/lists/*

FROM regular AS runtime
# Preserve the loader's absolute path, including /lib64 on amd64.
RUN python -I -B -S - <<'PY'
import shutil, subprocess
from pathlib import Path

mawk = "/usr/bin/mawk"
output = subprocess.check_output(["ldd", mawk], text=True)
for source in [mawk, *(part for part in output.split() if part.startswith("/"))]:
    target = Path("/minimal") / source.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, target)
subprocess.run(["chroot", "--userspec=65532:65532", "/minimal", mawk, "BEGIN { exit 0 }"], check=True)
PY

FROM scratch AS minimal
COPY --from=runtime /minimal/ /
USER 65532:65532

FROM ${RUNNER} AS bad_init
USER root
# Keep workspace operations usable while making only the script installer fail.
RUN chmod 000 /opt/conductor/install.py
USER 65532:65532
