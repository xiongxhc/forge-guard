from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
import requests
from .brief import load_brief
from .checklists import checklist_for
from .config import Config
from .gitlab import GitLab, GitLabError, rebase_url, rewrite_gitlab_links
from .groups import group_files, path_of
from .lines import find_line
from .state import State

MARKER = "<!-- forge-guard-review -->"


PROMPT = """You are reviewing a GitLab merge request for an internal team.
Respond with ONLY a JSON object, no prose, matching:
{{"verdict":"clean"|"issues","summary":"...","issues":[{{"severity":"high|medium|low","file":"...","quote":"the changed line the issue is about, copied exactly from the diff","note":"..."}}],"tests_opinion":"..."}}
Rules:
- Flag ONLY defects where you can state a concrete failure: wrong behavior,
  crash, data loss, security hole, or a specific maintenance trap. Each issue's
  note MUST name that concrete consequence.
- NO style, taste, naming, or formatting comments. NO speculation. If you are
  not sure something is a real problem, OMIT it — a missed nitpick costs
  nothing; a false alarm costs trust.
- Judge ONLY the change shown in the diff. Project rules and full file
  contents, when provided, are context for judging the change; pre-existing
  issues outside the diff are out of scope.
- For Content Security Policy (CSP) changes, consider style-src,
  style-src-elem and style-src-attr with their style-src/default-src fallback
  and effective policy. Flag 'unsafe-inline' only when the supplied material
  supports a concrete security consequence; an effective nonce/hash can make
  it ignored, so the token alone is not a defect. Remediation must preserve
  required styles without weakening security. Static review does not verify
  deployed headers or browser behavior; never claim a release is verified.
- Code outranks docs. Project rules files may be stale; if a stated rule
  contradicts what the file contents show, trust the code and never raise
  an issue on the rule's authority alone.
- verdict "issues" only if a high/medium issue survives the rules above, OR
  feature changes clearly lack test changes.
- Be terse. Max 4 issues, most severe first.
{checklist}
MR title: {title}
Target branch: {target}
Description:
{description}

{others}{hidden}{context}Diff:
{diff}
"""

SKEPTIC_PROMPT = """You previously reviewed a merge request and reported these issues:
{issues}

Re-examine each against the material below as a skeptical senior engineer.
KEEP an issue only if you can defend its concrete failure scenario; DROP
anything that is a style preference, speculative, or that you cannot fully
justify from the diff and provided context alone. Then ask of
each one: would its author change the code because of it? DROP it if not, for
example when only an input that never occurs in practice triggers it, when a
comment beside the code accepts it as a limit, or when nobody would notice the
harm. A state that the changed code itself can reach does occur. Input
from an attacker does occur, and no comment excuses a security hole or lost data.
Respond with ONLY the same JSON schema containing the surviving issues, at most
10, most severe first. Merge findings that describe the same defect. If none
survive and tests are adequate, verdict is "clean". The summary is about the
whole merge request.
For CSP findings, judge the effective style-src/style-src-elem/style-src-attr
policy, including style-src/default-src fallback. DROP 'unsafe-inline' findings
based only on the token: an effective nonce/hash can make it ignored. KEEP only
a concrete security consequence supported by the supplied material, with
remediation that preserves required styles without weakening security. Static
review does not verify deployed headers or browser behavior; never claim a
release is verified. Pre-existing issues outside the diff remain out of scope.
{{"verdict":"clean"|"issues","summary":"...","issues":[{{"severity":"high|medium|low","file":"...","quote":"the changed line the issue is about, copied exactly from the diff","note":"..."}}],"tests_opinion":"..."}}

{hidden}{context}Diff:
{diff}
"""

RULES_FILES = (".forgeguard.md", "CLAUDE.md")
RULES_CAP = 16_000       # bytes of the rules file injected into the prompt
FILE_CAP = 100_000       # per-file content cap in files mode
RAW_CAP = 20_000_000     # bytes of GitLab's answer when it is asked for the raw diffs
MERGED_REVIEWS = 5       # reviews of already merged MRs per run
PAUSES = (5, 15, 60, 240)  # minutes until a failed review of the same version is tried again
OUTAGE_PAUSE = 30        # the longest one while no other review works either

def _fetch_raw(gl: GitLab, pid: int, path: str, ref: str) -> str | None:
    # Context is advisory: any fetch failure degrades the review to less
    # context, never to no review.
    try:
        return gl.get_raw(f"/projects/{pid}/repository/files/"
                          f"{quote(path, safe='')}/raw", ok404=True, ref=ref)
    except (GitLabError, requests.RequestException):
        return None

def _one_line(path: str) -> str:
    return " ".join(path.splitlines())  # a file name may hold a line break

def _code(name: str) -> str:
    # A file name for the note. A backtick or a line break in it would end the code mark, and the
    # rest would work as Markdown.
    return f"`{_one_line(str(name)).replace('`', chr(39))}`"

def _nothing_to_read(change: dict) -> bool:
    # Only renamed or given another mode. A new file has another mode as well, and GitLab says when
    # it left a diff out.
    return bool(change.get("empty")) or not (
        change.get("diff") or change.get("too_large") or change.get("collapsed")) and bool(
        change.get("renamed_file")
        or not change.get("new_file") and change.get("a_mode") != change.get("b_mode"))

def _names(paths: list[str], most: int = 100) -> str:
    more = f" and {len(paths) - most} more" if len(paths) > most else ""
    return ", ".join(map(_one_line, paths[:most])) + more

def _size(files: list) -> int:
    return len("\n".join(c.get("diff", "") for c in files).encode())

def _diff_cap(cfg: Config, mr: dict) -> int:
    return cfg.diff_cap_full if cfg.full_review_label in (mr.get("labels") or []) else cfg.diff_cap_bytes

def _left_out(change: dict) -> bool:
    return not (change.get("diff") or change.get("generated_file")) and bool(
        change.get("collapsed") or change.get("too_large"))

