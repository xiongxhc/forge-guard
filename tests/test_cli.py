import fcntl
import threading
import pytest
import responses
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from forgeguard.config import load_config
from forgeguard.gitlab import GitLab, GitLabError
from forgeguard.state import State
from forgeguard.cli import main, run_sweep
from tests.test_config import BASE

API = "https://gitlab.example.com/api/v4"

class FakeFeishu:
    usermap: dict = {}
    def open_id(self, name): return self.usermap.get(name or "")
    def __init__(self): self.sent, self.posts = [], []
    def notify(self, text, at_gitlab_user=None, once=None): self.sent.append((text, at_gitlab_user))
    def notify_post(self, title, lines, at_gitlab_user=None, once=None):
        self.posts.append((title, lines, at_gitlab_user))

def clock(now):
    # datetime for a run that takes place at this time.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(now).astimezone(tz)
    return Clock

def _project_fixtures(tip):
    responses.get(f"{API}/projects", json=[
        {"id": 7, "path_with_namespace": "g/app",
         "web_url": "https://gitlab.internal.example/g/app"}],
        headers={"X-Next-Page": ""})
    responses.get(f"{API}/projects/7/repository/branches", json=[
        {"name": "main", "commit": {"id": tip, "author_name": "alice"}},
        {"name": "feature/x", "commit": {"id": "zzz"}}])
    responses.get(f"{API}/projects/7/protected_branches/main", json={
        "name": "main", "allow_force_push": False,
        "push_access_levels": [{"access_level": 0}],
        "merge_access_levels": [{"access_level": 30}]})

@responses.activate
def test_first_run_records_tip_silently(tmp_path):
    _project_fixtures("t1")
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    st, fk = State.load(cfg.state_path), FakeFeishu()
    out = run_sweep(GitLab(cfg), st, fk, cfg)
    assert out == {"projects": 1, "protected": 0, "force_push": 0, "unmr": 0, "errors": 0}
    assert st.get_tip(7, "main") == "t1"
    assert fk.sent == []
    projects_call = next(call for call in responses.calls
                         if urlsplit(call.request.url).path.endswith("/projects"))
    assert parse_qs(urlsplit(projects_call.request.url).query)["membership"] == ["True"]

@responses.activate
def test_force_push_alerts(tmp_path):
    _project_fixtures("t2")
    responses.get(f"{API}/projects/7/repository/merge_base", json={"id": "not-t1"})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    st = State.load(cfg.state_path)
    st.set_tip(7, "main", "t1")
    fk = FakeFeishu()
    out = run_sweep(GitLab(cfg), st, fk, cfg)
    assert out["force_push"] == 1
    title, lines, _ = fk.posts[0]
    assert title == "⚠️ Force push: g/app main"
    flat = [s for line in lines for s in line]
    links = [s for s in flat if s.get("tag") == "a"]
    assert links[0]["href"].startswith("https://gitlab.example.com/")
    assert links[0]["text"] == "t2"[:8]
    assert any("alice" in s.get("text", "") for s in flat)
    assert st.get_tip(7, "main") == "t2"

@responses.activate
def test_disconnected_history_advances_after_alert_and_next_sweep_is_clean(tmp_path):
    _project_fixtures("t2")
    responses.get(f"{API}/projects/7/repository/merge_base", status=404,
                  json={"message": "404 Merge Base Not Found"})
    for sha in ("t1", "t2"):
        responses.get(f"{API}/projects/7/repository/commits/{sha}", json={"id": sha})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    state, notifier = State(), FakeFeishu()
    state.set_tip(7, "main", "t1")
    first = run_sweep(GitLab(cfg), state, notifier, cfg)
    assert first["errors"] == 0 and first["force_push"] == 1
    assert len(notifier.posts) == 1 and notifier.sent == []
    restored = State.load(cfg.state_path)
    assert restored.get_tip(7, "main") == "t2"
    second = run_sweep(GitLab(cfg), restored, notifier, cfg)
    assert second["errors"] == second["force_push"] == 0
    assert len(notifier.posts) == 1

