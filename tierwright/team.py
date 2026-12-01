"""`tw team`: scheduled employees that talk through `tw msg`.

team.yaml (project root):

    version: 1
    timezone: America/Denver        # schedules, "today" for runs/day and shares
    env_file: .env                  # optional KEY=VALUE file loaded by each run (API key for api
                                    # employees; never passed to a subscription employee's claude -p)
    report_to: lead                 # gets "ended without a message" notices (default owner)
    rules: ["one line every charter carries", ...]
    employees:
      - name: builder               # [a-z][a-z0-9_-]*
        charter: |                  # what it owns, what it must never do
          ...
        tier: T3                    # T1 | T2 | T3 (model from tierwright.yaml tiers)
        backend: subscription       # subscription (claude -p --agent, has tools) | api (no tools)
        agent: tw-team-t3           # Claude Code agent definition (subscription)
        schedule: ["*-*-* 09:00:00", "*-*-* 14:00:00"]   # systemd OnCalendar, in `timezone`
        max_runs_per_day: 2         # default: number of schedule entries
        budget_share: 0.3           # fraction of budgets.per_day_usd; shares sum <= 1
        timeout_min: 60             # hard timeout (process group killed)
        allowed_paths: [src/]       # code writers: changes outside these fail the run
        writes_code: true           # needs worktree + branch
        worktree: /abs/wt/builder   # fixed, reused every run; created on the first real run
        branch: team/builder        # its topic branch (never main/master)
        base: origin/main           # where a new branch starts (default HEAD)
        context: ["git log -3 --oneline"]   # read-only commands whose output joins the prompt
        context_chars: 4000         # per command, the tail kept (max 60000)
        claude_args: ["--permission-mode", "acceptEdits"]   # extra `claude -p` flags

`tw team run NAME [--dry-run]`:
  lock (no overlap) -> runs/day -> budget (its share of per_day_usd, and the
  backend's own budget) -> prompt (charter + rules + unread inbox + `tw status`
  + goal/open step + context) -> run with a hard timeout -> post the answer's
  messages -> record (runs/, team/runs.jsonl, ledger) -> ack the inbox it read.
  A run that posts no message fails and a `blocked` notice goes to report_to.
  --dry-run prints the prompt and makes one cheap T1 call that answers with a
  test message (posted dry, acked at once; the inbox is not acked).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path

import yaml

from . import backends, ledger, mail, schemas
from .project import Project, ProjectError, append_jsonl, clip, now, read_jsonl, stamp, write_json

FILE = "team.yaml"
TIERS = ("T1", "T2", "T3")
BACKENDS = ("subscription", "api")
NAME = mail.NAME
FIELDS = {"name", "charter", "tier", "backend", "agent", "schedule", "max_runs_per_day",
          "budget_share", "timeout_min", "allowed_paths", "writes_code", "worktree", "branch",
          "base", "context", "context_chars", "claude_args"}
TOP = {"version", "timezone", "env_file", "report_to", "rules", "employees"}
PROMPT_INBOX = 20
CONTEXT_CHARS = 4000
DRY_MAX_USD = 0.25


class TeamError(ProjectError):
    pass


def path(p: Project) -> Path:
    return p.root / FILE


def _dir(p: Project) -> Path:
    return p.state / "team"


# ── config ──────────────────────────────────────────────────────────────────
def validate(t: dict, cfg: dict | None = None) -> list[str]:
    errs = []
    if not isinstance(t, dict):
        return ["team.yaml must be a mapping"]
    for k in set(t) - TOP:
        errs.append(f"unknown top-level key {k!r} (one of {sorted(TOP)})")
    tz = t.get("timezone", "UTC")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(str(tz))
    except Exception:
        errs.append(f"timezone {tz!r} is not an IANA zone (e.g. America/Denver)")
    if not isinstance(t.get("rules", []), list) or not all(isinstance(r, str) for r in t.get("rules", [])):
        errs.append("rules must be a list of strings")
    emps = t.get("employees")
    if not isinstance(emps, list) or not emps:
        return errs + ["employees: needs at least one employee"]
    names, wts, share = set(), {}, 0.0
    for i, e in enumerate(emps):
        w = f"employees[{i}]"
        if not isinstance(e, dict):
            errs.append(f"{w} must be a mapping")
            continue
        n = e.get("name")
        if not isinstance(n, str) or not NAME.match(n) or n in mail.SPECIAL_TO:
            errs.append(f"{w}.name {n!r}: lowercase [a-z0-9_-], not all/owner")
        elif n in names:
            errs.append(f"{w}.name {n} is a duplicate")
        else:
            w = n
            names.add(n)
        for k in set(e) - FIELDS:
            errs.append(f"{w}: unknown key {k!r}")
        if not str(e.get("charter") or "").strip():
            errs.append(f"{w}.charter is empty: say what it owns and what it must never do")
        if e.get("tier") not in TIERS:
            errs.append(f"{w}.tier must be one of {TIERS}")
        be = e.get("backend")
        if be not in BACKENDS:
            errs.append(f"{w}.backend must be one of {BACKENDS}")
        elif cfg and cfg.get("backend") != "both" and be != cfg.get("backend"):
            errs.append(f"{w}.backend={be} but tierwright.yaml backend is {cfg.get('backend')}")
        if be == "subscription" and not (isinstance(e.get("agent"), str) and NAME.match(e["agent"])):
            errs.append(f"{w}.agent: a Claude Code agent name is required for backend subscription")
        sch = e.get("schedule")
        sch = [sch] if isinstance(sch, str) else sch
        if not isinstance(sch, list) or not sch or not all(
                isinstance(s, str) and s.strip() and "\n" not in s for s in sch):
            errs.append(f"{w}.schedule must be a systemd OnCalendar string or a list of them")
            sch = []
        mx = e.get("max_runs_per_day", len(sch) or 1)
        if not isinstance(mx, int) or isinstance(mx, bool) or mx < 1:
            errs.append(f"{w}.max_runs_per_day must be an integer >= 1")
        bs = e.get("budget_share")
        if not isinstance(bs, (int, float)) or isinstance(bs, bool) or not 0 < bs <= 1:
            errs.append(f"{w}.budget_share must be a number in (0, 1]")
        else:
            share += bs
        tm = e.get("timeout_min", 30)
        if not isinstance(tm, (int, float)) or isinstance(tm, bool) or not 0 < tm <= 600:
            errs.append(f"{w}.timeout_min must be a number in (0, 600]")
        cc = e.get("context_chars", CONTEXT_CHARS)
        if not isinstance(cc, int) or isinstance(cc, bool) or not 200 <= cc <= 60000:
            errs.append(f"{w}.context_chars must be an integer in [200, 60000]")
        for k in ("allowed_paths", "context", "claude_args"):
            v = e.get(k, [])
            if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
                errs.append(f"{w}.{k} must be a list of strings")
        if e.get("writes_code"):
            wt, br = e.get("worktree"), e.get("branch")
            if not isinstance(wt, str) or not os.path.isabs(os.path.expanduser(wt)):
                errs.append(f"{w}.worktree must be an absolute path (writes_code)")
            elif os.path.normpath(os.path.expanduser(wt)) in wts:
                errs.append(f"{w}.worktree is also {wts[os.path.normpath(os.path.expanduser(wt))]}'s")
            else:
                wts[os.path.normpath(os.path.expanduser(wt))] = w
            if not isinstance(br, str) or not re.fullmatch(r"[\w./-]+", br) or br in ("main", "master"):
                errs.append(f"{w}.branch must be a topic branch name (not main/master)")
            if not e.get("allowed_paths"):
                errs.append(f"{w}.allowed_paths: a code writer needs at least one")
        elif e.get("worktree") or e.get("branch"):
            errs.append(f"{w}: worktree/branch only for writes_code: true")
    if share > 1.0 + 1e-9:
        errs.append(f"budget shares sum to {share:.2f} (max 1.0)")
    rt = t.get("report_to", "owner")
    if rt != "owner" and rt not in names:
        errs.append(f"report_to {rt!r} is not an employee or owner")
    return errs


def load(p: Project, cfg: dict | None = None) -> dict:
    f = path(p)
    if not f.exists():
        raise TeamError(f"{f} missing: write a team.yaml (see `tw team --help`)")
    t = yaml.safe_load(f.read_text()) or {}
    errs = validate(t, cfg)
    if errs:
        raise TeamError("team.yaml invalid:\n  " + "\n  ".join(errs))
    t.setdefault("timezone", "UTC")
    t.setdefault("rules", [])
    t.setdefault("report_to", "owner")
    for e in t["employees"]:
        if isinstance(e["schedule"], str):
            e["schedule"] = [e["schedule"]]
        e.setdefault("max_runs_per_day", len(e["schedule"]))
        e.setdefault("timeout_min", 30)
        e.setdefault("context_chars", CONTEXT_CHARS)
        for k in ("allowed_paths", "context", "claude_args"):
            e.setdefault(k, [])
        e.setdefault("writes_code", False)
        if e.get("worktree"):
            e["worktree"] = os.path.expanduser(e["worktree"])
    return t


def employee(t: dict, name: str) -> dict:
    for e in t["employees"]:
        if e["name"] == name:
            return e
    raise TeamError(f"no employee {name!r} in team.yaml ({', '.join(x['name'] for x in t['employees'])})")


def day_start(t: dict) -> float:
    from zoneinfo import ZoneInfo
    d = datetime.now(ZoneInfo(t["timezone"]))
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def env_file(p: Project, t: dict) -> Path | None:
    if not t.get("env_file"):
        return None
    f = Path(os.path.expanduser(t["env_file"]))
    return f if f.is_absolute() else p.root / f


PLAN_OVERRIDES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def load_env(p: Project, t: dict, plan: bool = False) -> list[str]:
    """KEY=VALUE lines of env_file into os.environ (never overriding). Returns the keys set.
    plan=True (a subscription employee): API credentials are skipped, and removed when
    they came from env_file anyway, or `claude -p` bills them instead of the plan."""
    f = env_file(p, t)
    if not f or not f.exists():
        return []
    got = []
    for ln in f.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, _, v = ln.removeprefix("export ").partition("=")
        k, v = k.strip(), v.strip().strip("'\"")
        if plan and k in PLAN_OVERRIDES:
            if os.environ.get(k) == v:
                del os.environ[k]
            continue
        if re.fullmatch(r"[A-Za-z_]\w*", k) and v and k not in os.environ:
            os.environ[k] = v
            got.append(k)
    return got


# ── runs ────────────────────────────────────────────────────────────────────
def runs(p: Project, name: str | None = None, since: float = 0.0) -> list[dict]:
    return [r for r in read_jsonl(_dir(p) / "runs.jsonl")
            if (name is None or r["name"] == name) and r.get("ts", 0) >= since]


def spent_today(p: Project, t: dict, name: str) -> float:
    return sum(r.get("cost_usd", 0.0) for r in runs(p, name, day_start(t)))


def runs_today(p: Project, t: dict, name: str) -> int:
    return sum(1 for r in runs(p, name, day_start(t))
               if not r.get("dry") and r.get("outcome") not in ("refused", "locked"))


@contextmanager
def lock(p: Project, name: str):
    d = _dir(p) / "locks"
    d.mkdir(parents=True, exist_ok=True)
    f = open(d / f"{name}.lock", "a+")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TeamError(f"{name} is already running (lock {d / (name + '.lock')})") from None
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()} {stamp()}\n")
        f.flush()
        yield
    finally:
        f.close()


def budget_check(p: Project, cfg: dict, t: dict, e: dict) -> tuple[float, str | None]:
    """(dollars this employee may still spend today, why it may not or None)."""
    from . import router
    cap = cfg["budgets"]["per_day_usd"] * e["budget_share"]
    spent = spent_today(p, t, e["name"])
    if spent >= cap:
        return 0.0, (f"{e['name']} spent ${spent:.2f} today of its ${cap:.2f} share "
                     f"({e['budget_share']:.0%} of ${cfg['budgets']['per_day_usd']})")
    why = router.budget_left(p, cfg, e["backend"])
    if why:
        return 0.0, why
    return cap - spent, None


def _git(cwd, *args, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout)


def worktree_state(p: Project, e: dict) -> str:
    if not e.get("writes_code"):
        return "none (does not write code)"
    wt = Path(e["worktree"])
    if not wt.exists():
        return f"{wt} missing: created on the first real run from {e.get('base', 'HEAD')} as {e['branch']}"
    br = _git(wt, "branch", "--show-current").stdout.strip()
    dirty = len([x for x in _git(wt, "status", "--porcelain").stdout.splitlines() if x.strip()])
    return f"{wt} on {br or '(detached)'}" + (f", {dirty} uncommitted path(s)" if dirty else ", clean") \
        + ("" if br == e["branch"] else f" (expected {e['branch']})")


def ensure_worktree(p: Project, e: dict) -> Path:
    """The employee's fixed worktree: reused if it exists, else added once."""
    wt = Path(e["worktree"])
    if wt.exists():
        if not (wt / ".git").exists():
            raise TeamError(f"{wt} exists but is not a git worktree")
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    have = _git(p.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{e['branch']}").returncode == 0
    args = ["worktree", "add", str(wt), e["branch"]] if have else \
        ["worktree", "add", "-b", e["branch"], str(wt), e.get("base", "HEAD")]
    r = _git(p.root, *args, timeout=300)
    if r.returncode != 0:
        raise TeamError(f"git {' '.join(args)}: {r.stderr.strip()[-300:]}")
    return wt


def agent_file(p: Project, name: str) -> Path | None:
    for d in (p.root / ".claude" / "agents", Path.home() / ".claude" / "agents"):
        if (d / f"{name}.md").exists():
            return d / f"{name}.md"
    return None


def _context(p: Project, e: dict, cwd: Path, dry: bool) -> list[tuple[str, str]]:
    out = []
    env = {**os.environ, "TIERWRIGHT_ROOT": str(p.root), **({"TW_TEAM_DRY": "1"} if dry else {})}
    for c in e["context"]:
        try:
            r = subprocess.run(c, shell=True, cwd=cwd, capture_output=True, text=True, timeout=180, env=env)
            txt = (r.stdout + (("\n[stderr] " + r.stderr) if r.stderr.strip() else "")).strip()
            if r.returncode:
                txt += f"\n[exit {r.returncode}]"
        except subprocess.TimeoutExpired:
            txt = "[timed out after 180 s]"
        n = e.get("context_chars", CONTEXT_CHARS)
        out.append((c, txt if len(txt) <= n else "[...]\n" + txt[-n:]))
    return out


def build_prompt(p: Project, cfg: dict, t: dict, e: dict, inbox: list[dict], run_id: str,
                 dry: bool = False) -> str:
    from . import status, steps
    tools = e["backend"] == "subscription"
    L = [f"You are `{e['name']}`, a scheduled employee of this project's agent team "
         f"(run {run_id}, {stamp()} UTC, tier {e['tier']}, backend {e['backend']}).", "",
         "## Charter", e["charter"].strip(), ""]
    if t["rules"]:
        L += ["## Team rules (every employee)", *[f"- {r}" for r in t["rules"]], ""]
    L += ["## Where you work", f"- project root: {p.root}"]
    if e.get("writes_code"):
        L.append(f"- your worktree: {worktree_state(p, e)}. Work only there, on branch {e['branch']}; "
                 "it is reused every run: never create another worktree.")
    if e["allowed_paths"]:
        L.append("- allowed paths: " + ", ".join(e["allowed_paths"])
                 + (" (changes elsewhere fail the run)" if e.get("writes_code") else ""))
    L.append(f"- budget: {e['budget_share']:.0%} of ${cfg['budgets']['per_day_usd']}/day; "
             f"hard timeout {e['timeout_min']} min")
    L += ["", "## Team", *[f"- {x['name']} ({x['tier']}): {clip(x['charter'].strip().splitlines()[0], 140)}"
                           for x in t["employees"] if x["name"] != e["name"]], "- owner: the human; pages via Pushover", ""]
    L.append(f"## Inbox ({len(inbox)} unread{', oldest first' if inbox else ''})")
    L += [f"- {mail.line(m)}" for m in inbox[-PROMPT_INBOX:]] or ["- (empty)"]
    if len(inbox) > PROMPT_INBOX:
        L.append(f"- ... {len(inbox) - PROMPT_INBOX} older not shown: `tw msg inbox {e['name']} --unread`")
    L += ["", "## tw status", "```"]
    try:
        L += status.lines(p)
    except Exception as ex:          # status is context, not a gate
        L.append(f"(tw status failed: {clip(ex, 200)})")
    L += ["```", ""]
    try:
        g = steps.load_goal(p)
        L += ["## Goal", clip(g["goal"], 300)]
        cur = steps.current(p)
        if cur:
            L.append(f"open step {cur['id']} ({cur.get('tier')}): {clip(cur.get('goal', ''), 300)}")
            L += [f"  gate: {clip(x, 200)}" for x in cur.get("gate", [])[:4]]
        L.append("")
    except Exception:
        pass
    for c, txt in _context(p, e, Path(e["worktree"]) if e.get("worktree") and Path(e["worktree"]).exists()
                           else p.root, dry):
        L += [f"## $ {c}", "```", txt or "(no output)", "```", ""]
    L += ["## How to end",
          "Post at least one message before you end (done, blocked or info). Max "
          f"{mail.MAX_TEXT} chars, one line; detail in a file passed as ref."]
    if tools:
        L.append(f"Shell: `tw msg send --from {e['name']} --to ROLE|all|owner --kind KIND \"text\" "
                 "[--ref PATH]`. Messages you list in your final JSON are also posted for you.")
    else:
        L.append("You have no tools: the messages in your final JSON are posted for you.")
    L.append('Final answer: JSON {"messages": [{"to": ROLE|all|owner, "kind": task|done|blocked|review|info, '
             '"text": "...", "ref": "" }], "note": "one line"}.')
    return "\n".join(L) + "\n"


def _subscription(p, cfg, e, prompt, cwd, cap, run_id) -> backends.Result:
    """Headless `claude -p --agent` with tools, in its own process group (killed on timeout)."""
    be = backends.Subscription()
    why = be.available()
    if why:
        return backends.Result(None, "", error=why)
    model = cfg["tiers"][e["tier"]]["model"]
    cmd = [be.binary, "-p", "--agent", e["agent"], "--model", model, "--output-format", "json",
           "--json-schema", json.dumps(schemas.TEAM_RUN), "--max-budget-usd", f"{cap:.2f}"]
    if Path(cwd) != p.root:
        cmd += ["--add-dir", str(p.root)]
    cmd += e["claude_args"]
    env = {**os.environ, "TIERWRIGHT_ROOT": str(p.root), "TW_TEAM_ROLE": e["name"], "TW_TEAM_RUN": run_id}
    timeout = e["timeout_min"] * 60
    try:
        pr = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as ex:
        return backends.Result(None, "", error=f"cannot run {be.binary}: {ex}")
    try:
        out, err = pr.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pr.pid, sig)
            except ProcessLookupError:
                break
            try:
                pr.wait(15)
                break
            except subprocess.TimeoutExpired:
                continue
        return backends.Result(None, "", error=f"timeout after {e['timeout_min']} min (killed)")
    try:
        envl = json.loads(out)
    except json.JSONDecodeError:
        return backends.Result(None, out[-500:], error=f"claude exited {pr.returncode}: {err.strip()[-300:]}")
    usage, cost = envl.get("usage") or {}, float(envl.get("total_cost_usd") or 0.0)
    text = envl.get("result") or ""
    if envl.get("is_error"):
        return backends.Result(None, text, usage, cost, error=f"claude -p error: {clip(text, 300)}")
    res = envl.get("structured_output")
    if res is None:
        try:
            res = backends.parse_json(text)
        except backends.BackendError:
            res = {"messages": [], "note": clip(text, 200)}
    return backends.Result(res, text, usage, cost)


