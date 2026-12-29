from __future__ import annotations
import re

def find_line(diff: str, quote: str) -> int | None:
    """The line number, in the new file, of code quoted from its diff. None when the
    quote is not there or could be more than one place."""
    wanted = [q.strip() for q in quote.split("\n") if q.strip()]
    if not wanted:
        return None
    number, unchanged_too, added = 0, [], []
    for line in diff.split("\n"):
        if hunk := re.match(r"@@ -\S+ \+(\d+)", line):
            number = int(hunk[1])
        elif number and line[:1] not in ("-", "\\"):
            if text := line[1:].strip():
                unchanged_too.append((number, text))
                if line[0] == "+":
                    added.append((number, text))
            number += 1
    for lines in (added, unchanged_too):
        found = [lines[i][0] for i in range(len(lines) - len(wanted) + 1)
                 if [text for _, text in lines[i:i + len(wanted)]] == wanted]
        if found:
            return found[0] if len(found) == 1 else None
    # Perhaps copied together with the "+" the diff puts in front.
    bare = [w.removeprefix("+") for w in wanted]
    return find_line(diff, "\n".join(bare)) if bare != wanted else None
