#!/usr/bin/env python3
"""CLI adapter for the managed code line limit check."""

from _runtime import require_python, run

require_python()

from repo_services.code_line_limit import CODE_SUFFIXES, IGNORED_PARTS, main, violations  # noqa: E402,F401


if __name__ == "__main__":
    run(main)
