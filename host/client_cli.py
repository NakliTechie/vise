"""LF-framed customer CLI; startup factory/config are operator authority.

An operator launcher calls main(startup=trusted_factory). Candidate requests
arrive only on stdin after that construction. No request can name a Python
module, runtime root, image, endpoint, policy or operator configuration.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from host.customer_protocol import REQUEST_BYTES, CustomerError, encode


def serve(customer, stdin, stdout):
    while True:
        frame = stdin.readline(REQUEST_BYTES + 1)
        if not frame:
            return 0
        if len(frame) > REQUEST_BYTES or not frame.endswith(b"\n"):
            reply = encode({"version": 1, "ok": False, "result": None,
                            "error": {"code": "invalid-frame", "message": "One bounded JSON line is required"}})
            try:
                stdout.write(reply)
                stdout.flush()
            except (OSError, ValueError):
                pass
            # Never drain or reinterpret an overlong tail as another request.
            return 2
        reply = customer.handle(frame)
        try:
            if stdout.write(reply) != len(reply):
                return 2
            stdout.flush()
        except (OSError, ValueError):
            return 2


def main(argv=None, *, startup=None, stdin=None, stdout=None):
    parser = argparse.ArgumentParser(description="Operator-launched restricted customer stream")
    parser.add_argument("--operator-config", required=True)
    args = parser.parse_args(argv)
    try:
        if not callable(startup):
            raise CustomerError()
        # This path belongs to the operator's launch command, never a frame.
        customer = startup(Path(args.operator_config))
    except Exception:
        sys.stderr.write("Customer startup unavailable\n")
        return 2
    return serve(customer, stdin or sys.stdin.buffer, stdout or sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
