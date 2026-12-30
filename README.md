# forge-guard

Branch-protection enforcement and advisory AI merge-request review for
self-hosted **GitLab CE** — the free tier, where you get no required
approvals, no push rules, and no group-level protected branches.

Without those, nothing stops a direct push or a local merge from landing
straight in a production branch. forge-guard closes that gap with three
lanes, no always-on service — everything is a scheduled tick (systemd/launchd on
macOS; cron works the same way) against the GitLab API, plus one central CI
template.

- **Lane 1 — protect-sweep** (hourly). For each non-archived project selected
  by token membership and not excluded,
  ensures each configured branch is protected (no direct push, Developers+
  can merge, no force push), re-protects on drift, and diffs each branch tip
  against the last tick to classify force pushes and merges-without-MR.
  Every protection change, drift correction, and violation is reported to
  Feishu — never auto-reverted; reverting a shared branch is its own
  incident. It does not enable GitLab's pipeline-success merge requirement;
  the operator enables that after verifying lane 2 on a pilot project.
- **Lane 2 — quality gate** (mechanical, runs in GitLab CI, not on the
  operator machine). A central CI template (`ci-template/`), hosted in a
  shared `ci-tools` project and added to each project's `.gitlab-ci.yml`,
  hard-fails MR pipelines that add feature commits with no test-file
  changes. Combined with `only_allow_merge_if_pipeline_succeeds`, this is
  the only lane that actually blocks a merge, and it has no dependency on
  the operator machine. Escape hatch: a `Gate-Skip: <reason>` commit
  trailer makes the gate pass and prints a warning in its CI job log.
  Automatic Feishu alerts for this bypass are not implemented.
- **Lane 3 — AI review** (advisory, periodic tick — 5 minutes as
  deployed — on the operator
  machine). Polls open MRs targeting protected branches, runs a selectable
  CLI reviewer (`claude -p` by default, or `codex exec`) over the
  diff and MR description — in the default `files` mode also over the full
  content of each changed file at the MR head (a new file is complete in its
  diff) plus the project's own review
  rules (`.forgeguard.md`, falling back to `CLAUDE.md`, fetched from the
  repo at that SHA), so the reviewer sees whole files and per-project
  conventions, not just hunks — posts a single upserted review note (edited
  in place on re-review, never spammed) that names the commit it belongs to
  and links each finding to its line (or names the file, when the line is not clear),
  approves clean MRs at exactly that commit (a visible signal
  even though CE can't require it) and takes that back when a later version has
  issues or is too large to review, and posts a Feishu summary with the MR
  URL and head-commit URL. A skeptical second pass filters likely false
  positives before anything is posted, and findings that are true but that the
  author would not change the code for. It gets the whole diff again (above the
  size limit the files with a finding first), but full contents only of the
  files with a finding. An MR with more than ten changed
  files is reviewed in groups of up to ten related files (a controller, its
  service, its mapper and their tests stay together), four groups at a time. The
  second pass then judges all findings together, and the note keeps the ten
  most severe. This takes one reviewer call per group instead of one per MR, and
  there are at most twelve groups: above about 100 files they get larger instead.
  When a group or the second pass over all groups fails, it is tried once more
  before the review counts as failed. A failed review is tried again after 5
  minutes, 15 minutes, 1 hour and then every 4 hours, until it works or a new
  version comes. While no other review works either, the pause grows only to 30
  minutes, so nothing waits long after an outage of the reviewer. Answers that
  are already there are kept meanwhile, so only the missing ones are asked for
  again. In a large MR GitLab leaves out the diffs of many files; they are asked
  for once more as raw diffs. What still cannot be read, for example a file whose
  content is over the size limit as well, is named in the note.
  Fail-closed visibility: a failed
  review fires a Feishu alert once per MR head (a finished review that could
  not be posted is posted on the next tick, without another model call, also
  when the MR was merged meanwhile), and
  an oversized MR fires one alert per MR (subsequent pushes only refresh the MR note) telling
  the author how to opt into a full review by label, which needs no new push, and when GitLab
  truncates a large MR's diff (blank per-file diffs, `changes_count`
  "N+") no review is run at all — a review of a fragment reads like a
  verdict on the MR — only an alert and, if one exists, the stale review
  note rewritten to "not reviewed" — so a missing review is never
  mistaken for a clean one. An MR whose diff GitLab is still preparing is left
  for the next tick, and one without changed files is passed over in silence.
  MRs merged before the tick could review
  their final head are reviewed after the merge, up to five per run
  (CE cannot require approvals, so fast merges skip the advisory
  review): same note, no approval, and a Feishu message titled "Reviewed
  after merge". Where that is not possible — the diff is too large or
  truncated, can no longer be read, or the review failed — the author gets
  one merged-without-review message with the reason. The state file keeps
  apart, per MR version, what was reviewed, what is reviewed but still
  waiting to be posted, what failed and is tried again later, and what gets
  no review and why; no entry
  means nothing was done yet. The model subprocess runs with a
  credential-scrubbed environment (no `FORGEGUARD_*` or secret-shaped
  variables). Codex also runs without shell, multi-agent, web-search, or local
  image tools, so untrusted MR text cannot turn the reviewer into a host-file
  reader.

