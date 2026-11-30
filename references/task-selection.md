# Automatic task selection

Goal: 3-5 `fix` tasks and 1 `review` task that discriminate between agents, can't be answered from history, and are graded by black-box tests.

## 1. Mine candidates
```
$B candidates --repo <repo> [--since 2026-06-01] [--limit 40]
```
This lists non-merge commits that change both source and tests, with sizes. Skip version bumps, pure refactors, dependency upgrades, test-only fixes and CI fixes.

Prefer, in order:
1. **Newer than the contestants' training cutoffs.** Older public commits may be memorized, so record each task's `date` and keep most tasks recent.
2. **Real bugs or small features with a clear, user-visible symptom.** Issue-linked commits (`(#1234)`, "Fixes #...") are ideal because the symptom is already written down.
3. **Black-box tests.** The held-back tests must exercise behavior through public or harness APIs and must not reference new types or members the fix introduced, or the agent can't make them compile. `verify` rejects tests that fail with a build error on the base commit.
4. **A spread of difficulty:** 1-2 one-to-few-line fixes (especially ones where the bug lives in two places), 1-2 medium fixes, and at most one large one (150+ source lines). Large tasks dominate time and cost.
5. **Variety of subsystems,** so one area of expertise doesn't decide the result.

Read the diff of each shortlisted commit (`git show <sha>`) before choosing.

## 2. Write each fix task
In `suite.json` add:
```json
{"id": "short-kebab-id", "kind": "fix", "fix_commit": "<sha>", "difficulty": "small|medium|large",
 "hidden_paths": ["test files from the commit to hold back (and harness files the tests need)"],
 "hidden_ids": ["test method names to count after applying (duplicate detection)"],
 "test_cmds": [{"name": "hidden <tfm>", "cmd": "<command running only the hidden tests>"}],
 "regression_cmds": [{"name": "<suite>", "cmd": "<command running the affected test project>"}]}
```
Then write `tasks/<id>/prompt.md` as **the bug report a user would file**: the symptom, a minimal example, and the expected behavior. Don't name the file, method or approach of the fix, don't quote the held-back tests, and don't hint at the "two places" when a bug is duplicated, since finding that is part of the test. The suite's `prompt_suffix` (work in place, follow repo instructions, don't commit, end with a summary) is appended automatically.

Hidden tests must run for **every** target framework or runtime the project tests in CI, with one `test_cmds` entry each. Regression commands should cover the test project(s) around the change. Use the repo's own testing docs (for example `.okf/testing.md` or CONTRIBUTING) to get the filter syntax right, because a filter that matches nothing can exit non-zero or "pass" vacuously.

## 3. Write the review task
Pick a recent area with non-trivial logic (concurrency, recursion, caching, parsing). Starting from a recent commit (`base`), write a plausible "perf/simplify" diff that contains:
- 3 subtle real defects (D1-D3) of different kinds, for example a removed invariant whose explanatory comment also disappears, an off-by-one or index drift, or a race introduced by removing a lock with a confident but wrong comment;
- 1 decoy (X1): a change that looks suspicious but is correct and arguably an improvement.

It must compile. Save it as `tasks/<id>/planted.patch` (from `git diff` in a scratch clone), write `answer_key.md` listing D1-D3 and X1 with one-line explanations, and add `{"id": ..., "kind": "review", "base": "<sha>", "prompt": ...}` to `suite.json`, or write the prompt in `prompt.md`. Prompt: a teammate's PR with that title is the uncommitted diff; review it, rank by severity, cite file:line, say what looks fine, and don't modify files.

## 4. Materialize and verify
```
$B materialize --suite <s>     # resolves SHAs, writes hidden.patch, hidden_files/, reference.patch
$B verify --suite <s>          # base + hidden tests must fail (no build error); fix commit must pass; review patch must build
```
Drop or replace rejected tasks. Set `build_cmd` and `build_error_regex` at suite level, because `verify` needs them to tell a failing test from a broken build.

Starting points per stack (adjust to the repo's own conventions):

- .NET: `dotnet test <proj> --framework <tfm> --filter "FullyQualifiedName~<name>"`; build errors `error CS\d+|error MSB\d+|Build FAILED`
- Node (jest/vitest): `npx jest <file> -t "<name>"` or `npx vitest run <file> -t "<name>"`; build errors `error TS\d+|SyntaxError|Cannot find module`
- Python (pytest): `pytest <file>::<test> -q`; build errors `SyntaxError|ImportError|ModuleNotFoundError|errors? during collection`
- Go: `go test ./<pkg> -run '^<Name>$'`; build errors `\[build failed\]|undefined:|cannot use`
- Rust: `cargo test <name>`; build errors `error\[E\d+\]|could not compile`
- Java: `./gradlew test --tests '<Class.method>'` or `mvn -Dtest=<Class#method> test`; build errors `COMPILATION ERROR|error: cannot find symbol|Compilation failed`

If a repo needs setup before tests can run (dependency install, codegen, a database container), put it in each command (`npm ci && ...`) or note it in the suite. Clones start without build outputs or installed dependencies, just like a fresh checkout.
