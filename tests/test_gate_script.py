import importlib.util, os, pathlib, subprocess, sys
import pytest

spec = importlib.util.spec_from_file_location(
    "check_mr", pathlib.Path(__file__).parent.parent / "ci-template" / "check_mr.py")
check_mr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_mr)

@pytest.fixture(autouse=True)
def _own_repository(monkeypatch):
    # With the GIT_DIR of a surrounding call, git would work in that repository instead.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)

def test_feature_without_tests_fails():
    assert check_mr.classify(["src/api.py", "src/db.py", "src/models.py"],
                             ["feat: add billing"]) == "fail-needs-tests"

def test_feature_with_tests_passes():
    assert check_mr.classify(["src/api.py", "tests/test_api.py"],
                             ["feat: add billing"]) == "pass"

def test_non_feature_small_change_passes():
    assert check_mr.classify(["README.md"], ["docs: typo"]) == "pass"

def test_gate_skip_trailer_skips():
    assert check_mr.classify(["src/api.py"] * 5,
                             ["hotfix\n\nGate-Skip: prod incident"]) == "skip"

def test_bypass_output_does_not_claim_unimplemented_audit(monkeypatch, capsys):
    from types import SimpleNamespace
    monkeypatch.setattr(check_mr, "_base", lambda ref: "abc")
    monkeypatch.setattr(check_mr.sys, "argv", ["check_mr.py"])
    outputs = iter(["src/api.py", "feat: bypass\n\nGate-Skip: incident\x00"])
    monkeypatch.setattr(check_mr.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(stdout=next(outputs)))
    assert check_mr.main() == 0
    output = capsys.readouterr().out
    assert "audited" not in output
    assert "CI job log only" in output

def test_three_source_files_is_feature_even_without_feat_prefix():
    assert check_mr.classify(["a.py", "b.py", "c.py"], ["update stuff"]) == "fail-needs-tests"

def test_base_accepts_raw_sha(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "a"], check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "b"], check=True)
    assert check_mr._base(sha) == sha

def test_surrounding_repository_stays_untouched(tmp_path):
    # Git hooks and "git rebase --exec" pass on the GIT_DIR of the repository they work in.
    real = tmp_path / "real"
    subprocess.run(["git", "init", "-q", str(real)], check=True)
    def files():
        return {p: p.read_bytes() for p in real.rglob("*") if p.is_file()}
    before = files()
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    f"{__file__}::test_base_accepts_raw_sha"], check=True, stdout=subprocess.DEVNULL,
                   env={**os.environ, "GIT_DIR": str(real / ".git")})
    assert files() == before
