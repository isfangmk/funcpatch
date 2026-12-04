"""审计日志：生效、冲突、拒绝三类记录，增量可导出。"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

logger = logging.getLogger("funcpatch.audit")


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AuditReport:
    entries: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    rejections: list[dict] = field(default_factory=list)
    _cursors: list[int] = field(default_factory=lambda: [0, 0, 0], repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "entries": [dict(e) for e in self.entries],
                "conflicts": [dict(c) for c in self.conflicts],
                "rejections": [dict(r) for r in self.rejections],
            }

    def log(self) -> int:
        """打印本次新增条目，返回新增数量。"""
        # 快照、输出、游标推进必须在同一把锁内完成：两个并发调用若各自读到同一
        # 快照后再分别推进游标，会重复输出同一条目。持锁输出可接受（日志开销很小）。
        with self._lock:
            groups = [self.entries, self.conflicts, self.rejections]
            cursor = list(self._cursors)
            snapshots = [list(g[c:]) for g, c in zip(groups, cursor, strict=True)]
            new = sum(len(s) for s in snapshots)

            for entry in snapshots[0]:
                logger.info(
                    "生效补丁：owner=%s target=%s", entry.get("owner", ""), entry.get("target", "")
                )
            for conflict in snapshots[1]:
                logger.warning("补丁冲突：%s", conflict)
            for rej in snapshots[2]:
                logger.error("补丁拒绝：%s", rej)

            self._cursors = [min(cursor[i] + len(snapshots[i]), len(groups[i])) for i in range(3)]
            return new
