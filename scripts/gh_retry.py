"""Retry GitHub CLI calls only when their failure appears transient."""
from __future__ import annotations

import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

TRANSIENT_ERROR = re.compile(
    r"\bHTTP\s+(?:Error\s+)?(?:429|500|502|503|504)\b|"
    r"timed?\s*out|temporary failure|connection reset|connection refused|"
    r"unexpected EOF|TLS handshake timeout",
    re.IGNORECASE,
)
MAX_ATTEMPTS = 5


def run_with_retry(
    command: Sequence[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
) -> subprocess.CompletedProcess[str]:
    for attempt in range(MAX_ATTEMPTS):
        result = runner(command, text=True, capture_output=True, check=False)
        if result.returncode == 0:
            return result
        error_text = f"{result.stderr}\n{result.stdout}"
        if not TRANSIENT_ERROR.search(error_text) or attempt == MAX_ATTEMPTS - 1:
            return result
        delay = min(2**attempt, 16) + jitter(0, 0.5)
        print(
            f"Transient GitHub CLI failure; retry {attempt + 2}/{MAX_ATTEMPTS} "
            f"in {delay:.1f}s",
            file=sys.stderr,
        )
        sleep(delay)
    raise RuntimeError("unreachable retry state")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--":
        args.pop(0)
    if not args:
        print("usage: gh_retry.py -- gh <command> [arguments...]", file=sys.stderr)
        return 2
    result = run_with_retry(args)
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
