#!/usr/bin/env python3
"""CLI adapter for internal cleanup (`repo_services.cleanup_service`)."""

from _runtime import require_python, run

require_python()

from repo_services.cleanup_service import main


if __name__ == "__main__":
    run(main)