def _fill_in(gl: GitLab, pid: int, iid: int, sha: str, files: list) -> list:
    # In a change of some size GitLab leaves out the diffs of the remaining files. Asked for the raw
    # ones it gives them all. Without that answer the review goes on with what there is.
    if not any(map(_left_out, files)):
        return files
    def key(c: dict) -> tuple:  # a link that became a file is there twice, deleted and new
        return path_of(c), bool(c.get("deleted_file"))
    try:
        answer = json.loads(gl.get_bytes_bounded(f"/projects/{pid}/merge_requests/{iid}/changes",
                                                 RAW_CAP, access_raw_diffs="true") or "{}")
        # After a push in between it is about another version, which gets its own review.
        raw = {key(c): c for c in answer["changes"]} if answer["sha"] == sha else {}
    except (GitLabError, requests.RequestException,
            ValueError, KeyError, TypeError, AttributeError):  # these for an answer of another form
        return files

    def fill(c: dict) -> dict:
        entry = raw.get(key(c))
        if entry is None or not _left_out(c):
            return c
        diff = entry.get("diff") or ""
        if _left_out(entry) or len(diff.encode()) > FILE_CAP:  # over a limit of GitLab, or ours
            return {**c, "over": True}
        if re.search(r"^@@ ", diff, re.MULTILINE):
            return {**c, "diff": diff, "filled": True}
        return {**c, "empty": True}  # only moved, or not a text
    return [fill(c) for c in files]

def _fitting(files: list, cap: int) -> set[str]:
    # The files whose diffs fit into one prompt together, the first ones first.
    fitting = set()
    for c in files:
        if path_of(c) not in fitting and (size := len(c.get("diff", "").encode())) <= cap:
            cap -= size
            fitting.add(path_of(c))
    return fitting

def _hidden(files: list, shown: set[str]) -> str:
    paths = [path_of(c) for c in files if path_of(c) not in shown]
    return (f"Diffs left out for size: {_names(paths)}\n"
            "Never call something missing or drop an issue because of that.\n\n") if paths else ""

def _named_diff(files: list, shown: set[str]) -> str:
    # GitLab's diffs do not say which file they belong to.
    return "\n".join(f"--- {_one_line(c.get('old_path') or path_of(c))}\n+++ {_one_line(path_of(c))}\n"
                     f"{c.get('diff', '') if path_of(c) in shown else ''}" for c in files)

def _checklist(files: list) -> str:
    text = checklist_for(map(path_of, files))
    return ("\nLook for these defects in particular. The rules above still decide what to report:\n"
            f"{text}\n") if text else ""

def _meant(files: list, issue: dict) -> list:
    # The changed files a finding may be about: the reviewer sometimes shortens a path.
    name = str(issue["file"])
    return ([c for c in files if name and path_of(c) == name]
            or [c for c in files if name and path_of(c).endswith(f"/{name}")])

def _with_line(issue: dict, files: list) -> dict:
    # Kept with the finding, because a review that is posted later has no diff any more.
    meant, line = _meant(files, issue), None
    if len(meant) == 1:  # a short name may fit several files
        line = find_line(meant[0].get("diff", ""), str(issue.get("quote") or ""))
    return {**issue, "file": path_of(meant[0]) if line else issue["file"], "line": line}

def _flagged(files: list, issues: list) -> set[str] | None:
    # The files the findings are about. None when one of them names no changed file.
    meant = [_meant(files, i) for i in issues]
    return {path_of(c) for m in meant for c in m} if all(meant) else None

@dataclass
class Context:
    """What a prompt carries besides the change itself."""
    brief: str = ""
    rules: str = ""
    contents: dict[str, str] = field(default_factory=dict)
    omitted: list[str] = field(default_factory=list)   # too large to include
    failed: list[str] = field(default_factory=list)    # GitLab did not give the content

    def render(self, paths: set[str] | None = None) -> str:
        """As prompt text, with the full contents of all changed files or only of these."""
        contents = {p: c for p, c in self.contents.items() if paths is None or p in paths}
        omitted = [p for p in self.omitted if paths is None or p in paths]
        parts = [p for p in (self.brief, self.rules) if p]
        if contents or omitted:
            head = (f"Full content of {'each changed file' if paths is None else 'these changed files'} "
                    "at the MR head commit (a new file is complete in its diff):")
            if omitted:
                head += (f"\n[{len(omitted)} changed file(s) omitted for size: "
                         + ", ".join(map(_one_line, omitted[:10])) + "]")
            parts.append("\n".join([head] + [f"\n==== {_one_line(p)} ====\n{c}" for p, c in contents.items()]))
        return "\n\n".join(parts) + "\n\n" if parts else ""

def _fetch_context(gl: GitLab, pid: int, sha: str, files: list, cap: int,
                   brief: str | None = None) -> Context:
    context = Context()
    if brief:
        context.brief = ("Project brief (auto-generated from this codebase; the "
                         "code outranks it where they disagree):\n" + brief)
    for name in RULES_FILES:
        if rules := _fetch_raw(gl, pid, name, sha):
            context.rules = (f"Project review rules ({name} in the repo — apply "
                             f"them when judging this change):\n{rules[:RULES_CAP]}")
            break
    budget = cap
    for c in files:
        if c.get("deleted_file") or c.get("new_file") and c.get("diff"):
            continue
        path = path_of(c)
        content = _fetch_raw(gl, pid, path, sha)
        if content is None:
            context.failed.append(path)
            continue
        if "\x00" in content[:8192]:
            continue
        if (size := len(content.encode())) > FILE_CAP or size > budget:
            context.omitted.append(path)
            continue
        budget -= size
        context.contents[path] = content
    return context

_CRED_SEGMENTS = {"TOKEN", "SECRET", "KEY", "APIKEY", "PASSWORD", "PASSWD",
                  "CREDENTIAL", "CREDENTIALS", "PAT"}

def _scrubbed_env() -> dict[str, str]:
    # The review subprocess is model-driven; it must not inherit forge-guard's
    # GitLab/Feishu credentials or other secret-shaped env vars. Segment match
    # (split on "_") so PATH survives while AWS_PAT / ANTHROPIC_API_KEY don't.
    return {k: v for k, v in os.environ.items()
            if not (k.startswith("FORGEGUARD_")
                    or _CRED_SEGMENTS & set(k.upper().split("_")))}

def _claude_binary() -> str:
    # Absolute binary: launchd PATH lacks ~/.local/bin.
    return (os.environ.get("FORGEGUARD_CLAUDE_BIN")
            or shutil.which("claude")
            or os.path.expanduser("~/.local/bin/claude"))

def _codex_binary() -> str:
    return (os.environ.get("FORGEGUARD_CODEX_BIN")
            or shutil.which("codex")
            or os.path.expanduser("~/.local/bin/codex"))

class ReviewLimit(RuntimeError):
    """Reviewer usage limit hit; reset time may be unavailable."""
    def __init__(self, resets_at, window: str = "usage", detail: str = "",
                 provider: str = "Claude"):
        self.resets_at, self.window, self.detail, self.provider = (
            resets_at, window, detail, provider)
        super().__init__(f"{provider} {window.replace('_', '-')} usage limit reached")

# Backwards-compatible name for callers/tests written before Codex support.
ClaudeLimit = ReviewLimit

