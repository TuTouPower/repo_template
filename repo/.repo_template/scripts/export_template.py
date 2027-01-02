#!/usr/bin/env python3
"""CLI adapter for template export service (`repo_services.export_template_service`)."""

from _runtime import require_python, run

require_python()

from repo_services.export_template_service import main


if __name__ == "__main__":
    run(main)
