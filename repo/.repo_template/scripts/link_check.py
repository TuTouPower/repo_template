#!/usr/bin/env python3
"""CLI adapter for Markdown relative link checks."""

from _runtime import require_python, run

require_python()

from repo_services.link_check import broken_links, main  # noqa: E402,F401


if __name__ == "__main__":
    run(main)