class NotReady(RuntimeError):
    """GitLab lists a new MR before its diff exists, and updates it once the diff is there."""

# Claude Code's limit wording has varied ("usage limit reached", "You've hit
# your session limit · resets 3:30pm"); match the family, not one phrase.
_LIMIT_TEXT = re.compile(r"(usage|session|weekly|rate) limit|hit your [^.\n]{0,30}limit|limit reached", re.I)

# Most recent rate_limit_info reported by claude -p (utilization, resetsAt,
# rateLimitType, status). Module state on purpose: the tick reads it after a
# review to warn before the limit is actually hit.
RATE_LIMIT: dict = {}
_RATE_LIMIT_LOCK = threading.Lock()  # reviews of one merge request run side by side

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["clean", "issues"]},
        "summary": {"type": "string"},
        "issues": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "file": {"type": "string"},
                    "quote": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["severity", "file", "quote", "note"],
                "additionalProperties": False,
            },
        },
        "tests_opinion": {"type": "string"},
    },
    "required": ["verdict", "summary", "issues", "tests_opinion"],
    "additionalProperties": False,
}
# The second check may keep the findings of several first ones.
FINAL_SCHEMA = {**VERDICT_SCHEMA, "properties": {
    **VERDICT_SCHEMA["properties"],
    "issues": {**VERDICT_SCHEMA["properties"]["issues"], "maxItems": 10}}}

def fmt_reset(ts) -> str:
    if not ts:
        return "an unknown time"
    t = datetime.fromtimestamp(ts).astimezone()
    today = datetime.now().astimezone().date()
    return t.strftime("%H:%M") if t.date() == today else t.strftime("%a %d %b %H:%M")

def run_claude(prompt: str) -> dict:
    # Flags per fleet schedule-lib: without --strict-mcp-config
    # --setting-sources= a scheduled claude -p loads the claude-mem MCP
    # stack and deadlocks on shared chroma. stream-json (needs --verbose)
    # is the only output mode that carries the rate_limit_event, which is
    # how the tick learns the reset time when the usage limit is hit.
    try:
        r = subprocess.run([_claude_binary(), "-p", "--output-format", "stream-json",
                            "--verbose", "--strict-mcp-config", "--setting-sources="],
                           input=prompt, capture_output=True, text=True, timeout=300,
                           env=_scrubbed_env(), cwd=tempfile.gettempdir())
    except subprocess.TimeoutExpired as e:
        # Must be a RuntimeError: anything else escapes the tick and kills it.
        raise RuntimeError(f"claude timed out after {e.timeout:.0f}s") from e
    result, rate = None, None
    for line in r.stdout.splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") == "rate_limit_event":
            rate = o.get("rate_limit_info") or rate
        elif o.get("type") == "result":
            result = o
    if rate:
        with _RATE_LIMIT_LOCK:
            RATE_LIMIT.clear()
            RATE_LIMIT.update(rate)
    rate = rate or {}
    text = str((result or {}).get("result") or "")
    failed = r.returncode != 0 or result is None or result.get("is_error")
    if failed and (rate.get("status") not in (None, "allowed", "allowed_warning")
                   or _LIMIT_TEXT.search(text + r.stderr)):
        raise ClaudeLimit(rate.get("resetsAt"), rate.get("rateLimitType", "usage"),
                          detail=(text or r.stderr).strip()[:120])
    if r.returncode != 0:
        raise RuntimeError(f"claude exited {r.returncode}: {r.stderr[:200]}")
    if result is None or result.get("is_error"):
        raise RuntimeError(f"claude error: {text[:200]}")
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError) as e:
        raise RuntimeError(f"unparseable claude output: {text[:200]}") from e

def run_codex(prompt: str, model: str, final: bool = False) -> dict:
    with tempfile.TemporaryDirectory(prefix="forgeguard-codex-") as tmp:
        schema_path = Path(tmp) / "verdict-schema.json"
        output_path = Path(tmp) / "verdict.json"
        schema_path.write_text(json.dumps(FINAL_SCHEMA if final else VERDICT_SCHEMA))
        cmd = [_codex_binary(), "exec", "--model", model,
               "--config", 'model_reasoning_effort="high"',
               "--disable", "shell_tool", "--disable", "multi_agent",
               "--config", "tools.view_image=false",
               "--config", 'web_search="disabled"',
               "--ephemeral", "--sandbox", "read-only",
               "--ignore-user-config", "--ignore-rules",
               "--skip-git-repo-check", "--json",
               "--output-schema", str(schema_path),
               "--output-last-message", str(output_path), "-"]
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                               timeout=300, env=_scrubbed_env(), cwd=tmp)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"codex timed out after {e.timeout:.0f}s") from e
        detail = "\n".join(p for p in (r.stderr, r.stdout) if p).strip()
        if r.returncode != 0 and _LIMIT_TEXT.search(detail):
            raise ReviewLimit(None, detail=detail[:120], provider="Codex")
        if r.returncode != 0:
            raise RuntimeError(f"codex exited {r.returncode}: {detail[:200]}")
        if not output_path.exists() or not output_path.read_text().strip():
            raise RuntimeError("codex returned no structured output")
        text = output_path.read_text()
        try:
            verdict = json.loads(text)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"unparseable codex output: {text[:200]}") from e
        # The prompt allows "clean" with low notes and "issues" for missing tests
        # alone; only a clean verdict that lists a high/medium issue contradicts itself.
        if verdict["verdict"] == "clean" and any(
                i["severity"] != "low" for i in verdict["issues"]):
            raise RuntimeError("inconsistent codex verdict and issues")
        return verdict

def run_reviewer(prompt: str, cfg: Config, final: bool = False) -> dict:
    v = (run_codex(prompt, cfg.review_model, final) if cfg.review_provider == "codex"
         else run_claude(prompt))
    try:  # Claude answers without a schema. An incomplete answer that is kept would fail for ever.
        v["verdict"], v["summary"], [(i["severity"], i["file"], i["note"]) for i in v.get("issues", [])]
    except (KeyError, TypeError) as e:
        raise RuntimeError(f"incomplete review: {type(e).__name__} {e}") from e
    return v

def _model_worked(state: State, cfg: Config) -> None:
    state.set_cursor("model_worked", datetime.now(timezone.utc).isoformat())
    provider = "Codex" if cfg.review_provider == "codex" else "Claude"
    state.clear_flags(f"limit:{provider}:", ":unknown")

