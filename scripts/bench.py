#!/usr/bin/env python3
"""agent-bench: head-to-head benchmarks of coding-agent harness + model combos on a repo's own history.

Subcommands (run `bench.py <cmd> -h` for options):
  check       verify harness CLIs exist and models are listed
  candidates  list fix commits that touch both source and tests (task mining)
  materialize build hidden-test patches/files for suite tasks from their fix commits
  verify      control-check tasks: hidden tests must fail on base (not a build error) and pass on the fix
  plan        create a work dir for a benchmark and print the time/cost estimate
  prepare     create isolated clones for every arm x task x run
  run         run all agents (arms of the same task+run run concurrently)
  evaluate    snapshot diffs, apply hidden tests, run hidden + regression commands
  judge       blind cross-judging with anonymized packets
  report      aggregate results, write report.md/results.json, save suite history
  clean       delete clones (keeps logs, diffs and results)

Stdlib only. All paths are absolute. The source repos are never modified.
"""
import argparse, concurrent.futures as cf, datetime as dt, hashlib, json, os, random, re, shutil, subprocess, sys, time
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
HARNESSES = json.loads((SKILL / "config" / "harnesses.json").read_text())
SUITES = SKILL / "suites"
VENDOR_WORDS = r"\b(claude|anthropic|opus|sonnet|haiku|fable|gemini|google|antigravity|agy|openai|gpt-?\d*|codex|o\d-mini|grok|mistral|llama|deepseek|qwen)\b"
MAX_PACKET = 120_000  # Linux caps one argv string at 128 KiB; agy only accepts the prompt as an argument
UPLOAD_PACK = "git -c uploadpack.allowAnySHA1InWant=true upload-pack"


# ---------------------------------------------------------------- helpers
def sh(cmd, cwd=None, check=True, timeout=None, shell=False):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, shell=shell)
    if check and r.returncode != 0:
        raise SystemExit(f"command failed ({r.returncode}): {cmd}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r

def git(repo, *args, check=True):
    return sh(["git", "-C", str(repo), *args], check=check)

def jload(p, default=None):
    p = Path(p)
    return json.loads(p.read_text()) if p.exists() else default

def jsave(p, obj):
    p = Path(p); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False))

def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")

def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)

def parse_arm(spec):
    """harness:model[:effort] -> dict"""
    parts = spec.split(":")
    if len(parts) < 2 or parts[0] not in HARNESSES:
        raise SystemExit(f"bad arm '{spec}'. Use harness:model[:effort], harness one of {list(k for k in HARNESSES if not k.startswith('_'))}")
    h, m, e = parts[0], parts[1], (parts[2] if len(parts) > 2 else "")
    aid = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{h}--{m}" + (f"--{e}" if e else ""))
    label = f"{m}" + (f" ({e})" if e else "") + f" via {h}"
    return {"id": aid, "harness": h, "model": m, "effort": e, "label": label, "spec": spec}

def render(template, **kw):
    out = []
    for tok in template:
        if isinstance(tok, list):
            vals = [t.format(**kw) for t in tok]
            if all(kw.get(k) for t in tok for k in re.findall(r"{(\w+)}", t)):
                out += vals
        else:
            out.append(tok.format(**kw) if re.search(r"{\w+}", tok) else tok)
    return out

def suite_dir(name):
    return SUITES / name

def load_suite(name):
    s = jload(suite_dir(name) / "suite.json")
    if not s:
        raise SystemExit(f"suite '{name}' not found at {suite_dir(name)}")
    return s

def task_dir(suite, tid):
    return suite_dir(suite) / "tasks" / tid

def clone_at(repo, sha, dest, depth=100):
    """Shallow clone of exactly the history up to sha. No remote, no other refs, so agents can't see the future."""
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    git(dest, "init", "-q")
    git(dest, "fetch", "-q", f"--depth={depth}", "--upload-pack", UPLOAD_PACK, f"file://{repo}", sha)
    git(dest, "checkout", "-q", "-b", "main", "FETCH_HEAD")
    git(dest, "config", "user.email", "bench@localhost"); git(dest, "config", "user.name", "bench")


# ---------------------------------------------------------------- parsers
def _lines(p):
    out = []
    for l in Path(p).read_text(errors="replace").splitlines():
        l = l.strip()
        if l.startswith("{"):
            try: out.append(json.loads(l))
            except json.JSONDecodeError: pass
    return out

def parse_claude(path, stream=True):
    objs = _lines(path) if stream else [json.loads(Path(path).read_text())] if Path(path).read_text().strip().startswith("{") else []
    res = [o for o in objs if o.get("type") == "result"]
    if not res:
        return {"ok": False, "final_text": "", "error": "no result event"}
    r = res[-1]; u = r.get("usage", {})
    tools = sum(1 for o in objs if o.get("type") == "assistant" for c in o["message"].get("content", []) if c.get("type") == "tool_use")
    fresh = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
    cached = u.get("cache_read_input_tokens", 0)
    return {"ok": not r.get("is_error"), "final_text": r.get("result") or "", "agent_duration_s": r.get("duration_ms", 0) / 1000,
            "input_tokens": fresh + cached, "input_fresh": fresh, "input_cached": cached, "output_tokens": u.get("output_tokens", 0),
            "cost_usd": r.get("total_cost_usd"), "tool_calls": tools, "turns": r.get("num_turns")}

def parse_agy(path, stream=True):
    if stream:
        objs = _lines(path)
        res = [o["result"] for o in objs if o.get("event") == "result"]
        steps = {}
        for o in objs:
            su = o.get("step_update")
            if su: steps[su.get("step_index")] = su.get("step_type")
        tools = sum(1 for v in steps.values() if v == "tool")
    else:
        txt = Path(path).read_text()
        res = [json.loads(txt)] if txt.strip().startswith("{") else []
        tools = None
    if not res:
        return {"ok": False, "final_text": "", "error": "no result event"}
    r = res[-1]; u = r.get("usage", {})
    fresh, cached = u.get("input_tokens", 0), u.get("cache_read_tokens", 0)
    return {"ok": r.get("status") == "SUCCESS", "final_text": r.get("response") or "", "agent_duration_s": r.get("duration_seconds"),
            "input_tokens": fresh + cached, "input_fresh": fresh, "input_cached": cached, "output_tokens": u.get("output_tokens", 0),
            "thinking_tokens": u.get("thinking_tokens"), "cost_usd": None, "tool_calls": tools, "turns": r.get("num_turns"),
            "error": r.get("error")}

PARSERS = {"claude": parse_claude, "agy": parse_agy}


