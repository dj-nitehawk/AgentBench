---
name: agent-bench
description: Head-to-head benchmark of AI coding agents (harness + model + effort, e.g. Opus in Claude CLI vs Gemini in Antigravity/agy) on the user's own repository. Replays real fix commits with held-back tests as hidden acceptance tests, adds a planted-bug code review, measures correctness, speed, tokens and cost, runs blind cross-judging for code quality and writing, and compares against saved baselines. Use whenever the user wants to compare, benchmark, evaluate or choose between coding agents, models, CLIs, harnesses or effort levels of the same model on real work ("which is better for this repo", "is the new model worth switching to", "rerun the agent benchmark"), even if they don't say "benchmark".
---

# agent-bench

Compares coding agents on the user's real codebase so the answer to "which should I use?" rests on measured results instead of vibes. One script, `scripts/bench.py`, does the mechanical work; you make the judgment calls (task selection, prompts, verdict) and talk to the user.

```
B="python3 ~/.claude/skills/agent-bench/scripts/bench.py"
```

## Concepts

- **Arm**: one contestant, `harness:model[:effort]`, e.g. `claude:claude-opus-5-5:high` or `agy:gemini-4-neon-high`. Adapters for each harness live in `config/harnesses.json` (see "Adding a harness").
- **Any git repo works.** It needs fix commits that come with tests and a test command that runs headlessly. The suite name defaults to the repo directory name, so running the skill inside a new repo builds that repo's suite on first use.
- **Suite**: the task set for one repo, in `suites/<name>/` (`suite.json`, `tasks/<id>/`, `history/`). Reusing the same suite is what makes sessions comparable over time, so extend suites rather than rebuilding them.
- **Task kinds**: `fix` (a past fix commit replayed from its parent; the commit's own tests are held back and run afterwards as hidden acceptance tests) and `review` (a diff with planted defects plus a decoy, scored against an answer key).
- **Work dir**: one benchmark session, by default `<repo-parent>/agent-bench-runs/<suite>-<stamp>/`. If you run in a sandbox, it must be inside a writable mounted directory; pass `--workroot <dir>` to `plan` to put it elsewhere.

Suite format details: `references/suite-format.md`.

## Workflow

### 1. Pin down the request
Extract the arms from the user's words. Defaults when unstated: 1 run per task, each tool with its real-world setup (the user's own config, MCP servers and instructions; this answers "which should I use"), and one judge per distinct model among the arms. Ask only about choices that change the outcome and that you can't default sensibly. If **you** are one of the contestants (same model as an arm), say so up front, because you will also write the verdict. That's why objective metrics carry the verdict and judge scores are always shown per judge.

Arms can differ in any dimension: model, harness, or effort. Same-model comparisons answer questions like "is `high` worth it over `medium`?" (`claude:claude-opus-5-5:medium` vs `claude:claude-opus-5-5:high`) or "does the harness matter?" (`claude:claude-opus-5-5:high` vs `agy:claude-opus-5-5-high`). For agy, the effort is part of the model id (`agy:gemini-4-neon-medium` vs `agy:gemini-4-neon-high`). For these comparisons:
- Default judging uses one judge, the shared model at its highest effort among the arms. Nobody is "self" because every arm is the same model, and the judge can't tell which effort produced which solution. For an independent read, add `--judge` with a different model.
- The differences are usually smaller than run-to-run noise. Recommend `--runs 2` or `3` in the plan, and compare against the report's "run-to-run spread" row before calling a winner. The plan prints a reminder.
- The usual question is cost-effectiveness, so lead the verdict with "same correctness at X% of the time and cost" or "higher effort fixed task Y that lower effort missed", not with judge scores.

Then check the CLIs: `$B check --arm <spec> --arm <spec>`. A model missing from `agy models` usually means the user isn't signed in; ask them to run `! agy` (or the harness's login) themselves.

### 2. Get a suite
Look for `suites/<repo-name>/suite.json`.

- **Exists**: reuse it. If every task's fix date (`date`) is older than any contestant's training cutoff, the model may have seen the answers. Add 2-3 newer tasks (step below) and tell the user which tasks are possibly contaminated.
- **Missing**: build one automatically. Follow `references/task-selection.md`: mine candidates with `$B candidates`, choose 3-5 fix tasks plus 1 review task, write the prompts, then `$B materialize --suite <s>` and `$B verify --suite <s>`. Tasks that fail verification are marked `verified: false` and skipped; replace them if fewer than 3 remain. Task selection is automatic: don't ask the user to approve the shortlist, just report what you picked and why.

### 3. Estimate and get a go-ahead
```
$B plan --suite <s> --arm <spec> --arm <spec> [--runs N] [--judge <spec>] [--task <id> ...]
```
It prints the work dir and an estimate built from the suite's history (or rough defaults). Show the user the plan (arms, tasks, runs, judges), the estimated wall time and the known cost, plus which arms have unreported cost, and wait for an explicit go-ahead. Benchmarks spend real money on several accounts and take an hour or more, so this confirmation is never skipped, even if the user said "just do it" for building the suite.