Notifications currently target [Feishu/Lark](https://www.larksuite.com/);
the notifier is a single small module (`forgeguard/feishu.py`) if you want
to adapt it to Slack or plain webhooks.

## Requirements

- Python 3.12+
- A GitLab personal access token with `api` scope and Maintainer access to
  the projects whose protection it manages. Sweep and brief discovery use
  `membership=true`: an admin PAT does **not** make this an instance-wide
  inventory. Reconcile the selected projects with your expected coverage.
  Extra tokens can be stacked via `FORGEGUARD_GITLAB_EXTRA_TOKENS`. Use accounts
  that only Forge Guard uses, never a person's: it takes back approvals given by
  any of them.
- A Feishu custom app (app ID + secret) with permission to post to a group
  chat.
- For lane 3: the selected reviewer CLI logged in (`claude` by default, or
  `codex` when `FORGEGUARD_REVIEW_PROVIDER=codex`).

Reviews after merge and merged-without-review notifications apply only to MRs whose
actual `merged_at` falls after the previous scan boundary. Comments or commit mentions
on old merged MRs advance discovery without generating a fresh merge alert.
Notifications include the merge date/time in UTC and, when it is known, the reason why
there is no review. When GitLab fails for a moment, the scan keeps its boundary and
tries again, for up to a day per MR. Missing or invalid merge dates are not treated as
new merges.

## Environment variables

Loaded from `~/.config/forge-guard/forge-guard.env`, sourced by the
launchd/cron wrappers before the CLI runs.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `FORGEGUARD_GITLAB_URL` | yes | — | GitLab base URL. Also the URL-rebase target — if your instance's configured hostname is unreachable (GitLab returns it in `web_url`), every URL surfaced anywhere is rebased to this host. |
| `FORGEGUARD_GITLAB_LINK_ORIGINS` | no | empty | Comma-separated legacy GitLab origins, e.g. `https://gitlab.internal.example,http://gitlab.internal.example`. Exact matching origins in published review notes, Feishu summaries and review failure messages are rewritten to `FORGEGUARD_GITLAB_URL`; other URLs stay unchanged. Origins cannot contain credentials, paths, queries or fragments. This changes future output, not existing notes or source material. |
| `FORGEGUARD_GITLAB_TOKEN` | yes | — | Primary PAT; sweep/brief selection is membership-based even for admins (see Requirements). |
| `FORGEGUARD_GITLAB_EXTRA_TOKENS` | no | — | Comma-separated extra Maintainer tokens for groups the primary token can't reach. Sweep and review run once per token; projects are deduped by id, review MR cursors are per-token, and per-MR SHA cursors prevent duplicate reviews across overlapping token views. When several of the bot accounts can see a merge request, the one that wrote the review note edits it, because GitLab lets only the author do so. |
| `FORGEGUARD_FEISHU_APP_ID` | yes | — | Feishu app ID for the tenant-access-token exchange. |
| `FORGEGUARD_FEISHU_APP_SECRET` | yes | — | Feishu app secret. |
| `FORGEGUARD_FEISHU_CHAT_ID` | yes | — | Chat ID of the notification group. |
| `FORGEGUARD_BRANCHES` | no | `main,master,prod,production,develop,dev,uat` | Comma-separated protected branch names. An entry containing `*`/`?` is a tail-anchored fnmatch glob (GitLab's wildcard convention), e.g. `*/uat` covers `adaa/uat`; plain entries always match exactly, so `dev` never catches `dev-tooling`. The list is global; only projects actually having a branch are affected. `release/*` is deliberately excluded by default — release flows often push there directly; release→main/prod merges still cross a protected branch. |
| `FORGEGUARD_REVIEW_BRANCHES` | no | *(empty)* | Extra branch names/globs the **review lane only** covers (e.g. `release/*,uat-*`) — MRs targeting them get AI reviews, but the branches are not protected and moves are not classified. |
| `FORGEGUARD_EXCLUDE` | no | *(empty)* | Comma-separated project-path denylist (archived/sandbox projects, or data repos written by automation that must keep direct push). |
| `FORGEGUARD_USERMAP` | no | `~/.config/forge-guard/usermap.json` | Path to the GitLab-username → Feishu-open_id JSON map used for @-mentions. |
| `FORGEGUARD_STATE` | no | `~/.local/share/forge-guard/state.json` | Path to the sweep/review state file (branch-tip SHAs, event cursors). |
| `FORGEGUARD_REVIEW_PROVIDER` | no | `claude` | CLI used for MR reviews and weekly brief generation: `claude` or `codex`. Completed Feishu review cards show the actual reviewer as `review by <model>`. |
| `FORGEGUARD_REVIEW_MODEL` | no | `gpt-5.6-sol` | Codex model for reviews and briefs; ignored when the provider is Claude. |
| `FORGEGUARD_CODEX_BIN` | no | discovered from `PATH` | Optional absolute path to the Codex CLI. Codex reviews run at high reasoning with ephemeral sessions, read-only sandboxing, ignored user config/rules, disabled local-read tools, and a structured verdict schema. |
| `FORGEGUARD_DIFF_CAP` | no | `300000` | Max diff size in bytes lane 3 will send to the reviewer in one prompt. Diffs that GitLab leaves out at first do not count when the size of an MR is checked; oversized MRs get a "too large for auto-review" note instead of a truncated, hallucination-prone review. |
| `FORGEGUARD_DIFF_CAP_FULL` | no | `1000000` | Hard cap for MRs carrying the full-review label (below). |
| `FORGEGUARD_FULL_REVIEW_LABEL` | no | `forge-guard:full-review` | GitLab label an author adds to an oversized MR to request a review anyway, up to `FORGEGUARD_DIFF_CAP_FULL`. |
| `FORGEGUARD_REVIEW_MODE` | no | `files` | Review context mode. `files`: the prompt carries, besides the diff, the full content of every changed file at the MR head SHA (not of a new file, whose diff already is the whole file) and the project's review-rules file (`.forgeguard.md` at the repo root, else `CLAUDE.md`; first 16 KB). `diff`: diff and MR description only (the pre-mode behavior). Context is advisory — any context fetch failure degrades that review to less context, never to no review. |
| `FORGEGUARD_CONTEXT_CAP` | no | `600000` | Byte budget in `files` mode for fetched file contents. The diff spends the same budget, so a large (labelled) diff leaves less room for file content and the total prompt stays bounded. Files over 100 KB each and files past the budget are listed as omitted in the prompt rather than silently dropped. The content of binary files is left out. |
| `FORGEGUARD_BRIEF_DIR` | no | `~/.local/share/forge-guard/briefs` | Where the brief sweep stores per-project auto-generated review briefs, and where `files`-mode reviews look for one to inject. |
| `FORGEGUARD_FOOTER` | no | `⚙️ auto-review is advisory` | Last line of every review card in Feishu. Set to your own wording (bilingual, a link to a policy page, …) or to an empty string to drop the line. |
| `FORGEGUARD_LIMIT_WARN` | no | `0.95` | Utilization of the Claude usage window (0–1) at which the review lane posts a one-time Feishu warning with the window's reset time. Set above 1 to disable. Codex does not currently expose equivalent utilization telemetry here. |
| `REQUESTS_CA_BUNDLE` | no | *(system default)* | Path to a private CA bundle if your GitLab sits behind one. |

## Per-project review rules (`.forgeguard.md`)

The built-in review instructions consider CSP style policy weaknesses when
the changed code and supplied context support a concrete security consequence.
They account for directive fallback and effective nonce/hash policies rather
than flagging every `unsafe-inline` token. A clean static review does not verify
deployed headers, browser behavior, or release readiness.

They also carry a short checklist of typical defects for each language that was
changed: Java, TypeScript and React, SQL and mapper XML, Python. The checklists are
adapted from [open-code-review](https://github.com/alibaba/open-code-review)
(Apache-2.0, see `NOTICE`).

In `files` mode the review prompt includes a rules file from the reviewed
repo itself: `.forgeguard.md` at the repo root, or `CLAUDE.md` if that's
absent. It is fetched at the MR's head SHA, so every review sees the version
current for that branch, and it changes the way everything else in the repo
changes — through an MR the team can see. Keep it short (only the first
16 KB is injected) and state things a reviewer can act on:

- **Technical watch-outs** — invariants a diff can silently break
  ("every route must go through the permission middleware", "schema
  changes require a paired migration").
- **Project context** — what the service does, which directories are
  generated code or vendored and should not draw review comments.
- **Conventions with a failure mode** — not style preferences; the review
  prompt discards those anyway.

The file is maintained by people, not appended to by the reviewer — rules
earn their place by being written down deliberately, and stale rules are
pruned the same way. Where nobody maintains such a file, the review does
not depend on one: the durable context is the changed files' own content,
which is fetched from the code at the head SHA and cannot drift from
reality. The prompt also instructs the reviewer that code outranks docs —
a rule contradicted by the visible code is never grounds for an issue on
its own.

## Auto-generated project briefs (`forgeguard brief`)

For fleets where nobody writes rules files, the brief sweep generates the
context instead. `forgeguard brief` walks every non-excluded project and,
where the brief is missing or the default branch has moved ≥30 commits
since it was generated, collects a bounded source sample using GitLab tree
and streaming raw-file requests pinned to the head SHA (no clone or archive, no credentials on disk),
runs the configured review provider over it with read-only tools, and stores
a review brief capped at 8,000 characters — what
the service does, layout, which directories are generated/vendored, and the
observable conventions a diff can silently break — under
`FORGEGUARD_BRIEF_DIR`.
The sample includes at most 160 files and 10 MiB total, with a 256 KiB
per-file cap and 240 tree/raw API requests. Breadth-first traversal collects
root files before deeper directories; known generated/vendor/cache paths,
binary files, oversized files, symlinks and submodules are omitted. Both the
provider prompt and saved brief state this partial coverage and its limits.
An empty usable sample fails generation and preserves the previous brief.
`files`-mode reviews inject a project's brief automatically whenever one
exists.

Briefs are a cache, not source: regenerated from scratch (never appended
to) so staleness cannot accumulate, bounded by the refresh threshold, and
kept out of every repo. Generation costs minutes per project, so one run
generates at most 20 briefs and the remainder converges on later runs —
schedule it weekly (`systemd/forgeguard-brief.*.example`). A failed
generation keeps the previous brief and is counted in the run summary.

## Setup runbook

Run the following from the root of a standalone clone of this repository
(the directory containing `forgeguard/` and `requirements.txt`). The schedules
use that checkout's virtualenv; there is no nested `forge-guard/` directory.

1. **Create the env file.** Use a private directory and permissions:
   ```sh
   mkdir -p ~/.config/forge-guard
   chmod 700 ~/.config/forge-guard
   touch ~/.config/forge-guard/forge-guard.env
   chmod 600 ~/.config/forge-guard/forge-guard.env
   ```
   In `~/.config/forge-guard/forge-guard.env`, set
   at minimum `FORGEGUARD_GITLAB_URL`, `FORGEGUARD_GITLAB_TOKEN`,
   `FORGEGUARD_FEISHU_APP_ID`, `FORGEGUARD_FEISHU_APP_SECRET`,
   `FORGEGUARD_FEISHU_CHAT_ID`, and `REQUESTS_CA_BUNDLE` if needed.
2. **Create the Feishu group and get its chat_id.** Create a notification
   group, add the bot to it, then capture the group's `chat_id` (via the
   Feishu API or bot logs) into `FORGEGUARD_FEISHU_CHAT_ID`.
3. **Build the usermap** — a flat `{"gitlab_username": "feishu_open_id"}`
   JSON object at the path `FORGEGUARD_USERMAP` points to. Lookups fall
   back to a normalized match (case, spaces, dots, hyphens ignored), so a
   git author name like `lin tianhua` still resolves the `lintianhua`
   entry. Members with no entry still get alerted, just without the
   `@`-mention; forge-guard flags each missing mapping once.
4. **Install dependencies.** The scheduled ticks run the checkout's
   virtualenv:
   ```sh
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
5. **Install the schedules** — systemd user timers on Linux, launchd on
   macOS (the shipped examples run `forgeguard.cli sweep` hourly and
   `forgeguard.cli review` every 15 minutes; the review interval is one
   line in the timer/plist — 5 minutes is fine on a dedicated box).

   **Linux (systemd):** copy each `.example` file from `systemd/` to
   `~/.config/systemd/user/`, stripping the `.example` suffix and
   substituting `__REPO__` for the absolute path to this checkout:
   ```sh
   mkdir -p ~/.config/systemd/user
   .venv/bin/python - <<'PY'
   from pathlib import Path
   root = str(Path.cwd())
   # Quote spaces and escape systemd's percent/dollar expansion.
   if any(c in root for c in "'\"\\\n\r"):
       raise SystemExit("Choose a checkout path without quotes, backslashes or newlines")
   for source in Path("systemd").glob("*.example"):
       target = Path.home() / ".config/systemd/user" / source.name.removesuffix(".example")
       target.write_text(source.read_text().replace("__REPO__", root.replace("%", "%%").replace("$", "$$")))
   PY
   systemctl --user daemon-reload
   systemctl --user enable --now forgeguard-review.timer forgeguard-sweep.timer
   loginctl enable-linger $USER   # keep timers running with no login session
   ```
   Tick output lands in the journal: `journalctl --user -u forgeguard-review`.

   **macOS (launchd):** copy each `.example` file from `launchd/` to
   `~/Library/LaunchAgents/`, stripping the `.example` suffix, substituting
   `__REPO__` for the absolute path to this checkout and `__HOME__` for
   your home directory:
   ```sh
   mkdir -p ~/Library/LaunchAgents ~/Library/Logs/ForgeGuard
   .venv/bin/python - <<'PY'
   from pathlib import Path
   import plistlib
   root = str(Path.cwd())
   if "'" in root:
       raise SystemExit("Choose a checkout path without single quotes")
   for source in Path("launchd").glob("*.example"):
       data = plistlib.loads(source.read_bytes())
       data["ProgramArguments"][-1] = data["ProgramArguments"][-1].replace("__REPO__", root)
       for key in ("StandardOutPath", "StandardErrorPath"):
           data[key] = data[key].replace("__HOME__", str(Path.home()))
       target = Path.home() / "Library/LaunchAgents" / source.name.removesuffix(".example")
       target.write_bytes(plistlib.dumps(data))
   PY
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.forgeguard.sweep.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.forgeguard.review.plist
   ```
6. **Verify the first completed runs** (journal on Linux,
   `~/Library/Logs/ForgeGuard/` on macOS): reconcile sweep project count and
   zero errors against your expected membership; verify protection on a pilot
   branch; verify a pilot MR review and its Feishu message. A completed tick
   can exit 0 with nonzero `errors`/`failed` counts: inspect the summary, not
   only the service state. Authenticate the reviewer CLI as the same OS user
   that runs the schedule. Optional briefs require separately enabling
   `forgeguard-brief.timer` on Linux or providing your own macOS schedule.

## Rollout order

The lanes go live in this order, not all at once:

1. **Feishu group + alert wiring**, required by the scheduled CLI commands.
2. **Protect-sweep**, for immediate protection on the selected member projects.
3. **AI review lane.**
4. **Quality-gate CI include — last**, announced to the team first because
   it changes merge behavior. Follow the [manual pilot runbook](docs/quality-gate-setup.md)
   to publish the versioned checker package, pin the include and checker digest,
   configure access, and prove failing/passing MR pipelines before enabling
   GitLab's pipeline-success merge requirement. `inject-gate` is not implemented
   and returns an error; it performs no dry run or fleet rollout.

## Public engine and deployment responsibilities

This repository contains the reusable engine, schedule templates and gate
runbook. Another company can deploy it without any private overlay. Supply your
own tokens, Feishu app/group/user map, branch/project policy, review rules,
reviewer login, and trusted network/CA configuration.

Your deployment owns uptime monitoring, summary/freshness checks, backups of
`FORGEGUARD_STATE`, upgrades/rollback, network recovery and restart policy.
Host recovery or VPN agents are supplied separately. The sweep and
review share one state file and take turns on it, manual runs included: each holds
a lock on `<state file>.lock` while it runs, and the other waits. Back up state only
while no job runs, and restore it before resuming schedules; deleting state loses
cursors/deduplication.

## Limitations

- **Hourly detection latency.** The protect-sweep only runs once an hour,
  so a force push or merge-without-MR can sit undetected (though not
  un-preventable — protection itself is enforced continuously by GitLab)
  for up to an hour before it's classified and alerted.
- **GitLab CE means approvals can't be required.** The AI review lane
  approves clean MRs as a visible signal, but CE has no required-approval
  rule to hook it to — it's advisory, never a merge gate. Only the
  mechanical quality gate (lane 2) actually blocks a merge.
- **Operator machine offline pauses lanes 1 and 3, not enforcement.**
  Protect-sweep and AI review both run on the operator machine; when it
  can't reach GitLab, both lanes simply skip their tick and catch up from
  cursors next time. Branch protection already applied and the CI quality
  gate keep enforcing on the GitLab side regardless — nothing new gets
  protected until the next successful sweep, but existing protection never
  lapses.
- **Reviewer usage limits pause the review lane, not the rest.** When the
  selected CLI reports a usage limit, the tick stops at the first rejected
  review, holds its cursor, and reports the reset time when the provider
  supplies one. Claude also exposes rolling-window utilization, so Forge Guard
  can warn before that window fills through `FORGEGUARD_LIMIT_WARN`. Later
  ticks retry quietly until the limit resets, then review the backlog in order.
  Sweep and quality gate don't use the review provider and keep running.
- **Violations are reported, never reverted.** A force push or a merge
  without an MR gets an alert with the pusher, branch, and commit URL — it
  is never rolled back automatically. Reverting a shared branch is its own
  incident with its own blast radius.
- **`Gate-Skip: <reason>` bypasses this quality gate.** The warning is in
  the CI job log only; there is no automatic Feishu bypass audit. Decide who
  may use this convention and how your team reviews and retains those logs.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
```

## License

Apache-2.0