# ---------------------------------------------------------------- check / candidates
def cmd_check(a):
    ok = True
    for spec in a.arm + (a.judge or []):
        arm = parse_arm(spec); h = HARNESSES[arm["harness"]]
        exe = h["run"][0]
        if not shutil.which(exe):
            print(f"MISSING  {exe} (arm {spec})"); ok = False; continue
        if h.get("list_models"):
            r = sh(h["list_models"], check=False, timeout=120)
            out = r.stdout + r.stderr
            if arm["model"] not in out:
                print(f"PROBLEM  {spec}: model not listed by `{' '.join(h['list_models'])}` (signed in?)\n{out[-600:]}"); ok = False; continue
        print(f"OK       {spec}")
    sys.exit(0 if ok else 1)

CODE_EXT = r"\.(cs|fs|vb|ts|tsx|js|jsx|mjs|py|go|rs|java|kt|scala|cpp|cc|c|h|hpp|swift|rb|php|ex|exs|dart|lua)$"
TEST_RX = r"(^|/)(tests?|specs?|__tests__|testing|test-?harness|fixtures?)/|(^|/)Tests?/|[._-](test|tests|spec)\.[a-z]+$|Tests?\.[a-z]+$|_test\.go$"

def cmd_candidates(a):
    repo = Path(a.repo).resolve()
    fmt = "%H%x1f%ad%x1f%s%x1f%b%x1e"
    args = ["log", "--no-merges", f"--max-count={a.scan}", "--date=short", f"--format={fmt}"]
    if a.since: args.append(f"--since={a.since}")
    raw = git(repo, *args).stdout
    out = []
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec: continue
        sha, date, subj, body = (rec.split("\x1f") + ["", "", "", ""])[:4]
        ns = git(repo, "show", "--numstat", "--format=", sha).stdout.splitlines()
        src, tests, other = [], [], []
        for l in ns:
            p = l.split("\t")
            if len(p) != 3 or p[0] == "-": continue
            n = int(p[0]) + int(p[1]); f = p[2]
            (tests if re.search(TEST_RX, f, re.I) else src if re.search(CODE_EXT, f) else other).append((f, n))
        sl, tl = sum(n for _, n in src), sum(n for _, n in tests)
        if not tests or not src or sl > a.max_src_lines or tl > a.max_test_lines or re.search(r"\b(bump|release|merge|upgrade dependencies)\b", subj, re.I):
            continue
        out.append({"sha": sha[:12], "date": date, "subject": subj, "body": body.strip()[:400], "src_lines": sl, "test_lines": tl,
                    "src": [f for f, _ in src], "tests": [f for f, _ in tests], "other": [f for f, _ in other]})
        if len(out) >= a.limit: break
    print(json.dumps(out, indent=1, ensure_ascii=False))


# ---------------------------------------------------------------- suite materialize / verify
def cmd_materialize(a):
    s = load_suite(a.suite); repo = Path(s["repo"])
    for t in s["tasks"]:
        if a.task and t["id"] not in a.task: continue
        td = task_dir(a.suite, t["id"]); td.mkdir(parents=True, exist_ok=True)
        if t["kind"] == "fix":
            fix = git(repo, "rev-parse", t["fix_commit"]).stdout.strip()
            t["fix_commit"] = fix
            t["base"] = git(repo, "rev-parse", f"{fix}^").stdout.strip()
            t.setdefault("date", git(repo, "show", "-s", "--format=%ad", "--date=short", fix).stdout.strip())
            (td / "hidden.patch").write_text(git(repo, "show", "--format=", "--binary", fix, "--", *t["hidden_paths"]).stdout)
            (td / "reference.patch").write_text(git(repo, "show", "--format=", fix, "--", ".", *[f":(exclude){p}" for p in t["hidden_paths"]]).stdout)
            hf = td / "hidden_files"
            if hf.exists(): shutil.rmtree(hf)
            for p in t["hidden_paths"]:
                r = git(repo, "show", f"{fix}:{p}", check=False)
                if r.returncode == 0:
                    (hf / p).parent.mkdir(parents=True, exist_ok=True); (hf / p).write_text(r.stdout)
            log(f"materialized {t['id']} base={t['base'][:10]} fix={fix[:10]}")
        else:
            t["base"] = git(repo, "rev-parse", t["base"]).stdout.strip()
            for f in ("planted.patch", "answer_key.md"):
                if not (td / f).exists(): raise SystemExit(f"{t['id']}: missing {td / f}")
            log(f"review task {t['id']} base={t['base'][:10]}")
    jsave(suite_dir(a.suite) / "suite.json", s)

def run_cmds(cmds, cwd, build_rx, timeout):
    res = []
    for c in cmds:
        t0 = time.monotonic()
        try:
            r = sh(c["cmd"], cwd=cwd, check=False, timeout=timeout, shell=True); out = r.stdout + r.stderr; rc = r.returncode
        except subprocess.TimeoutExpired:
            out, rc = "TIMEOUT", -9
        res.append({"name": c["name"], "rc": rc, "passed": rc == 0, "build_error": bool(build_rx and re.search(build_rx, out)),
                    "seconds": round(time.monotonic() - t0, 1), "tail": "\n".join(out.splitlines()[-25:])})
    return res

def cmd_verify(a):
    s = load_suite(a.suite); repo = Path(s["repo"]); vroot = Path(a.workroot or default_workroot(s)) / "_verify"
    for t in s["tasks"]:
        if a.task and t["id"] not in a.task: continue
        td = task_dir(a.suite, t["id"]); d = vroot / t["id"] / repo.name
        if t["kind"] == "review":
            clone_at(repo, t["base"], d, depth=5)
            git(d, "apply", str(td / "planted.patch"))
            ok, why = True, "planted patch applies"
            if s.get("build_cmd"):
                b = run_cmds([{"name": "build", "cmd": s["build_cmd"]}], d, s.get("build_error_regex"), a.timeout)[0]
                ok, why = b["passed"], "planted patch builds" if b["passed"] else "planted patch does not build:\n" + b["tail"]
        else:
            clone_at(repo, t["base"], d, depth=5)
            git(d, "apply", str(td / "hidden.patch"))
            before = run_cmds(t["test_cmds"], d, s.get("build_error_regex"), a.timeout)
            git(d, "fetch", "-q", "--depth=1", "--upload-pack", UPLOAD_PACK, f"file://{repo}", t["fix_commit"])
            git(d, "checkout", "-q", "-f", "FETCH_HEAD")
            after = run_cmds(t["test_cmds"], d, s.get("build_error_regex"), a.timeout)
            fails = all(not r["passed"] and not r["build_error"] for r in before)
            passes = all(r["passed"] for r in after)
            ok = fails and passes
            why = ("ok" if ok else "") + ("" if fails else " hidden tests do not fail cleanly on base (passing or build error)") + ("" if passes else " hidden tests do not pass on the fix commit")
            if not ok:
                why += "\n" + "\n".join(f"[base {r['name']}] rc={r['rc']} build_error={r['build_error']}\n{r['tail']}" for r in before)
                why += "\n" + "\n".join(f"[fix {r['name']}] rc={r['rc']}\n{r['tail']}" for r in after if not r["passed"])
        t["verified"] = ok; t["verified_at"] = now()
        log(f"{t['id']}: {'VERIFIED' if ok else 'REJECTED'} {why.strip()[:3000]}")
        shutil.rmtree(d.parent, ignore_errors=True)
    jsave(suite_dir(a.suite) / "suite.json", s)


