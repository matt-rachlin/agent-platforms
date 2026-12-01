"""labjobs integration shim.

Any loom process expected to run >2s must register with the lab's labjobs TUI
(house rule). loom is a *separate* uv project and does not depend on the lab
package, so we import the real ``lab.platform.labjobs.Job`` when it happens to be
importable and otherwise fall back to a local silent no-op with the identical
surface (``Job(label)`` context manager, ``job.bar(name, total)`` → ``bar`` with
``bar.update(current, message=...)``). The no-op mirrors labjobs' own
"silent when the TUI is down" contract, so this is behaviourally faithful.
"""

from __future__ import annotations

from types import TracebackType
from typing import Literal

try:  # pragma: no cover - exercised only when the lab package is installed
    from lab.platform.labjobs import Job as Job

    USING_LAB_LABJOBS = True
except Exception:  # pragma: no cover - the standalone/dev path
    USING_LAB_LABJOBS = False

    class _Bar:
        def __init__(self, total: int) -> None:
            self.total = total
            self.current = 0

        def update(self, current: int | None = None, message: str | None = None) -> None:
            if current is not None:
                self.current = current

    class Job:  # type: ignore[no-redef]
        """Silent no-op stand-in for ``lab.platform.labjobs.Job``."""

        def __init__(self, label: str) -> None:
            self.label = label

        def __enter__(self) -> Job:
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_val: BaseException | None,
            exc_tb: TracebackType | None,
        ) -> Literal[False]:
            return False

        def bar(self, name: str, total: int) -> _Bar:
            return _Bar(total)

        def log(self, line: str) -> None:
            return None
