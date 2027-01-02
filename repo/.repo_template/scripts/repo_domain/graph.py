"""Pure task dependency graph rules."""

from repo_domain.entity import CANONICAL_4DIGIT_RE
import re

_TID_RE = re.compile(rf"^t({CANONICAL_4DIGIT_RE})$")

def _tid_sort_key(tid):
    match = _TID_RE.fullmatch(tid or "")
    return (0, int(match.group(1)), "") if match else (1, 0, tid or "")


def dependency_cycle(dependencies: dict[str, list[str]]) -> list[str] | None:
        state: dict[str, int] = {}

        for start_tid in sorted(dependencies, key=_tid_sort_key):
            if state.get(start_tid, 0) != 0:
                continue
            stack = [start_tid]
            state[start_tid] = 1
            it_stack = [iter(dependencies.get(start_tid, []))]
            while stack:
                parent = stack[-1]
                children_it = it_stack[-1]
                try:
                    dep = next(children_it)
                    if dep not in dependencies:
                        continue
                    dep_state = state.get(dep, 0)
                    if dep_state == 1:
                        idx = stack.index(dep)
                        return stack[idx:] + [dep]
                    elif dep_state == 0:
                        state[dep] = 1
                        stack.append(dep)
                        it_stack.append(iter(dependencies.get(dep, [])))
                except StopIteration:
                    stack.pop()
                    it_stack.pop()
                    state[parent] = 2
        return None