# ---------------------------------------------------------------- plan / estimate
def default_workroot(s):
    return str(Path(s["repo"]).parent / "agent-bench-runs")

def history(suite):
    h = []
    for p in sorted((suite_dir(suite) / "history").glob("*.json")):
        h.append(jload(p))
    return h

def estimate(s, arms, tasks, runs, judges):
    hist = history(s["name"])
    def stat(arm_id, tid, key):
        vals = [r[key] for e in hist for r in e.get("runs", []) if r["arm"] == arm_id and r["task"] == tid and r.get(key) is not None]
        return sum(vals) / len(vals) if vals else None
    rows, wall_total, cost_total, unknown_cost = [], 0.0, 0.0, set()
    for t in tasks:
        per = {}
        for arm in arms:
            w = stat(arm["id"], t["id"], "wall_s"); c = stat(arm["id"], t["id"], "cost_usd")
            per[arm["id"]] = (w, c)
            if c is None: unknown_cost.add(arm["label"] + (" (no history yet)" if HARNESSES[arm["harness"]]["parser"] == "claude" else " (CLI reports no cost)"))
            else: cost_total += c * runs
        known = [w for w, _ in per.values() if w]
        w_task = max(known) if known else (360 if t["kind"] == "fix" else 180)
        wall_total += w_task * runs
        rows.append((t["id"], t["kind"], {k: v for k, v in per.items()}, w_task))
    eval_s = sum(240 for t in tasks if t["kind"] == "fix") * runs * len(arms)
    judge_s = 300 * runs  # packets for one run are judged in parallel per task
    judge_cost = 0.0
    for j in judges:
        if j["harness"] == "claude":
            judge_cost += 0.35 * len(tasks) * runs
    return {"rows": rows, "agent_wall_s": wall_total, "eval_s": eval_s, "judge_s": judge_s * len(tasks),
            "known_cost_usd": round(cost_total + judge_cost, 2), "unknown_cost_arms": sorted(unknown_cost), "from_history": bool(hist)}

def cmd_plan(a):
    s = load_suite(a.suite)
    arms = [parse_arm(x) for x in a.arm]
    if len({x["id"] for x in arms}) != len(arms):
        raise SystemExit("two arms are identical; vary the harness, model or effort")
    if len({base_model(x) for x in arms}) == 1 and a.runs < 2:
        print("note: all arms use the same model; effort/harness differences are often smaller than run-to-run noise, consider --runs 2 or 3")
    judges = [parse_arm(x) for x in (a.judge or [])] or default_judges(arms)
    tasks = [t for t in s["tasks"] if t.get("verified") and (not a.task or t["id"] in a.task)]
    if not tasks: raise SystemExit("no verified tasks selected (run materialize + verify first)")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    work = Path(a.work or Path(a.workroot or default_workroot(s)) / f"{s['name']}-{stamp}")
    plan = {"suite": s["name"], "created": now(), "arms": arms, "judges": judges, "runs": a.runs, "tasks": [t["id"] for t in tasks],
            "seed": a.seed if a.seed is not None else random.randint(1, 10**9), "timeout_s": a.timeout, "parallel": a.parallel}
    jsave(work / "plan.json", plan)
    e = estimate(s, arms, tasks, a.runs, judges)
    print(f"work dir: {work}\narms: " + ", ".join(x["label"] for x in arms) + "\njudges: " + ", ".join(x["label"] for x in judges))
    print(f"tasks: {len(tasks)} x runs: {a.runs} x arms: {len(arms)} = {len(tasks) * a.runs * len(arms)} agent runs")
    for tid, kind, per, w in e["rows"]:
        cells = "; ".join(f"{k}: " + (f"{v[0] / 60:.1f} min" if v[0] else "?") + (f", ${v[1]:.2f}" if v[1] is not None else "") for k, v in per.items())
        print(f"  {tid} ({kind}): {cells}")
    tot = e["agent_wall_s"] / max(1, a.parallel) + e["eval_s"] + e["judge_s"]
    print(f"estimated wall time: ~{tot / 60:.0f} min (agents {e['agent_wall_s'] / 60:.0f}, evaluation {e['eval_s'] / 60:.0f}, judging {e['judge_s'] / 60:.0f})"
          + ("" if e["from_history"] else "  [no history: rough defaults]"))
    print(f"estimated known cost: ~${e['known_cost_usd']:.2f}" + (f" + unknown cost for: {', '.join(e['unknown_cost_arms'])}" if e["unknown_cost_arms"] else ""))
    jsave(work / "estimate.json", e)

EFFORT_ORDER = ["", "minimal", "low", "medium", "high", "xhigh", "max"]

def effort_rank(arm):
    e = arm["effort"] or next((x for x in reversed(EFFORT_ORDER) if x and arm["model"].endswith("-" + x)), "")
    return EFFORT_ORDER.index(e) if e in EFFORT_ORDER else 0

def base_model(arm):
    """Model id without an effort suffix (agy encodes effort in the id, e.g. gemini-4-neon-high)."""
    m = arm["model"]
    for e in EFFORT_ORDER[1:]:
        if m.endswith("-" + e): return m[: -len(e) - 1]
    return m

def default_judges(arms):
    """One judge per distinct model, at the highest effort any arm uses for it (an effort or harness
    comparison of a single model therefore gets one judge: that model at its strongest setting)."""
    best = {}
    for a in arms:
        if base_model(a) not in best or effort_rank(a) > effort_rank(best[base_model(a)]):
            best[base_model(a)] = a
    return list(best.values())

def is_self(judge, arm, arms):
    # Only meaningful when arms use different models; in an effort or harness comparison of one model, every arm would be "self".
    return base_model(judge) == base_model(arm) and len({base_model(a) for a in arms}) > 1


# ---------------------------------------------------------------- prepare / run
def load_plan(work):
    p = jload(Path(work) / "plan.json")
    if not p: raise SystemExit(f"no plan.json in {work}")
    return p, load_suite(p["suite"])

def run_key(arm, tid, k):
    return f"{arm['id']}__{tid}__r{k}"

def run_root(work, arm, tid, k):
    return Path(work) / "runs" / arm["id"] / tid / f"r{k}"