def _warn_near_limit(state: State, feishu, cfg: Config) -> None:
    # Top-level utilization only appears once a threshold is crossed; the
    # per-window block is always there.
    window, resets = RATE_LIMIT.get("rateLimitType", "usage"), RATE_LIMIT.get("resetsAt")
    win = (RATE_LIMIT.get("unifiedWindows") or {}).get(window) or {}
    u = RATE_LIMIT.get("utilization") or win.get("utilization") or 0
    if u >= cfg.limit_warn and state.flag_once(f"limitwarn:{window}:{resets}"):
        feishu.notify(f"⚠️ forge-guard is at {u:.0%} of the Claude {window.replace('_', '-')} "
                      f"usage limit — it resets at {fmt_reset(resets)}. If it hits 100%, "
                      f"reviews pause and resume automatically after the reset.")

def _no_commands(text: str) -> str:
    # GitLab runs a line of a note that starts with "/" as a command, with the rights of the
    # account that posts. Parts of a note are written by the model, which reads untrusted text.
    return re.sub(r"(^|[\r\n])(\s*)/", r"\1\2\\/", text)

def _replace_note(gl: GitLab, pid: int, iid: int, body: str, bots: list[GitLab]) -> bool:
    # Only its author may edit a note, and overlapping token views let any of our
    # bots pick up an MR: the bot that wrote the note edits it.
    for note in gl.get_all(f"/projects/{pid}/merge_requests/{iid}/notes"):
        if str(note.get("body", "")).startswith(MARKER):
            unknown = None
            for bot in bots:
                try:
                    mine = bot.user_id == note["author"]["id"]
                except GitLabError as e:  # an expired token concerns only its own notes
                    unknown = e
                    continue
                if mine:
                    bot.put(f"/projects/{pid}/merge_requests/{iid}/notes/{note['id']}",
                            body=_no_commands(body))
                    return True
            if unknown:
                raise unknown
    return False

def _upsert_note(gl: GitLab, pid: int, iid: int, body: str, bots: list[GitLab]) -> None:
    if not _replace_note(gl, pid, iid, body, bots):
        gl.post(f"/projects/{pid}/merge_requests/{iid}/notes", body=_no_commands(body))

def _render_note(v: dict, project: dict, sha: str, cfg: Config) -> str:
    blob = rebase_url(f"{project['web_url']}/-/blob/{sha}/", cfg.gitlab_url)
    lines = [MARKER, f"**forge-guard review — {v['verdict']}**", "", v["summary"], ""]
    for i in v.get("issues", []):
        place = _code(i["file"])
        if line := i.get("line"):
            place = f"[{_code(i['file'] + f':{line}')}]({blob}{quote(i['file'])}#L{line})"
        lines.append(f"- **{i['severity']}** {place} — {i['note']}")
    if v.get("more"):
        lines += ["", "Only the ten most severe findings are listed."]
    for why, paths in v.get("unread", {}).items():
        lines += ["", f"Not read, because {why}: " + _names(list(map(_code, paths)), 10)]
    lines += ["", f"_Tests: {v.get('tests_opinion', '')}_", "", f"_Reviewed commit {sha[:8]}_"]
    return "\n".join(lines)

def _skip_reason(state: State, cfg: Config, mr: dict) -> str | None:
    # Why this version was not reviewed on purpose. Adding the full-review label reopens
    # the question, unless the label cannot change the answer ("final").
    s = json.loads(state.get_cursor(f"skipped:{mr['project_id']}:{mr['iid']}") or "{}")
    if s.get("sha") == mr["sha"] and (
            s["final"] or cfg.full_review_label not in (mr.get("labels") or [])):
        return s["reason"]
    return None

def _finished(state: State, pid: int, iid: int, sha: str) -> dict | None:
    # The verdict on this version when its review is done and only waits to be posted.
    saved = json.loads(state.get_cursor(f"verdict:{pid}:{iid}") or "{}")
    return saved["verdict"] if saved.get("sha") == sha else None

def _done(state: State, cfg: Config, mr: dict) -> bool:
    return (state.get_cursor(f"reviewed:{mr['project_id']}:{mr['iid']}") == mr["sha"]
            or _skip_reason(state, cfg, mr) is not None)

def _unapprove(pid: int, iid: int, bots: list[GitLab]) -> None:
    # Any of our accounts may have approved an earlier version.
    for bot in bots:
        try:
            bot.post(f"/projects/{pid}/merge_requests/{iid}/unapprove")
        except (GitLabError, requests.RequestException):
            pass

def _publish(gl: GitLab, state: State, feishu, cfg: Config, project: dict, mr: dict,
             sha: str, verdict: dict, bots: list[GitLab]) -> None:
    pid, iid, author = mr["project_id"], mr["iid"], mr["author"]["username"]
    clean, n = verdict["verdict"] == "clean", len(verdict.get("issues", []))
    _upsert_note(gl, pid, iid, rewrite_gitlab_links(_render_note(verdict, project, sha, cfg), cfg), bots)
    after_merge = f"🔎 Reviewed after merge: {mr['title']}, " + ("no issues" if clean else f"{n} issue(s)")
    if mr.get("state") == "merged":
        title = after_merge
    elif clean:
        try:
            gl.post(f"/projects/{pid}/merge_requests/{iid}/approve", sha=sha)
            title = f"✅ Approved: {mr['title']}"
        except GitLabError:
            # Refused, mostly because someone merged or pushed while the review ran.
            try:
                now = gl.get(f"/projects/{pid}/merge_requests/{iid}")
            except (GitLabError, requests.RequestException):
                now = {}
            if now.get("state") == "merged":
                title = after_merge
            elif now.get("sha", sha) != sha:
                title = (f"✅ No issues in older commit {sha[:8]}: {mr['title']} — "
                         f"the newer version gets its own review")
            else:
                title = f"✅ No issues: {mr['title']}"
    else:
        title = f"📝 Review: {mr['title']} — {n} issue(s)"
        _unapprove(pid, iid, bots)
    if not feishu.open_id(author) and state.flag_once(f"usermap:{author}"):
        feishu.notify(f"ℹ️ no Feishu mapping for GitLab user '{author}' — "
                      f"add to forge-guard-usermap.json to enable @mentions")
    # The message goes out last: a failure after it would send it again.
    feishu.notify_post(
        title,
        [[{"tag": "text", "text": rewrite_gitlab_links(verdict["summary"], cfg)}],
         [{"tag": "text", "text": "MR: "},
          {"tag": "a", "text": f"!{iid}", "href": rebase_url(mr["web_url"], cfg.gitlab_url)}],
         [{"tag": "text", "text": "head commit: "},
          {"tag": "a", "text": sha[:8],
           "href": rebase_url(f"{project['web_url']}/-/commit/{sha}", cfg.gitlab_url)}],
         [{"tag": "text", "text": f"review by {cfg.review_model}"}]]
        + ([[{"tag": "text", "text": cfg.footer}]] if cfg.footer else []),
        at_gitlab_user=author, once=f"review:{pid}:{iid}:{sha}")
    state.set_cursor(f"reviewed:{pid}:{iid}", sha)
    state.drop_cursor(f"verdict:{pid}:{iid}")
    state.drop_cursor(f"skipped:{pid}:{iid}")
    state.drop_cursor(f"failing:noreview:{pid}:{iid}:{sha}")
    state.save(cfg.state_path)  # a run that dies later must not post this again

