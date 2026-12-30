from __future__ import annotations
import re
from itertools import islice
from typing import Iterator, NamedTuple

_COMMENT = re.compile(r"(?<!:)//|/\*|<!--|(?:^|\s)#|(?:^|\s)--\s|^\s*\*")
_SURE = 12  # characters a part of a line needs, so that it is not found by chance

class _Line(NamedTuple):
    sign: str
    number: int  # in the new file
    block: int   # changed lines without an unchanged one between them
    text: str

def _hunks(diff: str) -> list[list[_Line]]:
    hunks: list[list[_Line]] = []
    number = block = 0
    for line in diff.split("\n"):
        if start := re.match(r"@@ -\S+ \+(\d+)", line):
            number, block = int(start[1]), block + 1
            hunks.append([])
        elif hunks and line[:1] != "\\":
            sign = line[:1] if line[:1] in ("+", "-") else " "
            block += sign == " "
            hunks[-1].append(_Line(sign, number, block, line[1:]))
            number += sign != "-"
    return hunks

def _places(hunks: list[list[_Line]], signs: str, code: str, whole: bool = False) -> Iterator[list[_Line]]:
    # The lines the code covers, each time it stands in the lines with these signs. Words have to be
    # the same, the white space between them does not. whole: nothing else may stand on those lines.
    pattern = r"\s*".join(rf"\b{word}\b" if re.match(r"\w", word) else re.escape(word)
                          for word in re.findall(r"\w+|[^\w\s]", code))
    if whole:
        pattern = rf"^[^\S\n]*{pattern}[^\S\n]*$"
    for hunk in hunks:
        lines = [line for line in hunk if line.sign in signs]
        text = "\n".join(line.text for line in lines)
        for m in re.finditer(pattern, text, re.MULTILINE):
            if _COMMENT.search(text[text.rfind("\n", 0, m.start()) + 1:m.start()]):
                continue  # a comment may mention code that stands elsewhere
            first = text.count("\n", 0, m.start())
            yield lines[first:first + 1 + m[0].count("\n")]

def _find(hunks: list[list[_Line]], code: str, parts: bool) -> list[int | None]:
    # Its line in the new file. Empty when it is not there, None when it could be another place.
    # Complete lines come first, and new lines before unchanged ones.
    for signs in ("+", "+ "):
        found = list(islice(_places(hunks, signs, code, whole=True), 2))
        if len(found) > 1:
            return [None]
        if found and any(line.sign == "+" for line in found[0]):
            return [found[0][0].number]
    if not (found or parts and len(re.sub(r"\s", "", code)) >= _SURE):
        return []
    # A part of a new line, or a complete unchanged line, has to stand there and nowhere else in the
    # diff. Only the lines it replaced may have it too.
    here = list(islice(_places(hunks, "+ ", code), 2))
    if not here:
        return []
    changed = {line.block for line in here[0] if line.sign == "+"}
    removed = {line.block for lines in _places(hunks, "- ", code) for line in lines if line.sign == "-"}
    sure = len(here) == 1 and (found or changed) and removed <= changed
    return [here[0][0].number if sure else None]

def find_line(diff: str, quote: str) -> int | None:
    """The line, in the new file, of code quoted from its diff. None when the quote is not
    there or could mean more than one place: no line is better than a wrong one."""
    if len(re.findall(r"\w", quote)) < 3:
        return None  # a bracket alone could be any bracket
    lines = [line.strip() for line in quote.split("\n") if line.strip()]
    signs = {line[0] for line in lines} & {"+", "-"}
    codes = [("\n".join(lines), not signs)]
    if "+" in signs:  # copied together with the signs of the diff
        codes.append(("\n".join(line.removeprefix("+") for line in lines
                                if line[0] == "+" or "-" not in signs), True))
    hunks = _hunks(diff)
    for code, parts in codes:
        if code.strip() and (found := _find(hunks, code, parts)):
            return found[0]
    return None