@responses.activate
def test_disconnected_history_failed_alert_preserves_saved_tip(tmp_path):
    import pytest
    _project_fixtures("t2")
    responses.get(f"{API}/projects/7/repository/merge_base", status=404,
                  json={"message": "404 Merge Base Not Found"})
    for sha in ("t1", "t2"):
        responses.get(f"{API}/projects/7/repository/commits/{sha}", json={"id": sha})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    state, notifier = State(), FakeFeishu()
    state.set_tip(7, "main", "t1")
    def fail(*args, **kwargs):
        raise RuntimeError("notification unavailable")
    notifier.notify_post = fail
    with pytest.raises(RuntimeError, match="notification unavailable"):
        run_sweep(GitLab(cfg), state, notifier, cfg)
    assert State.load(cfg.state_path).get_tip(7, "main") == "t1"

@pytest.mark.parametrize("missing", ["t1", "t2"])
@responses.activate
def test_disconnected_history_missing_commit_preserves_saved_tip(tmp_path, missing):
    _project_fixtures("t2")
    responses.get(f"{API}/projects/7/repository/merge_base", status=404,
                  json={"message": "404 Merge Base Not Found"})
    for sha in ("t1", "t2"):
        responses.get(f"{API}/projects/7/repository/commits/{sha}",
                      status=404 if sha == missing else 200,
                      json={"message": "404 Commit Not Found"} if sha == missing else {"id": sha})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    state, notifier = State(), FakeFeishu()
    state.set_tip(7, "main", "t1")
    result = run_sweep(GitLab(cfg), state, notifier, cfg)
    assert result["errors"] == 1 and result["force_push"] == 0
    assert notifier.posts == [] and len(notifier.sent) == 1
    assert State.load(cfg.state_path).get_tip(7, "main") == "t1"

@responses.activate
def test_failing_project_tolerated_and_alerted(tmp_path):
    responses.get(f"{API}/projects", json=[
        {"id": 7, "path_with_namespace": "g/bad",
         "web_url": "https://gitlab.internal.example/g/bad"},
        {"id": 8, "path_with_namespace": "g/app",
         "web_url": "https://gitlab.internal.example/g/app"}],
        headers={"X-Next-Page": ""})
    responses.get(f"{API}/projects/7/repository/branches",
                  json={"message": "403 Forbidden"}, status=403)
    responses.get(f"{API}/projects/8/repository/branches", json=[
        {"name": "main", "commit": {"id": "t1", "author_name": "alice"}}])
    responses.get(f"{API}/projects/8/protected_branches/main", json={
        "name": "main", "allow_force_push": False,
        "push_access_levels": [{"access_level": 0}],
        "merge_access_levels": [{"access_level": 30}]})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    st, fk = State.load(cfg.state_path), FakeFeishu()
    out = run_sweep(GitLab(cfg), st, fk, cfg)
    assert out == {"projects": 2, "protected": 0, "force_push": 0, "unmr": 0, "errors": 1}
    assert st.get_tip(8, "main") == "t1"
    assert len(fk.sent) == 1
    assert "1 project(s) failed" in fk.sent[0][0]
    assert "g/bad" in fk.sent[0][0]

@responses.activate
def test_sweep_seen_set_dedupes_projects(tmp_path):
    _project_fixtures("t9")
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    st, fk = State.load(cfg.state_path), FakeFeishu()
    seen = {7}
    out = run_sweep(GitLab(cfg), st, fk, cfg, seen=seen)
    assert out["projects"] == 0
    assert st.get_tip(7, "main") is None

@responses.activate
def test_sweep_populates_seen_set(tmp_path):
    _project_fixtures("t9")
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    seen: set = set()
    run_sweep(GitLab(cfg), State.load(cfg.state_path), FakeFeishu(), cfg, seen=seen)
    assert seen == {7}


@responses.activate
def test_sweep_protects_glob_matched_branch(tmp_path):
    responses.get(f"{API}/projects", json=[
        {"id": 7, "path_with_namespace": "g/app",
         "web_url": "https://gitlab.internal.example/g/app"}],
        headers={"X-Next-Page": ""})
    responses.get(f"{API}/projects/7/repository/branches", json=[
        {"name": "adaa/uat", "commit": {"id": "t1", "author_name": "alice"}},
        {"name": "feature/devtools", "commit": {"id": "t2", "author_name": "alice"}}],
        headers={"X-Next-Page": ""})
    responses.get(f"{API}/projects/7/protected_branches/adaa%2Fuat", json={}, status=404)
    responses.post(f"{API}/projects/7/protected_branches", json={})
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json"),
                           FORGEGUARD_BRANCHES="uat,*/uat"))
    st = State.load(cfg.state_path)
    out = run_sweep(GitLab(cfg), st, FakeFeishu(), cfg)
    assert out["protected"] == 1                       # adaa/uat protected
    assert st.get_tip(7, "adaa/uat") == "t1"
    assert st.get_tip(7, "feature/devtools") is None   # feature branch untouched


