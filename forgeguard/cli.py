from __future__ import annotations
import fcntl, os, sys, traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import requests
from .config import Config, load_config
from .feishu import Feishu
from .gitlab import GitLab, GitLabError, rebase_url
from .protect import classify_move, ensure_protection
from .state import State

def _commit_url(project: dict, sha: str, base: str) -> str:
    return rebase_url(f"{project['web_url']}/-/commit/{sha}", base)

def run_sweep(gl: GitLab, state: State, feishu, cfg: Config,
              seen: set[int] | None = None) -> dict:
    # seen dedupes projects across per-token runs (tokens' views overlap).
    out = {"projects": 0, "protected": 0, "force_push": 0, "unmr": 0, "errors": 0}
    failed_paths: list[str] = []
    try:
        for project in gl.get_all("/projects", archived=False, membership=True):
            if project["path_with_namespace"] in cfg.exclude:
                continue
            if seen is not None:
                if project["id"] in seen:
                    continue
                seen.add(project["id"])
            out["projects"] += 1
            pid, path = project["id"], project["path_with_namespace"]
            try:
                branches = gl.get_all(f"/projects/{pid}/repository/branches")
                for b in branches:
                    name = b["name"]
                    if not cfg.branch_match(name):
                        continue
                    if ensure_protection(gl, pid, name):
                        out["protected"] += 1
                    new_tip, old_tip = b["commit"]["id"], state.get_tip(pid, name)
                    if old_tip and old_tip != new_tip:
                        move = classify_move(gl, pid, name, old_tip, new_tip)
                        if move["kind"] == "force_push":
                            out["force_push"] += 1
                            feishu.notify_post(
                                f"⚠️ Force push: {path} {name}",
                                [[{"tag": "text", "text":
                                   f"last author: {b['commit'].get('author_name', '?')}"}],
                                 [{"tag": "text", "text": "head commit: "},
                                  {"tag": "a", "text": new_tip[:8],
                                   "href": _commit_url(project, new_tip, cfg.gitlab_url)}]])
                        else:
                            commits = move["unmr_commits"]
                            out["unmr"] += len(commits)
                            if len(commits) > 3:
                                rows = []
                                for c in commits[:15]:
                                    oid = feishu.open_id(c["author_name"])
                                    who = ([{"tag": "at", "user_id": oid}] if oid
                                           else [{"tag": "text", "text": f"@{c['author_name']}"}])
                                    rows.append(who + [
                                        {"tag": "text", "text": " "},
                                        {"tag": "a", "text": c["id"][:8],
                                         "href": _commit_url(project, c["id"], cfg.gitlab_url)},
                                        {"tag": "text", "text": f" {c['title']}"}])
                                if len(commits) > 15:
                                    rows.append([{"tag": "text",
                                                  "text": f"…and {len(commits) - 15} more"}])
                                feishu.notify_post(
                                    f"⚠️ Merge without MR: {path} {name} — {len(commits)} commits",
                                    rows)
                            else:
                                for c in commits:
                                    feishu.notify_post(
                                        f"⚠️ Merge without MR: {path} {name}",
                                        [[{"tag": "text", "text": c["title"]}],
                                         [{"tag": "text", "text": "commit: "},
                                          {"tag": "a", "text": c["id"][:8],
                                           "href": _commit_url(project, c["id"], cfg.gitlab_url)}]],
                                        at_gitlab_user=c["author_name"])
                    state.set_tip(pid, name, new_tip)
            except GitLabError:
                out["errors"] += 1
                failed_paths.append(path)
                continue
        if out["errors"] > 0:
            shown = ", ".join(failed_paths[:10]) + (" …" if len(failed_paths) > 10 else "")
            feishu.notify(f"⚠️ sweep: {out['errors']} project(s) failed (GitLab errors) — "
                          f"coverage incomplete: {shown}")
    finally:
        state.save(cfg.state_path)
    return out

@contextmanager
def _state_lock(path: str):
    # Sweep and review read the state once and write it back whole: without taking turns,
    # the later one erases what the other recorded meanwhile.
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(f"{path}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield

def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] not in {"sweep", "review", "brief", "inject-gate"}:
        print("usage: forgeguard sweep|review|brief|inject-gate", file=sys.stderr)
        return 2
    if args[0] == "inject-gate":
        print("inject-gate is not implemented; follow the manual pilot runbook "
              "in docs/quality-gate-setup.md", file=sys.stderr)
        return 2
    cfg = load_config()
    if args[0] == "brief":  # does not write the state
        return _run(args[0], cfg)
    with _state_lock(cfg.state_path):
        return _run(args[0], cfg)

def _run(command: str, cfg: Config) -> int:
    state = State.load(cfg.state_path)
    clients = [GitLab(cfg)] + [GitLab(cfg, token=t) for t in cfg.extra_tokens]
    if command == "sweep":
        feishu, seen = Feishu(cfg), set()
        total = {"projects": 0, "protected": 0, "force_push": 0, "unmr": 0, "errors": 0}
        for gl in clients:
            for k, v in run_sweep(gl, state, feishu, cfg, seen=seen).items():
                total[k] += v
        print(total)
        return 0
    if command == "brief":
        from .brief import run_brief_sweep
        seen: set[int] = set()
        total = {"projects": 0, "generated": 0, "fresh": 0, "failed": 0}
        for gl in clients:
            for k, v in run_brief_sweep(gl, cfg, seen=seen).items():
                total[k] += v
        print(total)
        return 0
    if command == "review":
        from .review import deliver_waiting, run_review_tick
        feishu = Feishu(cfg)
        total = {"reviewed": 0, "skipped_large": 0,
                 "failed": deliver_waiting(state, feishu, cfg, clients), "merged_unreviewed": 0}
        status = 0
        for i, gl in enumerate(clients):
            key = "mr_updated_after" if i == 0 else f"mr_updated_after:{i}"
            flag = f"accountfail:{i}"
            try:
                out = run_review_tick(gl, state, feishu, cfg, cursor_key=key, bots=clients)
            except Exception as e:  # the other accounts still get their turn
                traceback.print_exc()
                total["failed"] += 1
                status = 1
                now, last = datetime.now(timezone.utc), state.get_cursor(flag)
                # Reported once until the account works again, and at most once an hour if it
                # comes and goes: a run after that hour still reports a failure that lasts.
                if not state.flagged(flag) and (
                        not last or now - datetime.fromisoformat(last) >= timedelta(hours=1)):
                    try:
                        feishu.notify(f"⚠️ review run of account {i + 1} of {len(clients)} failed: "
                                      f"{type(e).__name__}: {str(e)[:160]} — will retry next tick",
                                      once=f"{flag}:{last}")  # a new key for every report
                        state.flag_once(flag)
                        state.set_cursor(flag, now.isoformat())
                    except (RuntimeError, requests.RequestException):
                        pass  # the chat is down as well: reported by a later run
                continue
            state.clear_flags(flag, flag)
            for k, v in out.items():
                total[k] += v
        state.save(cfg.state_path)
        print(total)
        return status

if __name__ == "__main__":
    raise SystemExit(main())
