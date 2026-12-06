"""Parse the summary line emitted by Cerberus's self-test battery."""

from __future__ import annotations

import re
import sys

SUMMARY = re.compile(r"^\s*==\s*(\d+)\s*/\s*(\d+)\s+passed\s*==\s*$", re.MULTILINE)


def is_passing(output: str) -> bool:
    """Return true when the latest self-test summary reports every check pass."""
    matches = SUMMARY.findall(output)
    if not matches:
        return False
    passed, total = (int(value) for value in matches[-1])
    return total > 0 and passed == total


def main() -> int:
    return 0 if is_passing(sys.stdin.read()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