def _call(p, cfg, e, prompt, cwd, cap, run_id, dry) -> backends.Result:
    role = f"team:{e['name']}"
    if os.environ.get("TIERWRIGHT_FAKE"):
        return backends.get("fake").call(model="fake", effort="low", system="", user=prompt,
                                         schema=schemas.TEAM_RUN, timeout=60,
                                         role=role + (":dry" if dry else ""))
    if dry:
        be = backends.get(e["backend"])
        why = be.available()
        if why:
            return backends.Result(None, "", error=why)
        user = (f"Dry run of team employee {e['name']}. Do not do any work. Answer with exactly one "
                f'message: to "{e["name"]}", kind "info", text starting "dry-run ok", ref "".')
        return be.call(model=cfg["tiers"]["T1"]["model"], effort="low",
                       system="Answer with JSON only.", user=user, schema=schemas.TEAM_RUN,
                       timeout=180, max_budget_usd=min(cap, DRY_MAX_USD),
                       pricing=cfg.get("pricing"), role=role)
    if e["backend"] == "subscription":
        return _subscription(p, cfg, e, prompt, cwd, cap, run_id)
    be = backends.get("api")
    why = be.available()
    if why:
        return backends.Result(None, "", error=why)
    tc = cfg["tiers"][e["tier"]]
    return be.call(model=tc["model"], effort=tc.get("effort", "medium"), system=prompt,
                   user="Do this run now. Answer with the final JSON only.", schema=schemas.TEAM_RUN,
                   timeout=e["timeout_min"] * 60, pricing=cfg.get("pricing"), role=role)


