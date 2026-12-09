"""Run native integration in the configured MIDAS Python environment."""
from __future__ import annotations

import contextlib
import json
import sys


def main():
    request = json.load(sys.stdin)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            from apexa_midas_native import native_integrate_2d_to_1d
            result = native_integrate_2d_to_1d(**request)
        result['interpreter'] = sys.executable
        print(json.dumps(result, allow_nan=False))
        return 0
    except Exception as exc:
        print(json.dumps(dict(status='error', error=str(exc),
                              exception_type=type(exc).__name__, interpreter=sys.executable)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