def _run_with_retry(prompt: str, cfg: Config, final: bool = False) -> dict:
    # For a change with several groups: among many calls one hiccup is likely.
    try:
        return run_reviewer(prompt, cfg, final)
    except ReviewLimit:
        raise
    except RuntimeError:
        return run_reviewer(prompt, cfg, final)

def _review_all(run, prompts: dict[str, str], cfg: Config, answers: dict[str, dict]) -> None:
    # Adds the answers. After a failure the next run asks for the rest.
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = {key: pool.submit(run, prompt, cfg) for key, prompt in prompts.items()}
        wait(runs.values(), return_when=FIRST_EXCEPTION)
        pool.shutdown(cancel_futures=True)
    done = {key: r for key, r in runs.items() if not r.cancelled()}
    answers.update({key: r.result() for key, r in done.items() if not r.exception()})
    errors = [e for r in done.values() if (e := r.exception())]
    if errors:
        raise next((e for e in errors if isinstance(e, ReviewLimit)), errors[0])

def _trying(state: State, mr: dict) -> dict:
    # What there is of a version whose review is not finished: the answers so far, by their
    # prompt, the last try, and the minutes to wait after it (0: it has not failed yet).
    known = json.loads(state.get_cursor(f"trying:{mr['project_id']}:{mr['iid']}") or "{}")
    return known if known.get("sha") == mr["sha"] else {
        "sha": mr["sha"], "answers": {}, "pause": 0, "tried": datetime.now(timezone.utc).isoformat()}

def _resting(state: State, mr: dict) -> bool:
    trying = _trying(state, mr)
    waited = datetime.now(timezone.utc) - _event_time(trying["tried"])
    return waited < timedelta(minutes=trying["pause"])

def _rest(state: State, mr: dict) -> None:
    # Without another review that has worked since the last try, the model may be the problem, and
    # nothing should wait long once it is back.
    trying = _trying(state, mr)
    worked = _event_time(state.get_cursor("model_worked"))
    longer = min((p for p in PAUSES if p > trying["pause"]), default=PAUSES[-1])
    if not worked or worked < _event_time(trying["tried"]):
        longer = max(trying["pause"], min(longer, OUTAGE_PAUSE))
    trying["pause"] = longer
    trying["tried"] = datetime.now(timezone.utc).isoformat()
    state.set_cursor(f"trying:{mr['project_id']}:{mr['iid']}", json.dumps(trying))

def _severity(issue: dict) -> int:
    # An unknown word comes first, so that it is never the one that is left out.
    return {"high": 1, "medium": 2, "low": 3}.get(str(issue["severity"]).lower(), 0)

def _judge(state: State, cfg: Config, mr: dict, files: list, context: Context) -> dict:
    # Many files are read in groups. One second check then looks at all findings together.
    # GitLab leaves the diff of a very large file empty, but its content can be read.
    readable = {path_of(c) for c in files if c.get("diff")
                or path_of(c) in context.contents and not _nothing_to_read(c)}
    unread = _names([path_of(c) for c in files if path_of(c) not in readable])
    groups = group_files([c for c in files if path_of(c) in readable])
    if len(groups) == 1:
        groups = [files]
    prompts, shown, cap = [], set(), _diff_cap(cfg, mr)
    for group in groups:
        own = {path_of(c) for c in group}
        fitting = _fitting(sorted(group, key=lambda c: "filled" in c), cap)
        shown |= fitting
        elsewhere = readable - own
        others = _names([path_of(c) for c in files if path_of(c) in elsewhere])
        prompts.append(PROMPT.format(
            title=mr["title"], target=mr["target_branch"],
            description=mr.get("description") or "", checklist=_checklist(group),
            others=("Other files changed in this merge request, reviewed separately: "
                    f"{others}\nTests for this part may be among them.\n"
                    + (f"Also changed, but without a diff to read: {unread}\n" if unread else "")
                    + "\n") if others else "",
            hidden=_hidden(group, fitting),
            context=context.render(own if others else None), diff=_named_diff(group, fitting)))
    run = _run_with_retry if len(groups) > 1 else run_reviewer
    trying = _trying(state, mr)
    answers = trying["answers"]
    keys = [hashlib.sha1(p.encode(errors="replace")).hexdigest() for p in prompts]
    missing = {key: p for key, p in zip(keys, prompts) if key not in answers}
    try:
        _review_all(run, missing, cfg, answers)
    finally:
        state.set_cursor(f"trying:{mr['project_id']}:{mr['iid']}", json.dumps(trying))
    if missing:
        _model_worked(state, cfg)
    parts = [answers[key] for key in keys]
    v = parts[0] if len(parts) == 1 else {
        "verdict": "clean" if all(p["verdict"] == "clean" for p in parts) else "issues",
        "summary": " ".join(p["summary"] for p in parts)[:600],
        "issues": [i for p in parts for i in p.get("issues", [])],
        "tests_opinion": " ".join(p.get("tests_opinion", "") for p in parts)[:600]}
    found = sorted(v.get("issues", []), key=_severity)
    if v["verdict"] != "clean" and found:
        # While there is room: the files with a finding, then their groups, then the rest.
        meant = [c for i in found for c in _meant(files, i)]
        near = [c for group in groups if any(c in group for c in meant) for c in group]
        fitting = _fitting(meant + near + files, cap)
        v = run(SKEPTIC_PROMPT.format(
            hidden=_hidden(files, fitting),
            issues=json.dumps(found, ensure_ascii=False),
            context=context.render(_flagged(files, found)),
            diff=_named_diff(files, fitting)), cfg, final=True)
        _model_worked(state, cfg)
    issues = sorted(v.get("issues", []), key=_severity)[:10]
    unread = {why: [path_of(c) for c in files if not c.get("diff") and not _nothing_to_read(c)
                    and c.get("over", False) == over and path_of(c) in paths] for why, over, paths in (
        ("GitLab gives no diff and the content is over the size limit", False, context.omitted),
        ("GitLab gives no diff and the content could not be fetched", False, context.failed),
        ("diff and content are over the size limit", True, context.omitted),
        ("the diff is over the size limit and the content could not be fetched", True, context.failed))}
    unread["the change is too large for one review"] = [
        path_of(c) for c in files if c.get("diff") and path_of(c) not in shown | context.contents.keys()]
    return {**v, "issues": issues, "more": len(found) > 10 and len(issues) == 10,
            "unread": {why: paths for why, paths in unread.items() if paths}}