def _changed(wt: Path, before: str) -> list[str]:
    out = set()
    if before:
        out |= set(_git(wt, "diff", "--name-only", before, "HEAD").stdout.split())
    for ln in _git(wt, "status", "--porcelain").stdout.splitlines():
        if ln.strip():
            out.add(ln[3:].split(" -> ")[-1].strip())
    return sorted(out)


def outside(paths: list[str], allowed: list[str]) -> list[str]:
    def ok(f):
        return any(f == a.rstrip("/") or f.startswith(a.rstrip("/") + "/") or fnmatch(f, a) for a in allowed)
    return [f for f in paths if not ok(f)]


def run(p: Project, cfg: dict, name: str, dry: bool = False, echo=print) -> dict:
    t = load(p, cfg)
    e = employee(t, name)
    load_env(p, t, plan=e["backend"] == "subscription")
    run_id = uuid.uuid4().hex[:10]
    t0 = now()
    base = {"id": run_id, "ts": t0, "name": name, "dry": dry, "tier": e["tier"], "backend": e["backend"]}

    def refuse(outcome, why):
        append_jsonl(_dir(p) / "runs.jsonl", {**base, "outcome": outcome, "cost_usd": 0.0, "errors": [why]})
        ledger.record(p, "team", name, "fail", note=f"{'dry-run ' if dry else ''}{outcome}: {why}")
        raise TeamError(why)

    with lock(p, name):
        if not dry and runs_today(p, t, name) >= e["max_runs_per_day"]:
            refuse("refused", f"{name} already ran {e['max_runs_per_day']}x today (max_runs_per_day)")
        cap, why = budget_check(p, cfg, t, e)
        if why:
            refuse("refused", f"budget: {why}")
        if e["backend"] == "subscription" and not agent_file(p, e["agent"]) and not os.environ.get("TIERWRIGHT_FAKE"):
            refuse("refused", f"agent {e['agent']} not found in .claude/agents or ~/.claude/agents "
                   "(`tw init --templates` installs tw-team-t1/t2/t3)")
        cwd, before = p.root, ""
        if e.get("writes_code") and not dry:
            cwd = ensure_worktree(p, e)
            before = _git(cwd, "rev-parse", "HEAD").stdout.strip()
        inbox = mail.inbox(p, name, unread=True, include_dry=False)
        prompt = build_prompt(p, cfg, t, e, inbox, run_id, dry)
        if dry:
            echo(prompt)
            echo(f"--- dry run: one T1 call on {e['backend']} (max ${min(cap, DRY_MAX_USD):.2f}) ---")
        res = _call(p, cfg, e, prompt, cwd, cap, run_id, dry)
        errs = [res.error] if res.error else []
        if not errs:
            errs = schemas.check(res.output, schemas.TEAM_RUN)
        posted = []
        if not errs:
            for m in res.output["messages"][:10]:
                try:
                    rec = mail.send(p, cfg, name, m["to"], m["text"], m.get("ref") or None, m["kind"], dry=dry)
                    posted.append(rec["id"])
                    if dry:
                        mail.ack(p, rec["id"], rec["to"] if rec["to"] != "all" else name)
                except mail.MailError as ex:
                    errs.append(str(ex))
        mine = [m for m in mail.since(p, t0, frm=name) if bool(m.get("dry")) == dry]
        if not mine and not errs:
            errs.append("run ended without posting a message")
        if dry and mine and not any(m["text"].lower().startswith("dry-run ok") for m in mine):
            errs.append("dry-run answer did not start with 'dry-run ok'")
        if e.get("writes_code") and not dry:
            bad = outside(_changed(cwd, before), e["allowed_paths"])
            if bad:
                errs.append(f"changed paths outside allowed_paths: {', '.join(bad[:8])}")
        outcome = "ok" if not errs else ("timeout" if res.error and res.error.startswith("timeout") else "fail")
        if errs and not dry:
            try:
                mail.send(p, cfg, name, t["report_to"],
                          clip(f"run {run_id} {outcome}: {errs[0]}", mail.MAX_TEXT), kind="blocked")
            except mail.MailError:
                pass
        if outcome == "ok" and not dry:
            for m in inbox:
                mail.ack(p, m["id"], name)
        dur = round(now() - t0, 1)
        model = cfg["tiers"]["T1" if dry else e["tier"]]["model"]
        write_json(p.runs / f"{int(t0)}-team-{run_id}.json",
                   {"id": run_id, "ts": t0, "duration_s": dur, "role": f"team:{name}",
                    "tier": "T1" if dry else e["tier"], "backend": e["backend"], "model": model,
                    "usage": res.usage, "cost_usd": round(res.cost_usd, 6),
                    "outcome": "ok" if not errs else "rejected", "errors": errs[:6], "dry": dry})
        rec = {**base, "outcome": outcome, "cost_usd": round(res.cost_usd, 6), "duration_s": dur,
               "posted": posted, "acked": [m["id"] for m in inbox] if outcome == "ok" and not dry else [],
               "errors": errs[:6], "note": clip((res.output or {}).get("note", "") if isinstance(res.output, dict) else "", 200)}
        append_jsonl(_dir(p) / "runs.jsonl", rec)
        ledger.record(p, "team", name, "ok" if outcome == "ok" else "fail",
                      note=f"{'dry-run ' if dry else ''}{outcome} ${res.cost_usd:.3f} {dur}s"
                      + (f": {errs[0]}" if errs else ""))
        return rec


