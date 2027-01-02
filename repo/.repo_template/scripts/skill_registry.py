#!/usr/bin/env python3
"""CLI adapter for skill registry validation (`repo_services.skill_registry`)."""

from _runtime import require_python, run

require_python()

from repo_services.skill_registry import main


if __name__ == "__main__":
    run(main)
