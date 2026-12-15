"""How `check --all` sends again the files a batch's time limit cut off.

A batch whose time limit cut files off sends those files again, as batches of their
own: a batch that gave some a verdict sends the rest as one; one cut off again
sends them in batches half its size; one that gave none a verdict is split in two,
unless it cut off only one. A file is left undecided only once it has been cut off
alone.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def cut_off(entry: Mapping[str, Any]) -> bool:
    """Whether a batch's time limit, not the file, left ``entry`` without a verdict."""
    failure = entry.get("failure")
    return (
        entry.get("status") == "not_checked"
        and isinstance(failure, Mapping)
        and failure.get("kind") == "time_limit"
    )


def requeued(
    files: Sequence[str], cut: Sequence[str], decided: bool, again: bool
) -> list[list[str]]:
    """The batches to send ``cut`` in, the files of a batch of ``files`` its time limit
    cut off; ``decided`` if that batch gave any file a verdict, and ``again`` if it
    was itself one of these. None for a file cut off alone: it had a whole batch's
    time."""
    if not cut or len(files) == 1:
        return []
    if len(cut) == 1:
        return [list(cut)]
    if not decided:
        # Nothing decided: halves, so that one slow file holds back fewer.
        half = (len(cut) + 1) // 2
        return [list(cut[:half]), list(cut[half:])]
    # Some decided: the rest fit better alone; cut off again, in smaller batches.
    size = len(files) // 2 if again else len(cut)
    return [list(cut[start : start + size]) for start in range(0, len(cut), size)]