# ── systemd ─────────────────────────────────────────────────────────────────
def unit_dir() -> Path:
    return Path(os.environ.get("TIERWRIGHT_SYSTEMD_DIR") or Path.home() / ".config/systemd/user")


def prefix(p: Project) -> str:
    return "tw-team-" + re.sub(r"[^a-z0-9-]+", "-", p.root.name.lower()).strip("-") + "-"


def _systemctl(*args) -> subprocess.CompletedProcess:
    exe = os.environ.get("TIERWRIGHT_SYSTEMCTL", "systemctl")
    return subprocess.run([exe, "--user", *args], capture_output=True, text=True, timeout=60)


def _oncal(s: str, tz: str) -> str:
    last = s.split()[-1]
    return s if "/" in last or last in ("UTC", "utc") else f"{s} {tz}"


def check_calendar(spec: str) -> str | None:
    """None if systemd accepts the OnCalendar string (or systemd-analyze is absent)."""
    exe = shutil.which("systemd-analyze")
    if not exe:
        return None
    r = subprocess.run([exe, "calendar", spec], capture_output=True, text=True, timeout=30)
    return None if r.returncode == 0 else clip(r.stderr or r.stdout, 200)


def units(p: Project, t: dict) -> dict[str, str]:
    """{filename: text} for every employee's .service and .timer."""
    pre = prefix(p)
    path_dirs = []
    for x in (os.path.dirname(sys.executable), os.path.dirname(shutil.which("claude") or ""),
              os.path.expanduser("~/.local/bin"), "/usr/local/bin", "/usr/bin", "/bin"):
        if x and x not in path_dirs:
            path_dirs.append(x)
    out = {}
    for e in t["employees"]:
        n = pre + e["name"]
        svc = ["[Unit]", f"Description=Tierwright team {e['name']} ({p.root})", "",
               "[Service]", "Type=oneshot", f"WorkingDirectory={p.root}",
               f"Environment=TIERWRIGHT_ROOT={p.root}", f"Environment=PATH={':'.join(path_dirs)}"]
        svc += [f"ExecStart={sys.executable} -m tierwright team run {e['name']}",
                f"TimeoutStartSec={int(e['timeout_min'] * 60 + 600)}", ""]
        tmr = ["[Unit]", f"Description=Schedule for Tierwright team {e['name']} ({p.root})", "", "[Timer]",
               *[f"OnCalendar={_oncal(s, t['timezone'])}" for s in e["schedule"]],
               "Persistent=true", "AccuracySec=1min", "", "[Install]", "WantedBy=timers.target", ""]
        out[n + ".service"] = "\n".join(svc)
        out[n + ".timer"] = "\n".join(tmr)
    return out