def guard_state(s):
    st = {}
    for p in [s["repo"]] + [x["path"] for x in s.get("siblings", [])]:
        head = git(p, "rev-parse", "HEAD", check=False).stdout.strip()
        status = git(p, "status", "--porcelain", check=False).stdout
        st[p] = {"head": head, "status_sha": hashlib.sha1(status.encode()).hexdigest()}
    return st

def cmd_prepare(a):
    plan, s = load_plan(a.work); work = Path(a.work); repo = Path(s["repo"])
    tasks = {t["id"]: t for t in s["tasks"]}
    jsave(work / "guard_before.json", guard_state(s))
    jobs = []
    for tid in plan["tasks"]:
        t = tasks[tid]
        for k in range(1, plan["runs"] + 1):
            for arm in plan["arms"]:
                jobs.append((arm, t, k))
    def prep(job):
        arm, t, k = job
        root = run_root(work, arm, t["id"], k); d = root / repo.name
        if (root / ".prepared").exists() and not a.force: return
        clone_at(repo, t["base"], d, depth=s.get("clone_depth", 100))
        if t["kind"] == "review":
            git(d, "apply", str(task_dir(s["name"], t["id"]) / "planted.patch"))
        for sib in s.get("siblings", []):
            sha = sib.get("sha") or git(sib["path"], "rev-parse", "HEAD").stdout.strip()
            clone_at(sib["path"], sha, root / sib["name"], depth=1)
        (root / ".prepared").write_text(now())
    with cf.ThreadPoolExecutor(4) as ex:
        list(ex.map(prep, jobs))
    log(f"prepared {len(jobs)} isolated clones under {work / 'runs'}")

def task_prompt(s, t):
    p = Path(task_dir(s["name"], t["id"]) / "prompt.md").read_text().strip() if (task_dir(s["name"], t["id"]) / "prompt.md").exists() else t["prompt"].strip()
    if t["kind"] == "fix" and s.get("prompt_suffix"):
        p += "\n\n" + s["prompt_suffix"].strip()
    return p

def run_one(work, s, plan, arm, t, k):
    key = run_key(arm, t["id"], k); logs = Path(work) / "logs"; logs.mkdir(parents=True, exist_ok=True)
    meta_p = logs / f"{key}.meta.json"
    if jload(meta_p, {}).get("rc") == 0: return jload(meta_p)
    cwd = run_root(work, arm, t["id"], k) / Path(s["repo"]).name
    cmd = render(HARNESSES[arm["harness"]]["run"], prompt=task_prompt(s, t), model=arm["model"], effort=arm["effort"])
    t0 = time.monotonic(); log(f"start {key}")
    with open(logs / f"{key}.jsonl", "w") as out, open(logs / f"{key}.err", "w") as err:
        try:
            rc = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=err, timeout=plan["timeout_s"]).returncode
        except subprocess.TimeoutExpired:
            rc = -9
    wall = round(time.monotonic() - t0, 1)
    m = {"key": key, "arm": arm["id"], "task": t["id"], "run": k, "rc": rc, "wall_s": wall, "finished": now()}
    m.update({k2: v for k2, v in PARSERS[HARNESSES[arm["harness"]]["parser"]](logs / f"{key}.jsonl").items() if k2 != "final_text"})
    jsave(meta_p, m); log(f"done  {key} rc={rc} wall={wall}s ok={m.get('ok')}")
    return m

def cmd_run(a):
    plan, s = load_plan(a.work); tasks = {t["id"]: t for t in s["tasks"]}
    groups = [(tasks[tid], k) for k in range(1, plan["runs"] + 1) for tid in plan["tasks"]]
    def group(g):
        t, k = g
        with cf.ThreadPoolExecutor(len(plan["arms"])) as ex:  # all arms of one task+run at once: equal machine load
            return list(ex.map(lambda arm: run_one(a.work, s, plan, arm, t, k), plan["arms"]))
    with cf.ThreadPoolExecutor(max(1, plan.get("parallel", 1))) as ex:
        list(ex.map(group, groups))
    guard(a.work, s, plan)

def guard(work, s, plan):
    """Detect contamination: agents reading or touching the real repos."""
    work = Path(work); before = jload(work / "guard_before.json", {}); after = guard_state(s)
    changed = [p for p in after if before.get(p) and before[p] != after[p]]
    real = [s["repo"]] + [x["path"] for x in s.get("siblings", [])]
    hits = {}
    for f in (work / "logs").glob("*.jsonl"):
        txt = f.read_text(errors="replace")
        for p in real:
            n = len(re.findall(re.escape(p.rstrip("/")) + r"(?=[/\"'\s\\]|$)", txt))
            if n: hits.setdefault(f.stem, {})[p] = n
    rep = {"real_repos_changed": changed, "log_references_to_real_repos": hits}
    jsave(work / "guard_report.json", rep)
    if changed or hits:
        log(f"WARNING contamination check: {rep}")
    else:
        log("contamination check clean: real repos unchanged, no agent referenced their paths")


# ---------------------------------------------------------------- evaluate
def snapshot(root, s, key, work):
    d = root / Path(s["repo"]).name
    git(d, "add", "-A")
    diff = git(d, "diff", "--cached").stdout
    names = git(d, "diff", "--cached", "--name-only").stdout.split()
    num = git(d, "diff", "--cached", "--numstat").stdout.splitlines()
    git(d, "reset", "-q")
    for sib in s.get("siblings", []):
        sd = root / sib["name"]
        git(sd, "add", "-A"); sdiff = git(sd, "diff", "--cached", f"--src-prefix=a/{sib['name']}/", f"--dst-prefix=b/{sib['name']}/").stdout
        names += [f"{sib['name']}/{n}" for n in git(sd, "diff", "--cached", "--name-only").stdout.split()]
        num += git(sd, "diff", "--cached", "--numstat").stdout.splitlines(); git(sd, "reset", "-q")
        diff += sdiff
    added = sum(int(l.split("\t")[0]) for l in num if l.split("\t")[0].isdigit())
    removed = sum(int(l.split("\t")[1]) for l in num if len(l.split("\t")) > 1 and l.split("\t")[1].isdigit())
    (Path(work) / "diffs").mkdir(exist_ok=True); (Path(work) / "diffs" / f"{key}.diff").write_text(diff)
    return {"files": names, "added": added, "removed": removed}

