"""Module execution entrypoint for `python -m apd.feedback`."""

from __future__ import annotations

import sys

from apd.feedback.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
