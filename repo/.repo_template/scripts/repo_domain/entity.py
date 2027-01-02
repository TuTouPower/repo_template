"""Identity patterns for template entities (task, finding, spike)."""

import re

CANONICAL_4DIGIT_RE = r"(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})"
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")
TID_RE = re.compile(rf"^t({CANONICAL_4DIGIT_RE})$")
DID_RE = re.compile(rf"^d({CANONICAL_4DIGIT_RE})$")
TASK_BRANCH_RE = re.compile(rf"^(t{CANONICAL_4DIGIT_RE})_[a-z][a-z0-9_]*$")
PLACEHOLDER_ID_RE = re.compile(r"(?<![a-zA-Z0-9_])(?:[tsd]0000|AC-0000|f0000)(?![0-9])")