def _read(gl: GitLab, cfg: Config, project: dict, mr: dict, sha: str,
          files: list) -> tuple[list, Context]:
    # All that a review of this version reads: the changed files with their diffs, and the context.
    files = _fill_in(gl, mr["project_id"], mr["iid"], sha, files)
    if cfg.review_mode != "files":
        return files, Context()
    # The diff spends the same budget: a big (labelled) diff leaves less room for file content, so
    # every prompt stays bounded instead of stacking both caps.
    room = cfg.context_cap_bytes - min(_size(files), _diff_cap(cfg, mr))
    return files, _fetch_context(gl, mr["project_id"], sha, files, max(0, room),
                                 brief=load_brief(cfg, project["path_with_namespace"]))

def _review_mr(gl: GitLab, state: State, feishu, cfg: Config, project: dict, mr: dict,
               bots: list[GitLab]) -> str:
    pid, iid = mr["project_id"], mr["iid"]
    if v := _finished(state, pid, iid, mr["sha"]):  # needs no look at the change any more
        _publish(gl, state, feishu, cfg, project, mr, mr["sha"], v, bots)
        return "reviewed"
    changes = gl.get(f"/projects/{pid}/merge_requests/{iid}/changes")
    sha = changes.get("sha") or mr["sha"]  # someone may have pushed since the MR was listed
    if state.get_cursor(f"reviewed:{pid}:{iid}") == sha:
        return "reviewed"
    files = changes.get("changes", [])
    # Truncation is only what GitLab itself marks (changes_count
    # "N+" / overflow); that payload is a fragment, not the MR, so
    # it is never reviewed. A blank per-file diff alone is normal —
    # binary, collapsed-generated, or moved files.
    partial = (str(changes.get("changes_count", "")).endswith("+")
               or bool(changes.get("overflow")))
    if not files and not partial and not changes.get("prepared_at"):
        raise NotReady("GitLab has not prepared the diff")
    coverage = f"{sum(1 for c in files if c.get('diff'))} of {len(files)}"
    mr_url = rebase_url(mr["web_url"], cfg.gitlab_url)
    full = cfg.full_review_label in (mr.get("labels") or [])
    cap, size = _diff_cap(cfg, mr), _size(files)
    reason = ("truncated" if partial else "no changes" if not files
              else "too large" if size > cap else None)
    if reason:
        silent = reason == "no changes" or mr.get("state") == "merged"
        if not silent:
            _unapprove(pid, iid, bots)
        if silent:
            pass  # nothing to say, or too late for a label or a split: the merged scan tells the author
        elif partial:
            # A review of a truncated payload reads like a verdict on the
            # MR; don't produce one. Only an already-posted review note
            # is rewritten so a stale verdict doesn't stand.
            _replace_note(gl, pid, iid, f"{MARKER}\nMR not reviewed: GitLab truncated "
                          f"the diff (content for {coverage} changed files) — too "
                          f"large for the API to serve in full.", bots)
            if not state.flagged(f"skiplarge:{pid}:{iid}"):
                feishu.notify_post(
                    f"⚠️ Review skipped: {mr['title']} — GitLab truncated the diff",
                    [[{"tag": "text", "text": "MR: "},
                      {"tag": "a", "text": f"!{iid}", "href": mr_url}],
                     [{"tag": "text", "text":
                       f"GitLab returned diff content for only {coverage} changed "
                       f"files, so no auto-review was run."}],
                     [{"tag": "text", "text":
                       "How to get it reviewed: GitLab's API can't serve this diff "
                       "in full, so the full-review label won't help — split the MR "
                       "into smaller MRs (e.g. code separate from generated docs/"
                       ".planning), each well under the current file count. Every "
                       "smaller MR is reviewed on its next push."}]],
                    at_gitlab_user=mr["author"]["username"], once=f"skiplarge:{pid}:{iid}:{sha}")
                state.flag_once(f"skiplarge:{pid}:{iid}")
        elif full:
            _upsert_note(gl, pid, iid, f"{MARKER}\nMR too large for auto-review "
                         f"even with `{cfg.full_review_label}` ({size} bytes > "
                         f"{cap} hard cap).", bots)
        else:
            _upsert_note(gl, pid, iid, f"{MARKER}\nMR too large for auto-review "
                         f"({size} bytes > {cap} cap). Add the label "
                         f"`{cfg.full_review_label}` to request a full review "
                         f"anyway (up to {cfg.diff_cap_full} bytes).", bots)
            # Alert once per MR, not per push: the note carries the
            # instructions; a labelled MR takes the review path.
            if not state.flagged(f"skiplarge:{pid}:{iid}"):
                feishu.notify_post(
                    f"⚠️ Review skipped: {mr['title']} — diff {size // 1000} KB "
                    f"> {cap // 1000} KB cap",
                    [[{"tag": "text", "text": "MR: "},
                      {"tag": "a", "text": f"!{iid}", "href": mr_url}],
                     [{"tag": "text", "text":
                       f"How to get it reviewed: open the MR → Labels (right "
                       f"sidebar) → add `{cfg.full_review_label}`. forge-guard "
                       f"reviews it on the next tick and on every later "
                       f"push, up to {cfg.diff_cap_full // 1000} KB. Above that, "
                       f"split the MR."}]],
                    at_gitlab_user=mr["author"]["username"], once=f"skiplarge:{pid}:{iid}:{sha}")
                state.flag_once(f"skiplarge:{pid}:{iid}")
        state.set_cursor(f"skipped:{pid}:{iid}", json.dumps({
            "sha": sha, "reason": reason, "final": full or reason != "too large"}))
        return "skipped_large"
    # A finished review is kept until its note and chat message are out, so a
    # failed post is retried without paying for the same review again.
    v = _finished(state, pid, iid, sha)
    if v is None:
        files, context = _read(gl, cfg, project, mr, sha, files)
        version = {**mr, "sha": sha}
        try:
            v = _judge(state, cfg, version, files, context)
        except RuntimeError as e:
            if not isinstance(e, ReviewLimit):  # that pauses all reviews
                _rest(state, version)
            raise
        finally:
            state.save(cfg.state_path)  # the answers so far are paid for
        v["issues"] = [_with_line(i, files) for i in v["issues"]]
        state.set_cursor(f"verdict:{pid}:{iid}", json.dumps({"sha": sha, "verdict": v}))
        state.drop_cursor(f"trying:{pid}:{iid}")
        state.save(cfg.state_path)
    if cfg.review_provider == "claude":
        _warn_near_limit(state, feishu, cfg)
    _publish(gl, state, feishu, cfg, project, mr, sha, v, bots)
    return "reviewed"