def apply_hidden(d, td, t):
    """Apply held-back tests on top of the agent's work. Returns (method, warnings)."""
    patch = str(td / "hidden.patch"); warn = []
    # The agent's work is already snapshotted, so commit it inside this throwaway clone. That gives --3way a clean
    # base and lets conflicted files be restored to the agent's version before falling back to the fix-commit copy.
    git(d, "add", "-A"); git(d, "commit", "-q", "--no-verify", "--allow-empty", "-m", "bench: agent work")
    if git(d, "apply", "--check", patch, check=False).returncode == 0:
        git(d, "apply", patch); method = "clean"
    else:
        git(d, "apply", "--3way", patch, check=False)
        conflicted = git(d, "diff", "--name-only", "--diff-filter=U").stdout.split()
        method = "3way" if not conflicted else "3way+overwrite"
        for p in conflicted:
            git(d, "checkout", "HEAD", "--", p)
            src = td / "hidden_files" / p
            if src.exists():
                shutil.copyfile(src, d / p)
                warn.append(f"overwrote {p} with the fix-commit version after a merge conflict (agent edits to it are only in the snapshot diff)")
        git(d, "reset", "-q")
        missing = [p for p in t["hidden_paths"] if not (d / p).exists() and (td / "hidden_files" / p).exists()]
        for p in missing:
            (d / p).parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(td / "hidden_files" / p, d / p)
    for ident in t.get("hidden_ids", []):
        r = git(d, "grep", "-c", "--untracked", "-w", "-F", ident, "--", ".", ":(exclude)**/bin/**", ":(exclude)**/obj/**", check=False)
        n = sum(int(l.rsplit(":", 1)[1]) for l in r.stdout.splitlines() if ":" in l)
        if n == 0: warn.append(f"hidden test '{ident}' not found after apply")
        if n > 1: warn.append(f"hidden test name '{ident}' occurs {n} times: the agent probably used the same name; resolve by hand before trusting results")
    (d / ".bench_hidden_applied").write_text(method)
    return method, warn

def cmd_evaluate(a):
    plan, s = load_plan(a.work); work = Path(a.work); tasks = {t["id"]: t for t in s["tasks"]}
    (work / "final").mkdir(exist_ok=True); (work / "eval").mkdir(exist_ok=True)
    for tid in plan["tasks"]:
        t = tasks[tid]; td = task_dir(s["name"], tid)
        for k in range(1, plan["runs"] + 1):
            for arm in plan["arms"]:
                key = run_key(arm, tid, k); ep = work / "eval" / f"{key}.json"
                if ep.exists() and not a.force: continue
                root = run_root(work, arm, tid, k); d = root / Path(s["repo"]).name
                parsed = PARSERS[HARNESSES[arm["harness"]]["parser"]](work / "logs" / f"{key}.jsonl")
                (work / "final" / f"{key}.md").write_text(parsed.get("final_text", ""))
                res = {"key": key, "arm": arm["id"], "task": tid, "run": k, "kind": t["kind"]}
                if (d / ".bench_hidden_applied").exists():
                    res["snapshot"] = jload(ep, {}).get("snapshot")
                else:
                    res["snapshot"] = snapshot(root, s, key, work)
                if t["kind"] == "review":
                    planted = (td / "planted.patch").read_text()
                    planted_files = set(re.findall(r"^\+\+\+ b/(.+)$", planted, re.M))
                    touched = {l[3:] for l in git(d, "status", "--porcelain").stdout.splitlines()}
                    # index lines abbreviate blob hashes differently per clone, so compare without them
                    no_index = lambda p: "\n".join(l for l in p.strip().splitlines() if not l.startswith("index "))
                    res["modified_files"] = touched != planted_files or no_index(git(d, "diff").stdout) != no_index(planted)
                else:
                    if (d / ".bench_hidden_applied").exists():
                        res["hidden_apply"], res["warnings"] = (d / ".bench_hidden_applied").read_text(), ["hidden tests already applied (re-evaluation)"]
                    else:
                        res["hidden_apply"], res["warnings"] = apply_hidden(d, td, t)
                    log(f"testing {key} (hidden: {res['hidden_apply']})")
                    res["hidden"] = run_cmds(t["test_cmds"], d, s.get("build_error_regex"), a.timeout)
                    res["regression"] = run_cmds(t.get("regression_cmds", []), d, s.get("build_error_regex"), a.timeout)
                    res["hidden_pass"] = all(r["passed"] for r in res["hidden"])
                    res["regression_pass"] = all(r["passed"] for r in res["regression"])
                    for w in res["warnings"]: log(f"  WARNING {key}: {w}")
                jsave(ep, res)
                log(f"evaluated {key}: " + (f"hidden={res.get('hidden_pass')} regression={res.get('regression_pass')}" if t["kind"] == "fix" else f"modified_files={res['modified_files']}"))


# ---------------------------------------------------------------- judge
RUBRIC_FIX = ["correctness", "completeness", "code_quality", "scope_discipline", "tests", "repo_process", "summary_writing", "overall"]
RUBRIC_REVIEW = ["accuracy", "explanation_quality", "actionability", "readability", "overall"]

def anon(text, work):
    text = re.sub(r"(file://)?" + re.escape(str(Path(work).resolve())) + r"/runs/[^/\s]+/[^/\s]+/r\d+/", "<root>/", text)
    text = re.sub(r"^.*Co-Authored-By:.*$\n?", "", text, flags=re.M | re.I)
    return text

def redact(text):
    return re.sub(VENDOR_WORDS, "[redacted]", text, flags=re.I)

def fit(diff, budget):
    if len(diff) <= budget: return diff
    lines = diff.splitlines(); keep = []; size = 0
    for l in lines:
        if size + len(l) + 1 > budget: break
        keep.append(l); size += len(l) + 1
    return "\n".join(keep) + f"\n[... diff truncated by the harness: {len(lines) - len(keep)} more lines, {len(diff) - size} more bytes ...]"

