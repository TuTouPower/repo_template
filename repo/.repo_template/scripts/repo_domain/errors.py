"""Domain errors shared across layers."""


class TaskDataError(Exception):
    """task 数据不一致。"""


class TaskNotFoundError(TaskDataError):
    """指定 ref 或目录中不存在目标 task。"""


class ReviewDataError(ValueError):
    """review/task 文档结构不合法。"""


class ValidationError(ValueError):
    pass


class SpecError(TaskDataError):
    pass


class SpikeMetadataError(TaskDataError, ValueError):
    pass


class DocumentWriteError(TaskDataError, ValueError):
    """文档写入被拒绝（如目标是软链）；同时满足库层 ValueError 与 CLI 统一出口。"""


class LockBusyError(OSError):
    pass


class SyncError(Exception):
    pass