def install(p: Project, cfg: dict) -> list[str]:
    t = load(p, cfg)
    us = units(p, t)
    bad = [f"{f}: OnCalendar {s}: {err}" for f, txt in us.items() if f.endswith(".timer")
           for s in re.findall(r"^OnCalendar=(.*)$", txt, re.M) if (err := check_calendar(s))]
    if bad:
        raise TeamError("bad schedule:\n  " + "\n  ".join(bad))
    d = unit_dir()
    d.mkdir(parents=True, exist_ok=True)
    stale = [f for f in d.glob(prefix(p) + "*") if f.name not in us]
    for f in stale:
        if f.suffix == ".timer":
            _systemctl("disable", "--now", f.name)
        f.unlink()
    for f, txt in us.items():
        (d / f).write_text(txt)
    _systemctl("daemon-reload")
    out = []
    for f in sorted(us):
        if f.endswith(".timer"):
            r = _systemctl("enable", "--now", f)
            out.append(f + ("" if r.returncode == 0 else f" (enable failed: {clip(r.stderr, 120)})"))
    out += [f"removed stale {f.name}" for f in stale]
    return out


def uninstall(p: Project) -> list[str]:
    d = unit_dir()
    gone = []
    for f in sorted(d.glob(prefix(p) + "*")):
        if f.suffix == ".timer":
            _systemctl("disable", "--now", f.name)
        f.unlink()
        gone.append(f.name)
    _systemctl("daemon-reload")
    return gone