def _review_merged(gl: GitLab, state: State, feishu, cfg: Config, project: dict, mr: dict,
                   bots: list[GitLab]) -> str:
    # The account that listed the MR may not be allowed to read it or to comment on it. Each
    # is asked twice: one that may not read it can still post the review another one made.
    for bot in 2 * [gl, *(b for b in bots if b is not gl)]:
        try:
            return _review_mr(bot, state, feishu, cfg, project, mr, bots)
        except GitLabError as e:
            if e.status not in (403, 404):
                raise
            refused = e
    raise refused

def deliver_waiting(state: State, feishu, cfg: Config, bots: list[GitLab]) -> int:
    """Post the finished reviews an earlier run could not post, also when the MR was merged
    meanwhile. Returns how many are still waiting."""
    keys = [k for k in state.d["cursors"] if k.startswith("verdict:")]
    for key in keys:
        _, pid, iid = key.split(":")
        saved, needless = json.loads(state.get_cursor(key)), True
        for gl in bots:
            try:
                mr = gl.get(f"/projects/{pid}/merge_requests/{iid}")
                project = gl.get(f"/projects/{pid}")
                needless = (mr["state"] == "closed" or mr["sha"] != saved["sha"]
                            or project["path_with_namespace"] in cfg.exclude)
                if not needless:
                    _publish(gl, state, feishu, cfg, project, mr, saved["sha"],
                             saved["verdict"], bots)
                break
            except GitLabError as e:
                # Nothing was posted, so the next account may try. An MR that no account
                # can see any more needs no review.
                needless = needless and e.status in (403, 404)
            except (RuntimeError, KeyError, requests.RequestException):
                needless = False
                break
        if needless:
            state.drop_cursor(key)
    return sum(key in state.d["cursors"] for key in keys)

def run_review_tick(gl: GitLab, state: State, feishu, cfg: Config,
                    cursor_key: str = "mr_updated_after",
                    bots: list[GitLab] | None = None) -> dict:
    bots = bots or [gl]
    out = {"reviewed": 0, "skipped_large": 0, "failed": 0, "merged_unreviewed": 0}
    params = {"scope": "all", "state": "opened"}
    cursor = state.get_cursor(cursor_key)
    if cursor:
        params["updated_after"] = cursor
    mrs = [m for m in gl.get_all("/merge_requests", **params)
           if cfg.review_match(m["target_branch"])]
    if cursor and not state.get_cursor(f"{cursor_key}:merged"):
        # Keep the previous scan boundary before opened-MR processing advances it.
        state.set_cursor(f"{cursor_key}:merged", cursor)
    max_updated = cursor or ""
    projects: dict[int, dict] = {}
    merged_reviews = MERGED_REVIEWS
    now, resting = datetime.now(timezone.utc), False
    for key in [k for k in state.d["cursors"] if k.startswith("trying:")]:
        if now - _event_time(json.loads(state.get_cursor(key))["tried"]) > timedelta(days=7):
            state.drop_cursor(key)  # closed meanwhile, or out of reach
    try:
        for i, mr in enumerate(mrs):
            pid, iid, sha = mr["project_id"], mr["iid"], mr["sha"]
            try:
                if not _done(state, cfg, mr):
                    if _resting(state, mr):
                        resting = True  # it failed a short while ago, and stays in the list
                        continue
                    project = projects.setdefault(pid, gl.get(f"/projects/{pid}"))
                    if project["path_with_namespace"] in cfg.exclude:
                        continue
                    out[_review_mr(gl, state, feishu, cfg, project, mr, bots)] += 1
                max_updated = max(max_updated, mr["updated_at"])
            except ReviewLimit as e:
                # Every further call this tick would fail the same way; stop
                # here, hold the cursor, and say once per window when the
                # lane comes back. Next ticks retry silently until it does.
                out["failed"] += 1
                reset_key = e.resets_at if e.resets_at is not None else "unknown"
                if state.flag_once(f"limit:{e.provider}:{e.window}:{reset_key}"):
                    waiting = sum(1 for m in mrs[i:] if not _done(state, cfg, m))
                    when = (fmt_reset(e.resets_at) if e.resets_at
                            else f"an unknown time ({e.provider} said: {e.detail})")
                    feishu.notify(rewrite_gitlab_links(f"⏸️ forge-guard paused: {e.provider} "
                                  f"{e.window.replace('_', '-')} "
                                  f"usage limit reached. Reviews resume at {when}; "
                                  f"{waiting} MR(s) waiting will be reviewed then.", cfg))
                merged_reviews = 0
                break
            except NotReady:
                continue
            except (RuntimeError, KeyError, GitLabError, requests.RequestException) as e:
                out["failed"] += 1
                # Failure ≠ clean review: surface it once per MR head; the held
                # cursor retries the review itself every tick.
                key = f"reviewfail:{pid}:{iid}:{sha}"
                if state.flag_once(key):
                    url = (rebase_url(mr["web_url"], cfg.gitlab_url)
                           if mr.get("web_url") else f"{pid}!{iid}")
                    feishu.notify(rewrite_gitlab_links(
                        f"⚠️ review failed: {url} — {type(e).__name__}: "
                        f"{str(e)[:160]} — will be tried again", cfg), once=key)
                continue
        if max_updated and out["failed"] == 0 and not resting:
            state.set_cursor(cursor_key, max_updated)
        _check_merged_without_review(gl, state, feishu, cfg, cursor_key, out, bots, merged_reviews)
    finally:
        state.save(cfg.state_path)
    return out

def _event_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _temporary(e: Exception) -> bool:
    return isinstance(e, (NotReady, requests.RequestException)) or (
        isinstance(e, GitLabError) and (e.status == 429 or e.status >= 500))

