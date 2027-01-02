#!/usr/bin/env python3
"""CLI adapter for Markdown formatting (`repo_persistence.markdown_format`)."""

from _runtime import require_python, run

require_python()

from repo_persistence.markdown_format import main


if __name__ == "__main__":
    run(main)