### 4. Run
```
$B prepare --work <W>
$B run --work <W>          # run_in_background; you are notified when it exits
```
`prepare` makes shallow clones fetched by commit SHA (no remote, no future history), plus sibling repos (e.g. docs) next to each clone so relative paths like `../docs` work. `run` launches all arms of the same task at once so they share machine load, records wall time and parses each CLI's tokens and cost. It ends with a contamination check: the real repos must be unchanged and no agent log may reference their paths. Both runs and evaluation are resumable, so after an interruption rerun the same command.

While agents run, don't start builds or tests yourself: they would skew the timing.

### 5. Evaluate
```
$B evaluate --work <W>     # run_in_background
```
Snapshots each diff and final message, applies the hidden tests on top of the agent's work, then runs the task's hidden and regression commands. Read every `WARNING` it prints. In particular, "hidden test name occurs N times" means the agent picked the same test name as the real commit; resolve it by hand (keep one copy, rerun with `--force`), and never report it as a model failure without checking. A hidden-test failure that is a build error caused by a name clash is a harness problem, not a model failure.

### 6. Judge
```
$B judge --work <W>        # run_in_background
```
Builds one anonymized packet per task and run: solutions are shuffled into labels A/B/..., worktree paths are scrubbed, vendor and model names in final messages are redacted, and oversized diffs are truncated with a note (prompts are passed as CLI arguments, which are capped near 128 KB). Each judge runs in an empty directory so it can't peek at logs. Review packets include the answer key, and judges report which defects each review found and its false positives.

### 7. Report and verdict
```
$B report --work <W>
```
Writes `results.json`, `report.md` and `report.html` (a self-contained infographic of the key facts) in the work dir and saves a history entry in the suite (this feeds future estimates and baselines). Then:

1. Read `report.md`, the judge rationales and a sample of the diffs. Look for patterns the numbers hide, such as scope creep, skipped repo process (changelog, docs, knowledge files), progress chatter left in final messages, or tests that are thorough but bloated.
2. Replace the `## Verdict` placeholder in `report.md` with your verdict. Keep it short (a few sentences or bullets; `**bold**` and `` `code` `` render in the HTML), then run `$B html --work <W>` so `report.html` shows it.
3. Reply to the user with a short summary: the verdict first, then a compact table (correctness, review accuracy, time, tokens, cost, judge scores per judge), the main qualitative differences the judges agreed on, and the caveats (sample size, self-judging, modes that differed between harnesses, contamination). Link both reports as `file://` URLs with the absolute path (e.g. `file:///abs/work/report.html`), `report.html` first for a quick look.

Weighting: objective correctness first (hidden tests, regressions, review accuracy). If those tie, efficiency (time, tokens, cost) and the qualitative criteria **both judges agree on** decide. A judge favoring its own model is expected; don't let one judge's overall score decide anything.

### 8. Clean up
The clones take gigabytes. Ask whether to run `$B clean --work <W>`, which keeps logs, diffs, evaluation, judge output and the report.

Also ask whether to delete this session's history entry (the `saved history <path>` line printed by `report`). Mention that deleting it drops this run from future estimates and baselines. If the user says yes, delete only that file. Don't touch other history entries unless the user asks.

## Hard-won gotchas

- Never launch agents with permission-bypass flags (`--dangerously-skip-permissions`). The auto-mode classifier blocks them, and unattended agents need the safety net. Claude runs in `--permission-mode auto` and agy in `--mode accept-edits`, which still runs shell commands in print mode. agy's `--mode auto` isn't available on every account.
- Don't hand-apply patches outside the script. A plain `git apply` that "fails" in a noisy pipeline may actually have succeeded, and a second insertion creates duplicate tests that look like an agent copying the answer. `evaluate` detects duplicates by counting `hidden_ids`.
- Agents may edit sibling repos (docs). That's expected and counts toward repo process; the diffs include them.
- `bc` isn't installed everywhere. All timing is measured inside `bench.py`.
- Token accounting differs per CLI: Claude reports cache reads and creation separately and includes cost, while agy reports input, cache reads and output (thinking included) but no cost. Compare ratios, not exact numbers.
- Final messages from some harnesses include intermediate progress text. That's a real writing-quality difference, not a parsing bug.

## Adding a harness
Add an entry to `config/harnesses.json` with `run` and `judge` argv templates (`{prompt}`, `{model}`, `{effort}`; a nested list is an optional flag group dropped when its placeholder is empty) and a `parser`. If the CLI's output differs from the existing ones, add a `parse_<name>(path, stream)` function in `bench.py` returning the same keys as `parse_claude`, and register it in `PARSERS`. Smoke-test it with a trivial prompt in an empty temp dir before using it in a benchmark, and confirm it can edit files and run shell commands without prompting.