def _move_fixtures(tmp_path, commits):
    _project_fixtures("t9")
    responses.get(f"{API}/projects/7/repository/merge_base", json={"id": "t1"})
    responses.get(f"{API}/projects/7/repository/compare", json={"commits": commits})
    for c in commits:
        responses.get(f"{API}/projects/7/repository/commits/{c['id']}/merge_requests", json=[])
    cfg = load_config(dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json")))
    st = State.load(cfg.state_path)
    st.set_tip(7, "main", "t1")
    return cfg, st

@responses.activate
def test_merge_without_mr_small_batch_mentions_commit_author(tmp_path):
    cfg, st = _move_fixtures(tmp_path, [
        {"id": "c1", "title": "fix a", "author_name": "bob"},
        {"id": "c2", "title": "fix b", "author_name": "carol"}])
    fk = FakeFeishu()
    out = run_sweep(GitLab(cfg), st, fk, cfg)
    assert out["unmr"] == 2
    assert len(fk.posts) == 2
    assert fk.posts[0][2] == "bob"      # each commit @s its own author,
    assert fk.posts[1][2] == "carol"    # not the branch's last author

@responses.activate
def test_merge_without_mr_batches_over_three(tmp_path):
    commits = [{"id": f"c{i}", "title": f"fix {i}", "author_name": ("bob" if i < 3 else "carol")}
               for i in range(5)]
    cfg, st = _move_fixtures(tmp_path, commits)
    fk = FakeFeishu()
    fk.usermap = {"bob": "ou_bob"}
    out = run_sweep(GitLab(cfg), st, fk, cfg)
    assert out["unmr"] == 5
    assert len(fk.posts) == 1
    title, lines, at_user = fk.posts[0]
    assert title == "⚠️ Merge without MR: g/app main — 5 commits"
    assert at_user is None
    flat = [s for line in lines for s in line]
    assert sum(1 for s in flat if s.get("tag") == "a") == 5          # one linked sha per row
    assert {"tag": "at", "user_id": "ou_bob"} in flat                 # mapped author @-mentioned
    assert any(s.get("text", "").startswith("@carol") for s in flat)  # unmapped named
    assert any("fix 4" in s.get("text", "") for s in flat)            # commit titles present

def test_review_gives_every_run_all_bot_accounts(tmp_path, monkeypatch):
    for k, v in dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json"),
                     FORGEGUARD_GITLAB_EXTRA_TOKENS="tok2").items():
        monkeypatch.setenv(k, v)
    seen = []
    def fake(gl, state, feishu, cfg, cursor_key, bots):
        seen.append((gl, bots))
        return {"reviewed": 0, "skipped_large": 0, "failed": 0, "merged_unreviewed": 0}
    monkeypatch.setattr("forgeguard.review.run_review_tick", fake)
    assert main(["review"]) == 0
    assert [gl.s.headers["PRIVATE-TOKEN"] for gl, _ in seen] == ["tok", "tok2"]
    assert all(bots == [gl for gl, _ in seen] for _, bots in seen)

def _env(tmp_path, monkeypatch, **extra):
    for k, v in dict(BASE, FORGEGUARD_STATE=str(tmp_path / "s.json"), **extra).items():
        monkeypatch.setenv(k, v)
    return str(tmp_path / "s.json")

def _in_background(command):
    job = threading.Thread(target=main, args=([command],), daemon=True)
    job.start()
    return job

