from __future__ import annotations
import re
from pathlib import PurePosixPath

# What the files of one feature add to its name, as in UserServiceImpl or button.test.
_ENDINGS = re.compile(r"(?<=.)(?:Controller|Service|Impl|Mapper|Repository|Dao|Entity|DTO|Dto|VO|Vo"
                      r"|Request|Response|Tests?|IT|\.test|\.spec|\.stories|\.module|\.d)+$")

def path_of(change: dict) -> str:
    return change.get("new_path") or change.get("old_path") or ""

def _feature(change: dict) -> tuple[str, str]:
    path = PurePosixPath(path_of(change))
    return (path.parts[0] if len(path.parts) > 1 else "", _ENDINGS.sub("", path.stem).lower())

def group_files(changes: list[dict], limit: int = 10) -> list[list[dict]]:
    """Groups of at most `limit` changed files. The files of one feature stay together: same
    top folder, same name without its endings."""
    if len(changes) <= limit:
        return [changes]
    features: dict[tuple[str, str], list[dict]] = {}
    for change in sorted(changes, key=path_of):
        features.setdefault(_feature(change), []).append(change)
    groups: list[list[dict]] = [[]]
    for files in features.values():
        for i in range(0, len(files), limit):
            part = files[i:i + limit]
            if len(groups[-1]) + len(part) > limit:
                groups.append([])
            groups[-1] += part
    return groups
