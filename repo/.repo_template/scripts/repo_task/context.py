"""Repository paths, shared constants, and data errors.

仓库身份由不可变 ``RepoContext`` 表达：入口解析目标后构造，所有文件/Git 操作显式
接收该上下文。``root`` 是主工作区（控制面身份），``worktree`` 是当前工作区
（task 文档所在）；主工作区内两者相同。

路径派生物（tasks 目录、ledger、audit、模板目录）全部由上下文计算，不再依赖
模块级可变全局。
"""

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path


def git_common_dir(code_root: Path) -> Path:
    """解析当前工作区的 Git common dir；非 Git 工作区退回 code_root。

    主工作区返回 ``<repo>/.git``；linked worktree 也返回主仓的 common dir。
    """
    has_dot_git = (code_root / ".git").exists()
    try:
        result = subprocess.run(
            ["git", "-C", str(code_root), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TaskDataError(
            f"无法解析 {code_root} 的 git 公共目录（{error}）；"
            "拒绝把工作区本地目录当作主工作区根"
        ) from error
    if result.returncode != 0:
        if not has_dot_git:
            return code_root
        raise TaskDataError(
            f"无法解析 {code_root} 的 git 公共目录："
            f"git rev-parse --git-common-dir 退出码 {result.returncode}"
            f"（{result.stderr.strip()}）；拒绝把工作区本地目录当作主工作区根"
        )
    if not result.stdout.strip():
        raise TaskDataError(
            f"无法解析 {code_root} 的 git 公共目录：git rev-parse --git-common-dir 输出为空；"
            "拒绝把工作区本地目录当作主工作区根"
        )
    common = Path(result.stdout.strip())
    if not common.is_absolute():
        common = (code_root / common).resolve()
    return common


def _primary_root_from_common(common: Path) -> Path:
    return common.parent if common.name == ".git" else common


def _fast_git_common_dir(code_root: Path) -> Path | None:
    """标准 .git 目录或 linked worktree commondir 的纯 Python 快路径。"""
    private = _fast_git_private_dir(code_root)
    if private is None:
        return None
    try:
        cd_file = private / "commondir"
        if not cd_file.exists():
            return private
        if cd_file.is_file():
            raw = cd_file.read_text(encoding="utf-8", errors="strict").strip()
            if raw and "\n" not in raw:
                common = Path(raw)
                common = common.resolve() if common.is_absolute() else (private / common).resolve()
                if (common / "HEAD").is_file():
                    return common
    except (OSError, UnicodeError):
        return None
    return None


def common_state_dir(code_root: Path) -> Path:
    """主仓与 worktree 共享的模板状态目录。"""
    root = Path(code_root)
    fast = _fast_git_common_dir(root)
    common = fast if fast is not None else git_common_dir(root)
    return common / "repo_template"


_GIT_ENV_OVERRIDE_KEYS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


def _fast_git_private_dir(code_root: Path) -> Path | None:
    """标准 .git 目录或 linked worktree 单行 gitdir 文件的纯 Python 快路径。"""
    if any(key in os.environ for key in _GIT_ENV_OVERRIDE_KEYS):
        return None
    dot_git = code_root / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git.resolve() if (dot_git / "HEAD").is_file() else None
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="strict").strip()
            if not raw.startswith("gitdir:"):
                return None
            target = raw[len("gitdir:"):].strip()
            if not target or "\n" in target:
                return None
            candidate = Path(target)
            if not candidate.is_absolute():
                candidate = (code_root / candidate).resolve()
            else:
                candidate = candidate.resolve()
            return candidate if (candidate / "HEAD").is_file() else None
    except (OSError, UnicodeError):
        return None
    return None


def require_git_private_dir(code_root: Path) -> Path:
    """严格解析当前工作区的私有 Git 目录；非 Git 目录或解析失败一律抛 TaskDataError。"""
    fast = _fast_git_private_dir(code_root)
    if fast is not None:
        return fast
    try:
        result = subprocess.run(
            ["git", "-C", str(code_root), "rev-parse", "--absolute-git-dir"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise TaskDataError(f"无法解析 {code_root} 的 Git 私有目录（{error}）") from error
    if result.returncode != 0 or not result.stdout.strip():
        raise TaskDataError(f"无法解析 {code_root} 的 Git 私有目录")
    return Path(result.stdout.strip())


def git_private_dir(code_root: Path) -> Path:
    """当前工作区的私有 Git 目录；linked worktree 返回其独立 gitdir。"""
    if not (code_root / ".git").exists():
        return code_root
    return require_git_private_dir(code_root)


@dataclass(frozen=True)
class RepoContext:
    """不可变仓库身份。

    root：当前工作区根（task 文档所在；主仓内等于 primary_root）。
    primary_root：主工作区根（ledger、audit、worktree 登记与命名）。

    _common_dir / _state_dir 是派生路径缓存（compare=False），不参与身份比较。
    """

    root: Path
    primary_root: Path
    _common_dir: Path | None = field(default=None, init=False, repr=False, compare=False)
    _state_dir: Path | None = field(default=None, init=False, repr=False, compare=False)
    _private_dir: Path | None = field(default=None, init=False, repr=False, compare=False)

    @classmethod
    def for_root(cls, root: Path, *, primary_root: Path | None = None) -> RepoContext:
        current = root.expanduser().resolve()
        common: Path | None = None
        if primary_root is None:
            common = git_common_dir(current)
            primary = _primary_root_from_common(common).expanduser().resolve()
        else:
            primary = primary_root.expanduser().resolve()
        context = cls(root=current, primary_root=primary)
        if common is not None:
            object.__setattr__(context, "_common_dir", common)
        return context

    @classmethod
    def from_code_location(cls, code_file: Path | str) -> RepoContext:
        """入口脚本/模块所在工作区：由 .repo_template 祖先定位；未命中即显式报错。"""
        resolved = Path(code_file).resolve()
        for parent in (resolved, *resolved.parents):
            if parent.name == ".repo_template":
                return cls.for_root(parent.parent)
        raise TaskDataError(
            f"无法从 {code_file} 定位 .repo_template 祖先；请显式指定仓库根（--root）"
        )

    @property
    def name(self) -> str:
        return self.primary_root.name

    @property
    def toolkit_root(self) -> Path:
        return self.root / ".repo_template"

    @property
    def tasks_dir(self) -> Path:
        return self.root / "docs" / "tasks"

    @property
    def template_dir(self) -> Path:
        return self.toolkit_root / "docs" / "task_template"

    @property
    def common_dir(self) -> Path:
        common = self._common_dir
        if common is None:
            common = git_common_dir(self.root)
            object.__setattr__(self, "_common_dir", common)
        return common

    @property
    def state_dir(self) -> Path:
        state = self._state_dir
        if state is None:
            state = self.common_dir / "repo_template"
            object.__setattr__(self, "_state_dir", state)
        return state

    @property
    def ledger_path(self) -> Path:
        return self.state_dir / "ledger.jsonl"

    @property
    def audit_path(self) -> Path:
        return self.state_dir / "tasks_audit.log"

    @property
    def statusline_path(self) -> Path:
        return self.state_dir / "statusline_workdir.jsonl"

    @property
    def sync_state_path(self) -> Path:
        return self.state_dir / "sync_state.json"

    @property
    def private_dir(self) -> Path:
        private = self._private_dir
        if private is None:
            private = git_private_dir(self.root)
            object.__setattr__(self, "_private_dir", private)
        return private

    @property
    def primary_context(self) -> RepoContext:
        if self.root == self.primary_root:
            return self
        context = RepoContext(root=self.primary_root, primary_root=self.primary_root)
        object.__setattr__(context, "_common_dir", self.common_dir)
        return context

    @property
    def execution_context_path(self) -> Path:
        return self.private_dir / "repo-task-execution.json"

    def rel(self, path: Path) -> str:
        for base in (self.root, self.primary_root):
            try:
                return path.relative_to(base).as_posix()
            except ValueError:
                continue
        return path.as_posix()

    def worktree_rel(self, tid: str) -> str:
        return f"../{self.name}_{tid}"

    def effective_worktree(self, fm: dict) -> str:
        """front matter 优先；主仓副本按命名约定推导。"""
        return fm.get("worktree") or self.worktree_rel(fm["tid"])


VALID_STATUSES = ("draft", "parked", "todo", "active", "done", "dropped")
LIST_STATUSES = (*VALID_STATUSES, "corrupt")
TERMINAL_STATUSES = ("done", "dropped")
UNSCHEDULED_STATUSES = ("draft", "parked")
# 活跃状态的前向顺序（todo → active）
STATUS_ORDER = ("todo", "active")
TASK_KINDS = ("entry", "bug")
DEFAULT_TASK_KIND = "entry"
DELIVERY_MODES = ("", "standard", "direct")
VALID_DROP_RESOLUTIONS = ("obsolete", "duplicate", "combined", "rejected")
DROP_RESOLUTIONS = ("",) + VALID_DROP_RESOLUTIONS
# rewind 的合法来源与目标；done 不可回退；dropped 按是否含完整契约决定可否回 todo。
REWIND_TARGETS = {"active": ("todo",), "dropped": ("draft", "todo")}
DEFAULT_REWIND = {"active": "todo", "dropped": "draft"}
REVIEW_LEVELS = ("full", "single")
DEFAULT_REVIEW_LEVEL = "full"
LEDGER_REPORT_STATUSES = ("done", "blocked", "failed")
LEDGER_TERMINAL_STATUSES = ("completed", "failed", "stopped")
LEDGER_FAIL_CLASSES = ("infra", "task", "contract")
CANONICAL_4DIGIT_RE = r"(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})"
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")
TASK_BRANCH_RE = re.compile(rf"^(t{CANONICAL_4DIGIT_RE})_[a-z][a-z0-9_]*$")
TID_RE = re.compile(rf"^t({CANONICAL_4DIGIT_RE})$")
DID_RE = re.compile(rf"^d({CANONICAL_4DIGIT_RE})$")
PLACEHOLDER_ID_RE = re.compile(r"(?<![a-zA-Z0-9_])(?:[tsd]0000|AC-0000|f0000)(?![0-9])")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*$")
H3_RE = re.compile(r"^ {0,3}###[ \t]+(.+?)[ \t]*$")
LIST_ITEM_RE = re.compile(r"^ {0,3}-[ \t]+(.+)$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


class FenceState:
    """Markdown fenced code 状态机：仓库内唯一的 fence 规则实现。

    开栏用 ``FENCE_RE``（行首 0-3 空格 + 反引号/波浪号围栏），闭栏用
    ``FENCE_CLOSE_RE``（裸围栏、同字符、宽度 >= 开栏）。围栏内带 info string
    的围栏行是内容，不提前闭合代码块。``feed`` 返回该行是否属于 fenced code
    （含开栏与闭栏行本身）；各消费方据此决定是否纳入结构解析或正文抽取。
    """

    __slots__ = ("marker",)

    def __init__(self) -> None:
        self.marker: tuple[str, int] | None = None

    def feed(self, line: str) -> bool:
        if self.marker is not None:
            close = FENCE_CLOSE_RE.match(line)
            if (
                close
                and close.group(1)[0] == self.marker[0]
                and len(close.group(1)) >= self.marker[1]
            ):
                self.marker = None
            return True
        opening = FENCE_RE.match(line)
        if opening:
            self.marker = (opening.group(1)[0], len(opening.group(1)))
            return True
        return False
UNVERIFIED_RE = re.compile(
    r"(?<![A-Z0-9_-])UNVERIFIED(?:-(BLOCKING|SPIKE))?(?![A-Z0-9_-])"
)
TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{[^{}\n]*[一-鿿][^{}\n]*\}")
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
UNKNOWN_CONTRACT_HEADING = "未知契约清单"
SPEC_REQUIRED_HEADINGS = (
    (1, "Task spec"),
    (2, "背景"),
    (2, "契约区"),
    (3, "范围"),
    (3, "非范围"),
    (3, "验收标准"),
    (3, "可测试性声明"),
    (2, "上下文区"),
    (3, "有意不测"),
    (3, "测试策略"),
    (3, "未知契约清单"),
    (3, "风险与回退"),
    (3, "依赖与约束"),
    (3, "Finalization 时更新的 blueprint"),
)
DRAFT_SPEC_REQUIRED_HEADINGS = (
    (1, "Task spec"),
    (2, "背景"),
)
SPEC_GUIDE_OPEN = "<!-- 规范（门禁必留，不得删除） -->"
SPEC_GUIDE_CLOSE = "<!-- /规范 -->"
PROGRESS_FILE = "progress.md"
PROGRESS_TITLE = "Task 进展"
PROGRESS_REQUIRED_HEADINGS = (
    (1, PROGRESS_TITLE),
    (2, "实施笔记"),
    (2, "Review 处置"),
    (2, "收尾报告"),
)
IMPLEMENTATION_NOTE_GUIDANCE = (
    "执行期记录关键步骤、决策、验证、阻塞和用户批准的新轮次上限。",
    "创建期不预测实施步骤。只记有追溯价值的内容；无事项时写“无”。",
)
TZ_CN = timezone(timedelta(hours=8))
# 实体 created_at 的唯一格式：带偏移的 ISO 8601（秒级）。
CREATED_AT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
# 回填来源标记；新实体不写该字段（缺省即创建命令写入的权威时间）。
CREATED_AT_SOURCES = frozenset({"git-backfill", "fs-mtime", "ledger-backfill"})


def validate_created_at(value: str) -> None:
    """校验带时区 ISO 8601 且日期/偏移实际存在；失败抛 ValueError。"""
    if not isinstance(value, str) or not CREATED_AT_RE.fullmatch(value):
        raise ValueError(f"created_at 须为带时区的 ISO 8601：{value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"created_at 不是合法时间：{value!r}") from error
    if parsed.tzinfo is None:
        raise ValueError(f"created_at 缺少时区：{value!r}")


def now_iso() -> str:
    """当前时间，带 +08:00 偏移的 ISO 8601；实体 created_at 的唯一取值来源。"""
    return datetime.now(TZ_CN).isoformat(timespec="seconds")


FRONT_MATTER_KEYS = (
    "tid", "slug", "title", "kind", "created_at", "created_at_source", "status",
    "delivery_mode", "resolution", "branch", "worktree",
    "review_level", "review_limit", "verify_limit", "diff_anchor", "spec_source_sha",
    "depends_on", "conflicts_with", "spec", "note",
)


class TaskDataError(Exception):
    """task 数据不一致。"""


class TaskNotFoundError(TaskDataError):
    """指定 ref 或目录中不存在目标 task。"""