def next_fire(unit: str) -> str:
    try:
        r = _systemctl("list-timers", "--all", "--no-legend", unit)
    except (OSError, subprocess.TimeoutExpired):
        return "-"
    ln = r.stdout.strip().splitlines()
    if r.returncode or not ln or ln[0].startswith("0 timers"):
        return "-"
    parts = ln[0].split()
    return " ".join(parts[:4]) if len(parts) > 4 and parts[0] != "-" else "-"


def _local(t: dict, ts: float) -> str:
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, ZoneInfo(t["timezone"])).strftime("%a %m-%d %H:%M")


def listing(p: Project, cfg: dict) -> list[str]:
    t = load(p, cfg)
    out = [f"{'name':12} {'tier':4} {'backend':12} {'runs':5} {'today$':>7} {'unread':6} last run / next"]
    for e in t["employees"]:
        rs = runs(p, e["name"])
        real = [r for r in rs if not r.get("dry")]
        last = real[-1] if real else (rs[-1] if rs else None)
        lr = f"{_local(t, last['ts'])} {last['outcome']}{' (dry)' if last.get('dry') else ''}" if last else "never"
        out.append(f"{e['name']:12} {e['tier']:4} {e['backend']:12} "
                   f"{runs_today(p, t, e['name'])}/{e['max_runs_per_day']:<3} "
                   f"{spent_today(p, t, e['name']):>7.2f} {mail.unread_count(p, e['name']):<6} "
                   f"{lr} / next {next_fire(prefix(p) + e['name'] + '.timer')}")
    return out