def _check_merged_without_review(gl: GitLab, state: State, feishu, cfg: Config,
                                 cursor_key: str, out: dict, bots: list[GitLab],
                                 budget: int) -> None:
    # Protection guarantees an MR, not a review of it: an author can merge
    # inside the tick window and the opened-state review never happens.
    # Review those merges now, or tell the author why there is no review;
    # the first tick only sets a baseline.
    merged_key = f"{cursor_key}:merged"
    baseline = state.get_cursor(merged_key) or state.get_cursor(cursor_key)
    baseline_at = _event_time(baseline)
    if baseline_at is None:
        return
    mrs = gl.get_all("/merge_requests", scope="all", state="merged", updated_after=baseline)
    max_updated = baseline
    max_updated_at = baseline_at
    for mr in mrs:
        updated_at = _event_time(mr.get("updated_at"))
        if updated_at is not None and updated_at > max_updated_at:
            max_updated, max_updated_at = mr["updated_at"], updated_at
    projects: dict[int, dict] = {}
    fresh: dict[str, dict] = {}  # by the flag that is set once its author was told
    held = False

    def hold(key: str) -> bool:
        # A failure may keep the scan in place for a day, counted from its first time: one
        # that lasts is reported in the end, a hiccup costs nothing however old the merge is.
        nonlocal held
        now = datetime.now(timezone.utc)
        since = state.get_cursor(f"failing:{key}") or now.isoformat()
        if now - _event_time(since) >= timedelta(days=1):
            return False
        state.set_cursor(f"failing:{key}", since)
        held = True
        return True

    for mr in mrs:
        pid, iid, sha = mr["project_id"], mr["iid"], mr["sha"]
        # A comment or commit mention can update a months-old merged MR.
        # Advance discovery past it, but only look at a merge in this window.
        merged_at = _event_time(mr.get("merged_at"))
        if merged_at is None or merged_at <= baseline_at:
            continue
        if not cfg.review_match(mr["target_branch"]):
            continue
        key = f"noreview:{pid}:{iid}:{sha}"
        if (state.get_cursor(f"reviewed:{pid}:{iid}") == sha
                or state.flagged(key) or key in fresh):
            continue
        try:
            project = projects.setdefault(pid, gl.get(f"/projects/{pid}"))
            if project["path_with_namespace"] in cfg.exclude:
                continue
            if _skip_reason(state, cfg, mr) is None:
                if budget <= 0:
                    held = True
                    continue
                if _review_merged(gl, state, feishu, cfg, project, mr, bots) == "reviewed":
                    out["reviewed"] += 1
                    budget -= 1
                    continue
        except ReviewLimit:
            out["failed"] += 1
            budget, held = 0, True
            continue
        except (RuntimeError, KeyError, requests.RequestException) as e:
            finished = _finished(state, pid, iid, sha) is not None
            if finished or not isinstance(e, (GitLabError, NotReady, requests.RequestException)):
                budget -= 1
            refused = isinstance(e, GitLabError) and e.status in (403, 404)  # to every account
            if not refused and (finished or _temporary(e)) and hold(key):
                out["failed"] += not isinstance(e, NotReady)
                continue
            if pid not in projects and not _temporary(e):
                continue  # the project is gone for this account
            # There will be no review. The reason is on record, so nothing is tried or paid
            # for again until the author has been told.
            state.drop_cursor(f"verdict:{pid}:{iid}")
            state.drop_cursor(f"trying:{pid}:{iid}")
            state.drop_cursor(f"failing:{key}")
            state.set_cursor(f"skipped:{pid}:{iid}", json.dumps({
                "sha": sha, "final": True,
                "reason": rewrite_gitlab_links(f"{type(e).__name__}: {str(e)[:160]}", cfg)}))
        reason = _skip_reason(state, cfg, mr)
        if reason == "no changes":
            state.drop_cursor(f"failing:{key}")
            continue
        if reason in ("truncated", "too large"):
            reason = f"the diff is {reason}"
        out["merged_unreviewed"] += 1
        fresh[key] = {**mr, "_reason": reason,
                      "_merge_time": merged_at.strftime("%d %b %Y, %H:%M UTC").lstrip("0")}

    def tell(keys, title: str, lines: list, user: str | None = None,
             suffix: str = "") -> Exception | None:
        # Flagged only once the chat has taken it. A failed message must not end the run.
        try:
            feishu.notify_post(title, lines, at_gitlab_user=user, once=" ".join(keys) + suffix)
        except (RuntimeError, requests.RequestException) as e:
            return e
        for key in keys:
            state.flag_once(key)
            state.drop_cursor(f"failing:{key}")
        return None

    if len(fresh) > 3:
        rows = []
        for mr in list(fresh.values())[:15]:
            username = mr["author"]["username"]
            oid = feishu.open_id(username)
            who = ([{"tag": "at", "user_id": oid}] if oid
                   else [{"tag": "text", "text": f"@{username}"}])
            path = projects.get(mr["project_id"], {}).get("path_with_namespace", mr["project_id"])
            rows.append(who + [
                {"tag": "text", "text": " "},
                {"tag": "a", "text": f"{path}!{mr['iid']}",
                 "href": rebase_url(mr["web_url"], cfg.gitlab_url)},
                {"tag": "text", "text": f" · merged {mr['_merge_time']} · {mr['title']}"}]
                + ([{"tag": "text", "text": f" · {mr['_reason']}"}] if mr["_reason"] else []))
        if len(fresh) > 15:
            rows.append([{"tag": "text",
                          "text": f"…and {len(fresh) - 15} more"}])
        error = tell(fresh, f"⚠️ Merged without review: {len(fresh)} MRs", rows)
        if not isinstance(error, RuntimeError):  # told, or out of reach: the same list next time
            out["failed"] += error is not None
            held = held or error is not None
            fresh = {}
    for key, mr in fresh.items():
        lines = [[{"tag": "text", "text": "MR: "},
                  {"tag": "a", "text": f"!{mr['iid']}",
                   "href": rebase_url(mr["web_url"], cfg.gitlab_url)}],
                 [{"tag": "text", "text":
                   f"Merged {mr['_merge_time']} into {mr['target_branch']}. "
                   f"No recorded ForgeGuard review for head {mr['sha'][:8]}"
                   + (f": {mr['_reason']}." if mr["_reason"] else ".")}]]
        user = mr["author"]["username"]
        error = tell([key], f"⚠️ Merged without review: {mr['title']}", lines, user)
        if isinstance(error, RuntimeError):  # some titles are refused for good
            error = tell([key], f"⚠️ Merged without review: !{mr['iid']}", lines, user, ":short")
        if isinstance(error, RuntimeError) and not hold(key):
            print(f"alert given up after a day: {rebase_url(mr['web_url'], cfg.gitlab_url)}: {error}",
                  file=sys.stderr)
            state.flag_once(key)
            state.drop_cursor(f"failing:{key}")
        elif error:
            out["failed"] += 1
            held = True
    if not held:
        state.set_cursor(merged_key, max_updated)
