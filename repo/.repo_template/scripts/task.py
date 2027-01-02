#!/usr/bin/env python3
"""task CLI entrypoint for the layered task toolchain.

Run this file directly; packages live beside this script and require no installation.
"""

from _runtime import require_python, run

require_python()

import sys

from repo_cli.task_cli import main

if __name__ == "__main__":
    run(main)