# ── standup ─────────────────────────────────────────────────────────────────
MARK_A, MARK_B = "<!-- tw team standup -->", "<!-- /tw team standup -->"


def standup(p: Project, cfg: dict, push: bool = True) -> dict:
    t = load(p, cfg)
    since = day_start(t)
    from zoneinfo import ZoneInfo
    day = datetime.now(ZoneInfo(t["timezone"])).strftime("%Y-%m-%d")
    msgs = [m for m in mail.since(p, since) if not m.get("dry")]
    rs = [r for r in runs(p, since=since) if not r.get("dry")]
    spend = sum(r.get("cost_usd", 0.0) for r in runs(p, since=since))
    acks = mail._acks(p)
    by = {}
    for r in rs:
        by.setdefault(r["name"], []).append(r["outcome"])
    done = [m for m in msgs if m["kind"] == "done"]
    blocked = [m for m in msgs if m["kind"] == "blocked"]
    open_tasks = [m for m in msgs if m["kind"] == "task" and (m["id"], m["to"]) not in acks]
    L = [f"## Team standup {day} ({t['timezone']})", "",
         f"- runs: " + (", ".join(f"{n} {'/'.join(v)}" for n, v in by.items()) or "none")
         + f"; spend ${spend:.2f} of ${cfg['budgets']['per_day_usd']}",
         f"- messages: {len(msgs)} ({len(done)} done, {len(blocked)} blocked, {len(open_tasks)} open tasks)"]
    for title, xs in (("Blocked", blocked), ("Done", done), ("Open tasks", open_tasks)):
        if xs:
            L += ["", f"### {title}", *[f"- {m['from']}->{m['to']}: {clip(m['text'], 160)}"
                                       + (f" ({m['ref']})" if m.get("ref") else "") for m in xs[-10:]]]
    text = "\n".join(L) + "\n"
    st = p.root / "STATUS.md"
    old = st.read_text() if st.exists() else ""
    old = re.sub(re.escape(MARK_A) + r".*?" + re.escape(MARK_B) + r"\n?", "", old, flags=re.S)
    st.write_text(old.rstrip("\n") + ("\n\n" if old.strip() else "") + f"{MARK_A}\n{text}{MARK_B}\n")
    one = (f"team {day}: {len(rs)} runs, ${spend:.2f}, {len(done)} done, {len(blocked)} blocked"
           + (f"; {blocked[-1]['from']}: {clip(blocked[-1]['text'], 120)}" if blocked else ""))
    pushed = False
    if push and not os.environ.get("TW_TEAM_DRY"):
        from . import watch
        pushed = watch.notify(cfg, "team standup", one)
    ledger.record(p, "team", "standup", "ok", note=one)
    return {"text": text, "line": one, "pushed": pushed}
