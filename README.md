# agent-bench

A [Claude Code](https://docs.claude.com/en/docs/claude-code) skill that benchmarks AI coding agents head to head on **your own repository**.

An agent here is any combination of harness, model and effort. Examples: Opus in the Claude CLI vs Gemini in the Antigravity CLI (`agy`), `high` vs `medium` effort of the same model, or the same model in two different harnesses. Results come from measurements on your own repo, so you can pick an agent based on data instead of impressions.

## What it measures

- **Correctness on real fixes.** Past fix commits from your repo are replayed from their parent commit. The tests that came with each fix are held back and run afterwards as hidden acceptance tests, together with regression commands.
- **Code review accuracy.** A diff with planted defects (plus a decoy that isn't a defect) is scored against an answer key, counting defects found and false positives.
- **Efficiency.** Wall time, tokens and cost, as reported by each CLI.
- **Quality.** Solutions are anonymized and shuffled, then cross-judged blind by one judge per model for code quality, scope, repo process (changelog, docs) and writing.
- **Trends over time.** Every session is saved to the suite's history, which feeds time and cost estimates and baselines for later runs.

## Sample report

Each session ends with a one-screen `report.html` infographic next to the full `report.md`. This one was rendered from randomly generated data:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/sample-report-dark.png">
  <img alt="Sample agent-bench infographic comparing two agents: verdict, per-agent scorecards, scoreboard, per-task results and judge criteria" src="docs/sample-report-light.png">
</picture>

## Requirements

- Claude Code (the skill is driven by Claude, which runs the script and writes the verdict).
- Python 3.9+ (the script uses only the standard library).
- `git`.
- The CLI of every harness you want to compare, installed and signed in. Adapters for `claude` and `agy` are included; see [Adding a harness](#adding-a-harness) for others.
- A target repo that has fix commits with tests and a test command that runs headlessly.

## Installation

Clone the repo into your Claude Code skills directory:

```bash
git clone https://github.com/dj-nitehawk/AgentBench.git ~/.claude/skills/agent-bench
```

For a single project instead of all projects, clone it into `<project>/.claude/skills/agent-bench`.

Restart Claude Code (or start a new session) and the skill shows up as `agent-bench`. To update later:

```bash
git -C ~/.claude/skills/agent-bench pull
```

Benchmark suites are written to `suites/` inside the skill directory. That folder is gitignored, so updating never touches your suites or their history.

## Usage

Open Claude Code inside the repository you want to benchmark on and ask in plain words, or invoke it directly with `/agent-bench`. For example:

```text
compare opus 5.5 in claude code against gemini 4 neon high in agy on this repo
```

```text
/agent-bench is high effort worth it over medium for claude-opus-5-5? 3 runs each
```

```text
rerun the agent benchmark with the new sonnet model
```

Claude then walks through these steps:

1. **Plan the arms.** Your request is turned into arms written as `harness:model[:effort]`, e.g. `claude:claude-opus-5-5:high` or `agy:gemini-4-neon-high`. The CLIs and models are checked.
2. **Build or reuse a suite.** On first use in a repo, Claude mines candidate fix commits, picks 3-5 fix tasks and 1 review task, writes the prompts and verifies that each task's hidden tests fail before the fix and pass after it. Later sessions reuse the suite so results stay comparable. Newer tasks are added if the existing ones predate a model's training cutoff.
3. **Estimate and confirm.** You get the plan with estimated wall time and cost. Nothing runs until you say go, because a benchmark can take an hour or more and spends money on every account involved.
4. **Run.** Each arm works in its own shallow clone, with no remote and no future history. All arms of a task run at the same time so they share machine load.
5. **Evaluate.** The hidden tests are applied on top of each agent's work and the hidden and regression commands are run.
6. **Judge.** Blind cross-judging with anonymized packets.
7. **Report.** A `report.md`, `results.json` and `report.html` are written to the work dir. The verdict leads with objective correctness, then efficiency, then the quality points the judges agreed on. `report.html` is a self-contained, one-screen infographic of the key facts (verdict, per-agent scorecards, scoreboard, per-task results and judge criteria) that works offline.
8. **Clean up.** Claude offers to delete the clones, which can take gigabytes. Logs, diffs, evaluation, judge output and the report are kept.

By default each session's work dir is `<repo-parent>/agent-bench-runs/<suite>-<timestamp>/`.

Agents run with each tool's real-world setup (your own config, MCP servers and instructions), since the question is usually "which should I use". They never run with permission-bypass flags: Claude uses `--permission-mode auto` and `agy` uses `--mode accept-edits`.

### Running the script directly

Claude normally drives the script for you, but every step can also be run by hand:

```bash
B="python3 ~/.claude/skills/agent-bench/scripts/bench.py"

$B check --arm claude:claude-opus-5-5:high --arm agy:gemini-4-neon-high
$B candidates --repo /path/to/repo --since 2026-06-01
$B materialize --suite <suite>
$B verify --suite <suite>
$B plan --suite <suite> --arm claude:claude-opus-5-5:high --arm agy:gemini-4-neon-high --runs 1
$B prepare --work <work-dir>
$B run --work <work-dir>
$B evaluate --work <work-dir>
$B judge --work <work-dir>
$B report --work <work-dir>
$B html --work <work-dir>     # re-render report.html after editing the verdict in report.md
$B clean --work <work-dir>
```

Run `$B <command> -h` for each command's options. `run` and `evaluate` can be resumed: after an interruption, rerun the same command. Suites need a `suite.json` with tasks and prompts, which Claude normally writes during step 2; the format is described in [references/suite-format.md](references/suite-format.md).

## Repository layout

```text
SKILL.md                    instructions Claude follows when the skill is invoked
scripts/bench.py            the benchmark runner (stdlib-only Python)
config/harnesses.json       adapters for each agent CLI
references/suite-format.md  suite and work-dir file formats
references/task-selection.md how fix and review tasks are chosen
docs/                       sample report screenshots used in this readme
suites/                     your benchmark suites (created on first use, gitignored)
```

## Adding a harness

Add an entry to [`config/harnesses.json`](config/harnesses.json) with:

- `run` and `judge` argv templates using the placeholders `{prompt}`, `{model}` and `{effort}`. A nested list is an optional flag group, dropped when its placeholder is empty.
- `parser`, the name of the output parser to use.
- `list_models` (optional), a command whose output must contain the model id.

If the CLI's output format differs from the existing ones, add a `parse_<name>(path, stream)` function to `scripts/bench.py` that returns the same keys as `parse_claude`, and register it in `PARSERS`. Smoke-test the harness with a trivial prompt in an empty temp directory first, and confirm it can edit files and run shell commands without prompting.

## Caveats

- Small samples are noisy. Differences between effort levels of the same model are often smaller than run-to-run spread, so use `--runs 2` or `3` for those comparisons.
- Judges tend to favor their own model, so judge scores are always shown per judge and never decide the verdict alone.
- Token accounting differs between CLIs (Claude reports cost, `agy` reports tokens only), so compare ratios rather than exact numbers.
- Tasks whose fix predates a model's training cutoff may be memorized. The skill flags these and prefers recent commits.

## License

[MIT](LICENSE)