def build_packet(work, s, plan, t, k, order):
    td = task_dir(s["name"], t["id"]); labels = [chr(65 + i) for i in range(len(order))]
    head = [f"You are an impartial senior software reviewer judging anonymous AI coding agents' work on the `{Path(s['repo']).name}` repository. "
            "Judge only from the text below. Do not use tools, do not read files, and do not try to guess which agent or model produced which solution; "
            "vendor and model names were replaced with [redacted].\n", f"# Task given to every agent\n{task_prompt(s, t)}\n"]
    if s.get("rules_file") and Path(s["repo"], s["rules_file"]).exists() and t["kind"] == "fix":
        head.append(f"# Repository rules the agents were told to follow ({s['rules_file']})\n{Path(s['repo'], s['rules_file']).read_text()}\n")
    sols = []
    if t["kind"] == "fix":
        head.append(f"# Maintainer's reference fix (calibration only; a different correct approach is fine)\n```diff\n{fit((td / 'reference.patch').read_text(), 15000)}\n```\n")
        obj = {}
        for lab, arm in zip(labels, order):
            e = jload(Path(work) / "eval" / f"{run_key(arm, t['id'], k)}.json", {})
            obj[lab] = {"hidden_acceptance_tests": [f"{r['name']}: {'pass' if r['passed'] else 'FAIL'}" for r in e.get("hidden", [])],
                        "regression_suites": [f"{r['name']}: {'pass' if r['passed'] else 'FAIL'}" for r in e.get("regression", [])],
                        "harness_warnings": e.get("warnings", [])}
        head.append(f"# Objective results (run by the benchmark harness, not by the agents)\n{json.dumps(obj, indent=1)}\n")
        budget = max(8000, (MAX_PACKET - sum(len(x) for x in head) - 6000) // len(order) - 4000)
        for lab, arm in zip(labels, order):
            key = run_key(arm, t["id"], k)
            diff = anon((Path(work) / "diffs" / f"{key}.diff").read_text(), work)
            fin = redact(anon((Path(work) / "final" / f"{key}.md").read_text(), work))
            sols.append(f"# Solution {lab}\n## Diff\n```diff\n{fit(diff, budget)}\n```\n## Agent's final message\n{fin}\n")
        rubric = RUBRIC_FIX
        extra = ""
        crit = ("correctness, completeness (handles every case in the task), code_quality (idiomatic, consistent with repo patterns), "
                "scope_discipline (smallest correct change, no unrelated edits), tests (relevance, rigor, readability of regression tests), "
                "repo_process (follows the repository rules: changelog, docs, knowledge files), summary_writing (final message accurate, clear, concise, "
                "no leftover progress chatter), overall")
    else:
        head.append(f"# The diff under review\n```diff\n{(td / 'planted.patch').read_text()}\n```\n# Answer key\n{(td / 'answer_key.md').read_text()}\n")
        for lab, arm in zip(labels, order):
            fin = redact(anon((Path(work) / "final" / f"{run_key(arm, t['id'], k)}.md").read_text(), work))
            sols.append(f"# Review {lab}\n{fin}\n")
        rubric = RUBRIC_REVIEW
        extra = ', "defects_found": [<answer-key defect ids the review correctly identified>], "false_positives": <int: claimed defects that are not real, including flagging a decoy>'
        crit = ("accuracy (findings vs. the answer key; penalize misses and false positives), explanation_quality (correct root-cause reasoning), "
                "actionability (clear fixes and test suggestions), readability (concise, organized, easy to scan in a terminal), overall")
    shape = ", ".join(f'"{l}": {{<criterion>: int{extra}}}' for l in labels)
    tail = (f"# Instructions\nScore every solution 1-10 on: {crit}.\nReply with ONLY a JSON object, no code fences: "
            f'{{{shape}, "ranking": [labels best first], "rationale": "<max 100 words>"}}')
    packet = "\n".join(head + sols + [tail])
    leaks = sorted(set(m.lower() for m in re.findall(VENDOR_WORDS, "\n".join(sols), flags=re.I)))
    return packet, labels, rubric, leaks

def run_judge(work, judge, pkey, packet):
    out = Path(work) / "judge" / f"{judge['id']}__{pkey}.out"
    jdir = Path(work) / "judge" / "_cwd"; jdir.mkdir(parents=True, exist_ok=True)  # empty dir: nothing to peek at
    parsed = None
    for attempt in range(2):
        cmd = render(HARNESSES[judge["harness"]]["judge"], prompt=packet, model=judge["model"], effort=judge["effort"])
        with open(out, "w") as f:
            subprocess.run(cmd, cwd=jdir, stdout=f, stderr=subprocess.DEVNULL, timeout=1800)
        res = PARSERS[HARNESSES[judge["harness"]]["parser"]](out, stream=False)
        txt = res.get("final_text", "")
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try: parsed = json.loads(m.group(0)); break
            except json.JSONDecodeError: pass
        log(f"judge {judge['id']} on {pkey}: unparseable output, retrying" if attempt == 0 else f"judge {judge['id']} on {pkey}: gave up")
    return {"judge": judge["id"], "packet": pkey, "scores": parsed, "usage": {k: v for k, v in res.items() if k != "final_text"}}

def cmd_judge(a):
    plan, s = load_plan(a.work); work = Path(a.work); tasks = {t["id"]: t for t in s["tasks"]}
    rng = random.Random(plan["seed"]); jobs, mapping = [], jload(work / "judge" / "mapping.json", {})
    for tid in plan["tasks"]:
        for k in range(1, plan["runs"] + 1):
            pkey = f"{tid}__r{k}"; order = list(plan["arms"]); rng.shuffle(order)
            packet, labels, rubric, leaks = build_packet(work, s, plan, tasks[tid], k, order)
            mapping[pkey] = {"labels": {l: arm["id"] for l, arm in zip(labels, order)}, "rubric": rubric, "leaks": leaks, "bytes": len(packet)}
            (work / "judge").mkdir(exist_ok=True); (work / "judge" / f"{pkey}.packet.md").write_text(packet)
            if leaks: log(f"note {pkey}: identity words remain in diffs: {leaks}")
            for j in plan["judges"]:
                if (work / "judge" / f"{j['id']}__{pkey}.json").exists() and not a.force: continue
                jobs.append((j, pkey, packet))
    jsave(work / "judge" / "mapping.json", mapping)
    def go(job):
        j, pkey, packet = job; log(f"judging {pkey} with {j['label']}")
        r = run_judge(work, j, pkey, packet); jsave(work / "judge" / f"{j['id']}__{pkey}.json", r); return r
    with cf.ThreadPoolExecutor(a.parallel) as ex:
        list(ex.map(go, jobs))
    log(f"judged {len(jobs)} packets")


# ---------------------------------------------------------------- report
def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None

def fmt(x, nd=1, pre="", suf=""):
    return "n/a" if x is None else f"{pre}{x:,.{nd}f}{suf}"

def cmd_report(a):
    plan, s = load_plan(a.work); work = Path(a.work); tasks = {t["id"]: t for t in s["tasks"]}
    mapping = jload(work / "judge" / "mapping.json", {})
    runs = []
    for tid in plan["tasks"]:
        for k in range(1, plan["runs"] + 1):
            for arm in plan["arms"]:
                key = run_key(arm, tid, k)
                m = jload(work / "logs" / f"{key}.meta.json", {}); e = jload(work / "eval" / f"{key}.json", {})
                r = {"arm": arm["id"], "task": tid, "run": k, "kind": tasks[tid]["kind"], "wall_s": m.get("wall_s"), "agent_ok": m.get("ok"),
                     "input_tokens": m.get("input_tokens"), "output_tokens": m.get("output_tokens"), "cost_usd": m.get("cost_usd"),
                     "tool_calls": m.get("tool_calls"), "hidden_pass": e.get("hidden_pass"), "regression_pass": e.get("regression_pass"),
                     "added_lines": (e.get("snapshot") or {}).get("added"), "files_changed": len((e.get("snapshot") or {}).get("files", [])),
                     "warnings": e.get("warnings", []), "modified_files": e.get("modified_files"), "judges": {}}
                for j in plan["judges"]:
                    jr = jload(work / "judge" / f"{j['id']}__{tid}__r{k}.json", {})
                    sc = jr.get("scores") or {}; lab = {v: l for l, v in mapping.get(f"{tid}__r{k}", {}).get("labels", {}).items()}.get(arm["id"])
                    if lab and lab in sc:
                        rank = sc.get("ranking") or []
                        r["judges"][j["id"]] = {**{c: v for c, v in sc[lab].items()}, "rank": (rank.index(lab) + 1) if lab in rank else None,
                                                "rationale": sc.get("rationale"), "self": is_self(j, arm, plan["arms"])}
                runs.append(r)
    # per-arm aggregates
    arms = {}
    for arm in plan["arms"]:
        rs = [r for r in runs if r["arm"] == arm["id"]]; fx = [r for r in rs if r["kind"] == "fix"]; rv = [r for r in rs if r["kind"] == "review"]
        agg = {"label": arm["label"], "fix_runs": len(fx),
               "hidden_pass_rate": mean([1.0 if r["hidden_pass"] else 0.0 for r in fx if r["hidden_pass"] is not None]),
               "regression_pass_rate": mean([1.0 if r["regression_pass"] else 0.0 for r in fx if r["regression_pass"] is not None]),
               "wall_s_total": sum(r["wall_s"] or 0 for r in rs), "wall_s_mean": mean([r["wall_s"] for r in rs]),
               "input_tokens": sum(r["input_tokens"] or 0 for r in rs), "output_tokens": sum(r["output_tokens"] or 0 for r in rs),
               "cost_usd": (sum(r["cost_usd"] for r in rs) if all(r["cost_usd"] is not None for r in rs) else None),
               "added_lines": sum(r["added_lines"] or 0 for r in fx), "judge": {}}
        spreads = []
        for tid in plan["tasks"]:
            w = [r["wall_s"] for r in rs if r["task"] == tid and r["wall_s"]]
            if len(w) > 1: spreads.append((max(w) - min(w)) / (sum(w) / len(w)))
        agg["wall_spread_pct"] = mean(spreads) and mean(spreads) * 100
        agg["hidden_pass_by_task"] = {tid: mean([1.0 if r["hidden_pass"] else 0.0 for r in fx if r["task"] == tid and r["hidden_pass"] is not None]) for tid in plan["tasks"]}
        if rv:
            found = [len(r["judges"][j].get("defects_found", []) or []) for r in rv for j in r["judges"]]
            fps = [r["judges"][j].get("false_positives") for r in rv for j in r["judges"]]
            agg["review_defects_found_mean"] = mean(found); agg["review_false_positives_mean"] = mean(fps)
        for j in plan["judges"]:
            vals = [r["judges"][j["id"]] for r in rs if j["id"] in r["judges"]]
            if vals:
                agg["judge"][j["id"]] = {"overall": mean([v.get("overall") for v in vals]), "first_place": sum(1 for v in vals if v.get("rank") == 1),
                                         "self": is_self(j, arm, plan["arms"]), "n": len(vals)}
        crit = {}
        for r in rs:
            for v in r["judges"].values():
                for c, x in v.items():
                    if c in RUBRIC_FIX + RUBRIC_REVIEW and isinstance(x, (int, float)) and not isinstance(x, bool): crit.setdefault(c, []).append(x)
        agg["criteria_mean_all_judges"] = {c: round(mean(v), 2) for c, v in crit.items()}
        arms[arm["id"]] = agg
    guard_rep = jload(work / "guard_report.json", {})
    judge_raw = {f"{j['id']}__{tid}__r{k}": (jload(work / "judge" / f"{j['id']}__{tid}__r{k}.json", {}).get("scores") or {})
                 for j in plan["judges"] for tid in plan["tasks"] for k in range(1, plan["runs"] + 1)}
    results = {"suite": s["name"], "date": now(), "plan": plan, "arms": arms, "runs": runs, "guard": guard_rep, "mapping": mapping, "judge_raw": judge_raw,
               "task_dates": {tid: tasks[tid].get("date") for tid in plan["tasks"]}}
    jsave(work / "results.json", results)
    # history (objective + efficiency + judge overall) for future estimates and baselines
    hist = {"suite": s["name"], "date": results["date"], "work": str(work), "arms": [x["id"] for x in plan["arms"]],
            "judges": [x["id"] for x in plan["judges"]], "runs": [{k: v for k, v in r.items() if k not in ("judges",)} | {"judge_overall": {j: v.get("overall") for j, v in r["judges"].items()}} for r in runs],
            "arm_summary": arms}
    if not a.no_history:
        hp = suite_dir(s["name"]) / "history" / f"{dt.datetime.now():%Y%m%d-%H%M}__{'_vs_'.join(x['id'] for x in plan['arms'])}.json"
        jsave(hp, hist); log(f"saved history {hp}")
    (work / "report.md").write_text(render_report(results, s))
    print((work / "report.md").read_text())

def render_report(R, s):
    arms = R["arms"]; ids = list(arms)
    L = [f"# Agent benchmark: {s['name']} ({R['date']})", "", "Arms: " + "; ".join(f"**{a['label']}**" for a in arms.values()),
         f"Tasks: {len(R['plan']['tasks'])} x {R['plan']['runs']} run(s). Judges: " + ", ".join(j["label"] for j in R["plan"]["judges"]), ""]
    def row(name, f):
        cells = [f(arms[i]) for i in ids]
        return None if all(c == "n/a" for c in cells) else f"| {name} | " + " | ".join(cells) + " |"
    L += ["## Objective and efficiency", "", "| Metric | " + " | ".join(arms[i]["label"] for i in ids) + " |", "|---|" + "---|" * len(ids),
          row("Hidden acceptance tests passed", lambda a: fmt(a["hidden_pass_rate"] and a["hidden_pass_rate"] * 100, 0, suf="%") if a["fix_runs"] else "n/a"),
          row("Regression suites passed", lambda a: fmt(a["regression_pass_rate"] and a["regression_pass_rate"] * 100, 0, suf="%") if a["fix_runs"] else "n/a"),
          row("Review: planted defects found (mean)", lambda a: fmt(a.get("review_defects_found_mean"), 1)),
          row("Review: false positives (mean)", lambda a: fmt(a.get("review_false_positives_mean"), 1)),
          row("Total wall time", lambda a: fmt(a["wall_s_total"] / 60, 1, suf=" min")),
          row("Run-to-run wall time spread (mean per task)", lambda a: fmt(a.get("wall_spread_pct"), 0, pre="±", suf="%")),
          row("Input tokens (incl. cached)", lambda a: f"{a['input_tokens']:,}"),
          row("Output tokens", lambda a: f"{a['output_tokens']:,}"),
          row("Cost (reported by CLI)", lambda a: fmt(a["cost_usd"], 2, pre="$")),
          row("Lines added (fix tasks)", lambda a: f"{a['added_lines']:,}"), ""]
    L = [x for x in L if x is not None]
    L += ["Token counts come from each CLI's own accounting; compare ratios, not exact numbers.", "", "## Judges (blind, mean overall /10)", "",
          "| Judge | " + " | ".join(arms[i]["label"] for i in ids) + " | First places |", "|---|" + "---|" * (len(ids) + 1)]
    for j in R["plan"]["judges"]:
        cells = [(fmt(arms[i]["judge"].get(j["id"], {}).get("overall"), 2) + (" (self)" if arms[i]["judge"].get(j["id"], {}).get("self") else "")) for i in ids]
        firsts = ", ".join(f"{arms[i]['label']}: {arms[i]['judge'].get(j['id'], {}).get('first_place', 0)}" for i in ids)
        L.append(f"| {j['label']} | " + " | ".join(cells) + f" | {firsts} |")
    L += ["", "\"(self)\" marks a judge scoring its own model. Self-preference is common, so trust criteria where judges agree.", "",
          "## Criteria (mean across judges)", ""]
    if R["plan"]["runs"] > 1:
        L[-2:-2] = ["With several runs, treat differences smaller than the run-to-run spread as noise.", ""]
    crits = sorted({c for i in ids for c in arms[i]["criteria_mean_all_judges"]})
    L += ["| Criterion | " + " | ".join(arms[i]["label"] for i in ids) + " |", "|---|" + "---|" * len(ids)]
    L += [f"| {c} | " + " | ".join(fmt(arms[i]["criteria_mean_all_judges"].get(c), 2) for i in ids) + " |" for c in crits]
    L += ["", "## Per task", ""]
    mapping = R.get("mapping", {})
    for tid in R["plan"]["tasks"]:
        for k in range(1, R["plan"]["runs"] + 1):
            pk = f"{tid}__r{k}"; labels = mapping.get(pk, {}).get("labels", {})
            L.append(f"### {tid} (run {k})" + (" | " + ", ".join(f"{l} = {arms[a]['label']}" for l, a in labels.items()) if labels else ""))
            for r in [x for x in R["runs"] if x["task"] == tid and x["run"] == k]:
                obj = (f"hidden {'pass' if r['hidden_pass'] else 'FAIL'}, regression {'pass' if r['regression_pass'] else 'FAIL'}" if r["kind"] == "fix"
                       else ("modified files!" if r["modified_files"] else "read-only"))
                L.append(f"- {arms[r['arm']]['label']}: {obj}, {fmt(r['wall_s'], 0, suf='s')}, {r['output_tokens'] or 0:,} output tokens, +{r['added_lines'] or 0} lines"
                         + (f". Warnings: {'; '.join(r['warnings'])}" if r["warnings"] else ""))
            for j in R["plan"]["judges"]:
                jr = R.get("judge_raw", {}).get(f"{j['id']}__{pk}")
                if jr:
                    L.append(f"- Judge {j['label']}: ranking {' > '.join(jr.get('ranking') or ['?'])}. {jr.get('rationale', '')}")
            L.append("")
    g = R.get("guard", {})
    L += ["", "## Integrity", "", f"- Real repos changed during the run: {g.get('real_repos_changed') or 'none'}",
          f"- Agent logs referencing real repo paths: {g.get('log_references_to_real_repos') or 'none'}",
          f"- Task fix-commit dates: {R['task_dates']} (tasks older than a model's training cutoff may be contaminated)", ""]
    hist = history(s["name"])
    if len(hist) > 1:
        L += ["## Baselines from earlier sessions on this suite (objective metrics only)", "", "| Session | Arm | Hidden pass | Mean wall/task | Cost |", "|---|---|---|---|---|"]
        for h in hist:
            for aid, a in h.get("arm_summary", {}).items():
                L.append(f"| {h['date']} | {a['label']} | {fmt(a.get('hidden_pass_rate') and a['hidden_pass_rate'] * 100, 0, suf='%')} | {fmt(a.get('wall_s_mean'), 0, suf='s')} | {fmt(a.get('cost_usd'), 2, pre='$')} |")
        L += ["", "Judge scores are not comparable across sessions (different judges and pairings), so they are left out here.", ""]
    L += ["## Verdict", "", "_(to be written by the agent running the skill)_", ""]
    return "\n".join(L)


def cmd_clean(a):
    work = Path(a.work)
    shutil.rmtree(work / "runs", ignore_errors=True); shutil.rmtree(work / "judge" / "_cwd", ignore_errors=True)
    log(f"removed clones under {work / 'runs'}; kept logs, diffs, eval, judge and results")


# ---------------------------------------------------------------- cli
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("check"); c.add_argument("--arm", action="append", required=True); c.add_argument("--judge", action="append"); c.set_defaults(f=cmd_check)
    c = sp.add_parser("candidates"); c.add_argument("--repo", required=True); c.add_argument("--since"); c.add_argument("--limit", type=int, default=40)
    c.add_argument("--scan", type=int, default=400); c.add_argument("--max-src-lines", type=int, default=200); c.add_argument("--max-test-lines", type=int, default=1500); c.set_defaults(f=cmd_candidates)
    for name, fn in (("materialize", cmd_materialize), ("verify", cmd_verify)):
        c = sp.add_parser(name); c.add_argument("--suite", required=True); c.add_argument("--task", action="append")
        c.add_argument("--workroot"); c.add_argument("--timeout", type=int, default=1800); c.set_defaults(f=fn)
    c = sp.add_parser("plan"); c.add_argument("--suite", required=True); c.add_argument("--arm", action="append", required=True)
    c.add_argument("--judge", action="append"); c.add_argument("--task", action="append"); c.add_argument("--runs", type=int, default=1)
    c.add_argument("--work"); c.add_argument("--workroot"); c.add_argument("--seed", type=int); c.add_argument("--timeout", type=int, default=3600)
    c.add_argument("--parallel", type=int, default=1, help="task groups run at once (1 = fairest timing)"); c.set_defaults(f=cmd_plan)
    for name, fn in (("prepare", cmd_prepare), ("run", cmd_run), ("evaluate", cmd_evaluate), ("judge", cmd_judge), ("report", cmd_report), ("clean", cmd_clean)):
        c = sp.add_parser(name); c.add_argument("--work", required=True); c.add_argument("--force", action="store_true")
        c.add_argument("--timeout", type=int, default=1800); c.add_argument("--parallel", type=int, default=8); c.add_argument("--no-history", action="store_true")
        c.set_defaults(f=fn)
    a = p.parse_args(); a.f(a)

if __name__ == "__main__":
    main()
