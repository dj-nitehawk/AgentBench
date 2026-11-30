# Suite format

```
suites/<name>/
  suite.json
  tasks/<id>/prompt.md          # task text (fix: bug report; review: PR review request)
  tasks/<id>/hidden.patch       # fix: held-back tests from the fix commit (materialize)
  tasks/<id>/hidden_files/...   # fix: fix-commit versions of hidden_paths (fallback when the patch conflicts)
  tasks/<id>/reference.patch    # fix: the maintainer's fix minus hidden tests (judges' calibration)
  tasks/<id>/planted.patch      # review: diff with planted defects
  tasks/<id>/answer_key.md      # review: D1..Dn defects and X decoys
  history/<stamp>__<arms>.json  # one per benchmark session (objective + efficiency + judge overall)
```

## suite.json

| Key | Meaning |
|---|---|
| `name` | suite id (directory name) |
| `repo` | absolute path of the source repo (only read, never modified) |
| `siblings` | `[{"name", "path", "sha"?}]` repos cloned next to each task clone (e.g. docs). Without `sha`, the sibling's HEAD at prepare time is used |
| `rules_file` | repo instructions shown to judges (e.g. `AGENTS.md`) |
| `prompt_suffix` | appended to every fix prompt |
| `build_cmd` | used by `verify` to check review patches compile |
| `build_error_regex` | tells build failures apart from test failures |
| `clone_depth` | history depth given to agents (default 100) |
| `tasks` | list, see below |

Fix task keys: `id`, `kind: "fix"`, `fix_commit`, `base` and `date` (filled in by materialize), `difficulty`, `note`, `hidden_paths`, `hidden_ids`, `test_cmds`, `regression_cmds`, `verified` and `verified_at` (set by verify).
Review task keys: `id`, `kind: "review"`, `base`, `difficulty`, `note`, `verified`.

Commands in `test_cmds`/`regression_cmds` are `{"name", "cmd"}` and run through the shell from the clone root. Exit code 0 means pass.

## Work dir

```
plan.json estimate.json guard_before.json guard_report.json results.json report.md
runs/<arm>/<task>/r<k>/<repo-name>/   (+ sibling clones)
logs/<arm>__<task>__r<k>.{jsonl,err,meta.json}
diffs/  final/  eval/  judge/{<task>__r<k>.packet.md, mapping.json, <judge>__<task>__r<k>.{out,json}}
```
`judge/mapping.json` maps the anonymous labels back to arms.
