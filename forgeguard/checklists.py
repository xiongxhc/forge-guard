# forgeguard/checklists.py is adapted from open-code-review (https://github.com/alibaba/open-code-review), Copyright 2026 alibaba/open-code-review Contributors, Apache License 2.0.
from __future__ import annotations
from typing import Iterable

# What changed files of a language look like (path in lower case), and what to look for in them.
CHECKLISTS = (
    (lambda p: p.endswith(".java"), """Java:
- A value that can be null (map lookup, query result, optional field, unboxed wrapper) used without a check.
- A wrong condition, a missing boundary or empty-list case, an unintended switch fall-through, operator precedence.
- A database or remote call inside a loop. A query that loads an unbounded result.
- Thread safety, only with evidence of concurrent use: check-then-act, compound updates without a lock, unsafe lazy initialisation, a shared ArrayList, HashMap or SimpleDateFormat. Never for local variables, read-only access or immutable objects.
- SQL, a command or a path built from user input by concatenation."""),
    (lambda p: p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue")), """TypeScript and React:
- A value that can be undefined or null used or destructured without a check.
- A promise that is not awaited, or whose failure is not handled so the user sees nothing.
- useEffect with a missing dependency or without cleanup of a listener, timer or request. A hook called conditionally. A side effect during render.
- Requests that depend on each other run in parallel. State updated from an outdated closure.
- User input in innerHTML, dangerouslySetInnerHTML, eval or a URL without escaping. A key or token in client code."""),
    (lambda p: p.endswith(".sql") or p.endswith(".xml") and ("mapper" in p or "dao" in p), """SQL and mapper XML:
- AND and OR mixed without parentheses, a join without its condition, a LEFT JOIN turned into an inner join by WHERE, = NULL, NOT IN with a subquery that can return NULL.
- A dynamic condition that can be skipped and widens the result. An UPDATE or DELETE that can run without WHERE.
- A tenant, organisation or deleted-row filter that sibling queries have and this one lacks.
- User input through ${} or concatenation instead of #{} or parameters.
- A query that can return an unbounded result. A function on an indexed column in WHERE.
- A migration that drops or narrows data, or adds NOT NULL or UNIQUE that existing rows break."""),
    (lambda p: p.endswith(".py"), """Python:
- None, an empty list or a missing key reaching code that assumes a value.
- A mutable default argument, or module state changed across requests.
- An exception caught and dropped, or a broad except that hides the failure.
- A blocking call inside async def, a task never awaited, check-then-act on shared state.
- eval, exec, shell=True, pickle, yaml.load or SQL built from untrusted input. A secret written to a log."""),
)

def checklist_for(paths: Iterable[str]) -> str:
    """The defects to look for in these files, empty when no language is known."""
    lower = [p.lower() for p in paths]
    return "\n\n".join(text for matches, text in CHECKLISTS if any(map(matches, lower)))
