"""Task state machine constants and pure transition rules."""

VALID_STATUSES = ("draft", "parked", "todo", "active", "done", "dropped")
LIST_STATUSES = (*VALID_STATUSES, "corrupt")
TERMINAL_STATUSES = ("done", "dropped")
UNSCHEDULED_STATUSES = ("draft", "parked")
STATUS_ORDER = ("todo", "active")
TASK_KINDS = ("entry", "bug")
DEFAULT_TASK_KIND = "entry"
DELIVERY_MODES = ("", "standard", "direct")
VALID_DROP_RESOLUTIONS = ("obsolete", "duplicate", "combined", "rejected")
DROP_RESOLUTIONS = ("",) + VALID_DROP_RESOLUTIONS
REWIND_TARGETS = {"active": ("todo",), "dropped": ("draft", "todo")}
DEFAULT_REWIND = {"active": "todo", "dropped": "draft"}
REVIEW_LEVELS = ("full", "single")
DEFAULT_REVIEW_LEVEL = "full"
LEDGER_REPORT_STATUSES = ("done", "blocked", "failed")
LEDGER_TERMINAL_STATUSES = ("completed", "failed", "stopped")
LEDGER_FAIL_CLASSES = ("infra", "task", "contract")

LEGAL_TRANSITIONS = {
    "draft": frozenset({"parked", "todo", "dropped"}),
    "parked": frozenset({"draft", "dropped"}),
    "todo": frozenset({"active", "dropped"}),
    "active": frozenset({"done", "dropped", "todo"}),
    "done": frozenset(),
    "dropped": frozenset({"draft", "todo"}),
}


def can_transition(current: str, target: str) -> bool:
    """纯状态转移判定；不存在隐式边。"""
    return target in LEGAL_TRANSITIONS.get(current, frozenset())


def require_transition(current: str, target: str) -> None:
    if not can_transition(current, target):
        raise ValueError(f"非法 task 状态转移：{current} -> {target}")