def test_sweep_waits_for_a_running_review_and_keeps_its_records(tmp_path, monkeypatch):
    # Both read the state once and write it back whole.
    path = _env(tmp_path, monkeypatch)
    sweeps = []
    def review(gl, state, feishu, cfg, cursor_key, bots):
        sweeps.append(_in_background("sweep"))      # the timers fire in the same second
        sweeps[0].join(0.3)
        state.set_cursor("reviewed:7:5", "head1")
        state.save(cfg.state_path)
        return {"reviewed": 1, "skipped_large": 0, "failed": 0, "merged_unreviewed": 0}
    def sweep(gl, state, feishu, cfg, seen):
        state.set_tip(7, "main", "t1")
        state.save(cfg.state_path)
        return {"projects": 1, "protected": 0, "force_push": 0, "unmr": 0, "errors": 0}
    monkeypatch.setattr("forgeguard.review.run_review_tick", review)
    monkeypatch.setattr("forgeguard.cli.run_sweep", sweep)
    held = open(path + ".lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX)                # the review itself waits its turn, too
    first = _in_background("review")
    first.join(0.3)
    assert first.is_alive() and not sweeps
    held.close()
    first.join(5); sweeps[0].join(5)
    st = State.load(path)
    assert st.get_cursor("reviewed:7:5") == "head1" and st.get_tip(7, "main") == "t1"

def test_brief_does_not_wait_for_the_state(tmp_path, monkeypatch):
    path = _env(tmp_path, monkeypatch)
    monkeypatch.setattr("forgeguard.brief.run_brief_sweep", lambda gl, cfg, seen: {"projects": 1})
    with open(path + ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        job = _in_background("brief")
        job.join(5)
        assert not job.is_alive()

def test_failing_account_is_reported_once_and_the_others_still_run(tmp_path, monkeypatch, capsys):
    _env(tmp_path, monkeypatch, FORGEGUARD_GITLAB_EXTRA_TOKENS="tok2")
    fk, ran = FakeFeishu(), []
    fk.notify = Mock(side_effect=[RuntimeError("feishu is down"), None, None])
    monkeypatch.setattr("forgeguard.cli.Feishu", lambda cfg: fk)
    def tick(gl, state, feishu, cfg, cursor_key, bots):
        ran.append(cursor_key)
        if broken and gl is bots[0]:
            raise GitLabError(401, "/merge_requests")
        return {"reviewed": 1, "skipped_large": 0, "failed": 0, "merged_unreviewed": 0}
    monkeypatch.setattr("forgeguard.review.run_review_tick", tick)
    codes, reports = [], []
    for broken, now in ((True, "12:00"), (True, "12:05"), (True, "12:10"), (False, "12:15"), (True, "13:05")):
        with patch("forgeguard.cli.datetime", clock(f"2026-08-07T{now}:00Z")):
            codes.append(main(["review"]))
        reports.append(fk.notify.call_count)
    assert ran == ["mr_updated_after", "mr_updated_after:1"] * 5
    assert reports == [1, 2, 2, 2, 3]          # refused once, told, silent, recovered, told again
    assert "account 1" in fk.notify.call_args.args[0] and "GitLab 401" in fk.notify.call_args.args[0]
    refused, first, second = [c.kwargs["once"] for c in fk.notify.call_args_list]
    assert refused == first != second          # it may have arrived; the next report is a new message
    assert codes == [1, 1, 1, 0, 1]            # a failed run stays visible to the service manager
    assert "{'reviewed': 1, 'skipped_large': 0, 'failed': 1," in capsys.readouterr().out

@pytest.mark.parametrize("works, told", [
    (lambda minute: minute == 5, [0, 60]),               # one good run, then broken for good
    (lambda minute: minute % 10 == 5, [0, 60, 120])])    # comes and goes: at most one an hour
def test_account_that_fails_for_good_is_reported_after_an_earlier_report(tmp_path, monkeypatch, works, told):
    _env(tmp_path, monkeypatch)
    fk, sent = FakeFeishu(), {}
    monkeypatch.setattr("forgeguard.cli.Feishu", lambda cfg: fk)
    arrived = []
    def notify(text, at_gitlab_user=None, once=None):
        if minute - sent.get(once, -60) >= 60:           # Feishu drops a key it had within the hour
            sent[once] = minute
            arrived.append(minute)
    fk.notify = notify
    def tick(*args, **kwargs):
        if works(minute):
            return {"reviewed": 0, "skipped_large": 0, "failed": 0, "merged_unreviewed": 0}
        raise GitLabError(401, "/merge_requests")
    monkeypatch.setattr("forgeguard.review.run_review_tick", tick)
    for minute in range(0, 125, 5):
        now = datetime.fromisoformat("2026-08-07T12:00:00Z") + timedelta(minutes=minute)
        with patch("forgeguard.cli.datetime", clock(now.isoformat())):
            main(["review"])
    assert arrived == told
