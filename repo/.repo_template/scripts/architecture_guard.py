#!/usr/bin/env python3
"""CLI adapter for static layer architecture guards."""

from _runtime import require_python, run

require_python()

from repo_services.architecture_guard import check_tree, find_import_cycles, main  # noqa: E402,F401


if __name__ == "__main__":
    run(main)
