"""Pipe an in-container loopback runner over ``docker exec -i``.

The bridge runs in the container network namespace. Its stdout is only the
runner response; the host never exposes or publishes a runner port.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from conductor.execution.agent_wire import (
    CONTINUATION_UNAVAILABLE,
    CONTINUATION_UNAVAILABLE_EXIT_CODE,
)

_HEALTH_DEADLINE = 15.0
# Interrupt HTTP 409 is a terminal/duplicate-signal conflict, not a delivery failure.
INTERRUPT_CONFLICT_EXIT_CODE = 3


def main() -> int:
    """Forward one health, execution, or targeted interrupt request."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--health", action="store_true")
    operation.add_argument("--interrupt", metavar="EXECUTION_ID")
    operation.add_argument("--release-continuation", action="store_true")
    args = parser.parse_args()
    base_url = f"http://127.0.0.1:{args.port}"
    opener = build_opener(ProxyHandler({}))
    if args.health:
        deadline = time.monotonic() + _HEALTH_DEADLINE
        while True:
            try:
                with opener.open(f"{base_url}/health", timeout=2) as response:
                    sys.stdout.buffer.write(response.read(65536))
                return 0
            except (URLError, TimeoutError):
                if time.monotonic() >= deadline:
                    print("runner health endpoint did not become ready", file=sys.stderr)
                    return 1
                time.sleep(0.1)

    body = (
        json.dumps({"execution_id": args.interrupt}).encode("utf-8")
        if args.interrupt is not None
        else sys.stdin.buffer.read()
    )
    route = "/execute"
    if args.interrupt is not None:
        route = "/interrupt"
    if args.release_continuation:
        route = "/release-continuation"
    request = Request(
        f"{base_url}{route}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(request, timeout=10 if route != "/execute" else None) as response:
            if args.release_continuation:
                return 0 if response.status == 204 else 1
            if args.interrupt is not None:
                sys.stdout.buffer.write(response.read(65536))
            else:
                # Response headers arrive only after /execute has registered its execution_id.
                sys.stdout.buffer.write(b'{"type":"bridge_ready","data":{}}\n')
                sys.stdout.buffer.flush()
                for line in response:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
        return 0
    except HTTPError as exc:
        if args.release_continuation:
            print(f"runner continuation release HTTP {exc.code}", file=sys.stderr)
            return 1
        if args.interrupt is not None:
            print(f"runner interrupt HTTP {exc.code}", file=sys.stderr)
            return INTERRUPT_CONFLICT_EXIT_CODE if exc.code == 409 else 1
        try:
            payload = json.loads(exc.read(65536))
        except ValueError:
            payload = None
        message = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if (
                exc.code == 409
                and isinstance(error, dict)
                and error.get("code") == CONTINUATION_UNAVAILABLE
            ):
                sys.stdout.buffer.write(b'{"type":"continuation_unavailable","data":{}}\n')
                sys.stdout.buffer.flush()
                return CONTINUATION_UNAVAILABLE_EXIT_CODE
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                message = error["message"]
            details = payload.get("detail")
            if message is None and isinstance(details, list):
                validation_messages = []
                for item in details:
                    if not isinstance(item, dict) or not isinstance(item.get("msg"), str):
                        continue
                    location = item.get("loc")
                    location_text = (
                        ".".join(str(part) for part in location if isinstance(part, str | int))
                        if isinstance(location, list)
                        else "body"
                    )
                    validation_messages.append(f"{location_text}: {item['msg']}")
                if validation_messages:
                    message = (
                        f"runner HTTP {exc.code}: {'; '.join(validation_messages)}. "
                        "Rebuild the runner image with matching Conductor code so its "
                        "request schema matches the host."
                    )
        if message is None:
            message = f"runner HTTP {exc.code}"
        # FastAPI detail handling omits the submitted input field.
        # The host redacts credential-bearing messages before raising them.
        sys.stdout.buffer.write(
            json.dumps({"type": "error", "data": {"message": message}}).encode("utf-8") + b"\n"
        )
        sys.stdout.buffer.flush()
        return 0
    except URLError as exc:
        print(f"runner connection failed: {type(exc.reason).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
