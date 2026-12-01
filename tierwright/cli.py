"""tw / tierwright command line.

  tw init [--backend subscription|api|both] [--per-day USD] [--per-goal USD] [--goal TEXT --done CMD]
  tw adopt [--no-model] [--refresh] [--map-limit N]   codebase + goal -> validated step ladder, GAP.md
  tw plan                                         same as adopt (for a new, empty project)
  tw step show|list|check [ID]                    the ladder; check runs the open step's gate
  tw done                                         run the goal's done bar
  tw check 'CHECK'                                run one check (file:, words:, contains:, lacks:, review:, run:)
  tw submit JOB [--name N] [-- ARGS]              queue a job (needs an output contract); ARGS go to queue.submit_cmd
  tw queue run [--watch] | stop NAME              run jobs (ssh queue: pull verdicts); the dispatcher acts on each end
  tw dispatch                                     process unread events now
  tw brief JOB                                    the compact JSON a rule or model reads
  tw contract lint FILE... | --help               check contract syntax
  tw rule list | add --name .. --re .. --action .. --class .. --incident .. [--job J] | backtest ...
  tw ask ROLE [FILE|-]                            call a role through the router (JSON in, JSON out)
  tw route [ROLE]                                 which tier / backend / model each role resolves to
  tw spend [--days N]                             model spend by role / tier / backend + Claude Code agent tokens
  tw watch JOB --until 'success>=0.9|stalled|ended'   the dispatcher checks it each run; returns at once
  tw ledger [dnr] [-n N]                          recent ledger lines, or the do-not-repeat list
  tw mine [--days N] | mine apply ID [--force]    build the infrastructure agents repeat most
  tw tool [NAME]                                  list / run mined tools
  tw digest PATH                                  cached summary of a file agents re-read
  tw status                                       <= 20 lines; also writes STATUS.md, HANDOFF.md
  tw msg send --from A --to B|all|owner "text" [--ref PATH] [--kind KIND] | inbox ROLE [--unread] | ack ID [--as ROLE]
  tw team run NAME [--dry-run] | install | uninstall | list | standup [--no-push] | check
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__


def _p():
    from .project import Project, find_root
    return Project(find_root()).ensure()


def _cfg(p):
    from . import config
    return config.load(p)


def cmd_init(a):
    from . import init
    if a.templates:
        added = init.templates(_p(), force_agents=a.force)
        print("added: " + (", ".join(added) if added else "nothing (all present)"))
        return 0
    r = init.run(".", a.backend, a.per_day, a.per_goal, a.goal, a.done or None,
                 probe=not a.no_probe, force=a.force,
                 interactive=None if not a.yes else False, lite=a.lite)
    print(f"tierwright initialized ({r['mode']}), backend {r['backend']}: " + ", ".join(r["wrote"]))
    for b, v in r["probes"].items():
        print(f"probe {b}: {v}")
    if any(v != "ok" for v in r["probes"].values()):
        print("a backend probe failed: fix it or re-run `tw init --force --backend ...`")
        return 1
    print("next: edit goal.yaml, then `tw adopt`")
    return 0


def cmd_adopt(a):
    from . import adopt
    p = _p()
    r = adopt.plan(p, _cfg(p), use_model=not a.no_model, map_limit=a.map_limit, refresh=a.refresh)
    present = sum(1 for v in r["fit"].values() if v["status"] != "missing")
    print(f"{len(r['steps'])} new step(s) from {r['source']}; {present}/{len(r['fit'])} components covered; "
          f"{r['summarized_now']} module(s) summarized. Read GAP.md; next: `tw step show`.")
    return 0


def cmd_step(a):
    from . import steps
    p = _p()
    if a.action == "list":
        for s in steps.load(p):
            print(f"{s.get('status', '?'):7} {s['id']:24} {s.get('tier', '?')}  {s.get('goal', '')}")
        return 0
    if a.action == "show":
        s = steps.current(p) if not a.id else next((x for x in steps.load(p) if x["id"] == a.id), None)
        if not s:
            print("no open step: `tw adopt` to plan, or `tw done` if all passed")
            return 1
        agent, model = steps.builder(s)
        print(f"# builder: {agent} ({model}, step tier {s.get('tier') or 'T3'})")
        print(Path(s["_file"]).read_text())
        return 0
    r = steps.check(p, a.id)
    for x in r["results"]:
        print(f"{'ok  ' if x['rc'] == 0 else 'FAIL'} {x['cmd']} ({x['s']}s)")
        if x["rc"] != 0:
            print("     " + "\n     ".join(x["tail"]))
    print(f"step {r['step']}: {'PASSED' if r['pass'] else 'FAILED'}" + (f"; next open: {r['next']}" if r["next"] else ""))
    return 0 if r["pass"] else 1


def cmd_done(a):
    from . import steps
    r = steps.done(_p())
    for x in r["results"]:
        print(f"{'ok  ' if x['rc'] == 0 else 'FAIL'} {x['cmd']}")
    print("DONE BAR MET" if r["pass"] else "done bar not met")
    return 0 if r["pass"] else 1


def cmd_check(a):
    from . import checks
    p = _p()
    r = checks.run(p, a.check, _cfg(p))
    print(f"{'ok  ' if r['rc'] == 0 else 'FAIL'} {r['cmd']}")
    for t in r["tail"]:
        print("     " + t)
    return 0 if r["rc"] == 0 else 1


def cmd_submit(a):
    from . import config, jobqueue
    p = _p()
    cfg = _cfg(p)
    need = cfg["mode"] != "lite"
    if cfg["queue"]["backend"] == "ssh":
        from . import remote
        name, warn = remote.Remote(p, cfg).submit(a.file, a.name, a.extra, require_contract=need)
        for w in warn[:8]:
            print(f"warning (the remote verifier decides): {w}", file=sys.stderr)
        if len(warn) > 8:
            print(f"warning: {len(warn) - 8} more", file=sys.stderr)
        print(f"queued {name} on {cfg['queue']['host']}")
        return 0
    if a.extra:
        print("tw: extra submit arguments need queue.backend: ssh with queue.submit_cmd", file=sys.stderr)
        return 2
    print("queued", jobqueue.submit(p, a.file, a.name, require_contract=need,
                                    ext=config.contract_ext(cfg)))
    return 0


def _on_end(p, cfg, local=False):
    from . import dispatch, trend

    def f(meta):
        if local:
            trend.ingest(p, cfg)
        for d in dispatch.poll(p, cfg):
            print(f"[dispatch] {d['job']}: {d['action']} ({d.get('rule') or d['class']}) -> {d.get('applied')}")
        if meta:
            v = meta["contract"]
            print(f"[end] {meta['job']} rc={meta['rc']} {meta['reason']} contract={'pass' if v['pass'] else 'FAIL'}")
    return f


def cmd_queue(a):
    from . import jobqueue
    p = _p()
    cfg = _cfg(p)
    ssh = cfg["queue"]["backend"] == "ssh"
    if a.action == "stop":
        if ssh:
            from . import remote
            ok = remote.Remote(p, cfg).stop(a.name)
        else:
            ok = jobqueue.stop(p, a.name)
        print("stopped" if ok else f"{a.name} is not pending")
        return 0 if ok else 1
    if ssh:
        from . import remote
        remote.run(p, cfg, once=not a.watch, on_end=_on_end(p, cfg), on_tick=_on_tick)
        open_ = remote.Remote(p, cfg).tracked()
        if open_:
            print(f"on {cfg['queue']['host']}: " + ", ".join(f"{j} ({r['state']})" for j, r in open_.items()))
        else:
            print(f"on {cfg['queue']['host']}: no open jobs")
        return 0
    jobqueue.run(p, once=not a.watch, default_timeout=cfg["limits"]["job_timeout_s"],
                 on_end=_on_end(p, cfg, local=True))
    from . import trend, tune, watch
    _on_tick(trend.ingest(p, cfg), watch.check(p, cfg), tune.scan(p, cfg))
    return 0


def _on_tick(trends, fired, tuned):
    from . import trend
    for j, tr in trends.items():
        print("[trend] " + trend.line(j, tr))
    for w in fired:
        print(f"[watch] {w['job']}: {w['fired']}" + (" (pushed)" if w["pushed"] else ""))
    for t in tuned:
        print(f"[tune] {t}")


def cmd_dispatch(a):
    p = _p()
    _on_end(p, _cfg(p))(None)
    return 0


def cmd_brief(a):
    from . import brief
    print(json.dumps(brief.build(_p(), a.job), indent=1))
    return 0


def cmd_contract(a):
    from . import contract
    if not a.files:
        print(contract.__doc__)
        return 0
    ext = None
    try:
        from . import config
        ext = config.contract_ext(_cfg(_p()))
    except Exception:
        pass                # outside a project: the built-in dialect
    bad = 0
    for f in a.files:
        try:
            warn: list = []
            cs = contract.parse(Path(f).read_text(), ext, warn)
            for w in warn:
                print(f"{f}: warning: {w}")
            real = [c for c in cs if c.kind not in ("log", "after", "mode")]
            print(f"{f}: {len(real)} check(s)" + ("" if real else "  NO CONTRACT"))
            bad += not real
        except (contract.ContractError, OSError) as e:
            print(f"{f}: {e}")
            bad += 1
    return 1 if bad else 0


def cmd_rule(a):
    from . import rules
    p = _p()
    if a.action == "list":
        for r in rules.load(p):
            print(f"{r.name:22} {r.action:9} {r.cls:12} {r.incident}")
        return 0
    d = {"name": a.name, "re": a.re, "action": a.rule_action, "class": a.cls, "incident": a.incident}
    if a.rc is not None:
        d["rc"] = a.rc
    if a.action == "backtest":
        bt = rules.backtest(p, rules.from_dict(d), a.job)
    else:
        bt = rules.add(p, d, a.job)
    for c in bt["changed"]:
        print(f"changes {c['job']}: {c['from']} -> {c['to']}")
    for e in bt["errors"]:
        print("REFUSED:", e)
    if a.action == "add" and bt["ok"]:
        print(f"rule {a.name} added to .tierwright/rules.yaml")
    return 0 if bt["ok"] else 1


def cmd_ask(a):
    from . import router
    p = _p()
    raw = sys.stdin.read() if a.file in (None, "-") else Path(a.file).read_text()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = raw
    print(json.dumps(router.call(p, _cfg(p), a.role, payload), indent=1))
    return 0


def cmd_route(a):
    from . import config
    cfg = _cfg(_p())
    for r in ([a.role] if a.role else list(config.DEFAULT_ROLES)):
        x = config.role(cfg, r)
        print(f"{r:10} {x['tier']}  {x['backend']:12} {x.get('model', '-')} {x.get('effort', '')}")
    return 0


def cmd_spend(a):
    from . import config, mine, router, usage
    from .project import Project, ProjectError, find_root
    try:
        p = Project(find_root()).ensure()
        pricing = _cfg(p).get("pricing")
        sm = router.summary(p)
        if not sm:
            print("no model calls yet")
        for k, v in sorted(sm.items(), key=lambda kv: -kv[1]["cost_usd"]):
            print(f"{k:34} {v['calls']:4} calls  ${v['cost_usd']:.4f}  in {v['in']}  out {v['out']}  "
                  f"rejected {v['rejected']}")
        root = p.root
    except ProjectError:
        pricing, root = config.DEFAULTS["pricing"], Path.cwd().resolve()
    if a.no_agents:
        return 0
    dirs = [Path(x) for x in a.transcripts] if a.transcripts else [mine.transcript_dir(root)]
    stats: dict = {}
    for d in dirs:
        for k, v in usage.scan(d, a.days, pricing, main=not a.subagents_only).items():
            s = stats.setdefault(k, {kk: 0 for kk in v})
            for kk, vv in v.items():
                s[kk] += vv
    print("\n".join(usage.lines(stats)))
    return 0


def cmd_watch(a):
    from . import watch
    p = _p()
    if not a.job:
        w = {k: v for k, v in watch.load(p).items() if not k.startswith("__")}
        for j, conds in w.items():
            print(f"{j}: until {' ; '.join(conds)}")
        if not w:
            print("no watches")
        return 0
    if a.clear:
        w = watch.load(p)
        ok = w.pop(a.job, None) is not None
        watch._save(p, w)
        print("cleared" if ok else f"no watch on {a.job}")
        return 0 if ok else 1
    if not a.until:
        print("tw watch JOB --until 'success>=0.9|stalled|ended'")
        return 2
    r = watch.add(p, _cfg(p), a.job, a.until)
    print(f"watching {r['job']} until {r['until']}: `tw queue run` checks it each run "
          "(attention file + Pushover when it fires). End your turn.")
    return 0


def cmd_ledger(a):
    from . import ledger
    p = _p()
    out = ledger.do_not_repeat(p) if a.what == "dnr" else ledger.lines(p, a.n)
    print("\n".join(out) or "(empty)")
    return 0


def cmd_mine(a):
    from . import mine
    p = _p()
    if a.action == "apply":
        if not a.id:
            print("tw mine apply ID")
            return 2
        print(mine.apply(p, _cfg(p), a.id, force=a.force))
        return 0
    r = mine.run(p, days=a.days, min_count=a.min, dirs=a.transcripts, check=not a.no_check)
    print(f"{r['transcripts']} transcript(s), {r['calls']} tool calls, ~{r['tokens_seen']} tokens of tool output")
    for x in r["proposals"][:12]:
        print(f"{x['id']} {x['kind']:6} {x['count']:3}x ~{x['est_tokens']:>7} tok  "
              f"{'ok ' if x['valid'] else 'no '} {x.get('name') or x.get('path') or x['why'][:60]}")
    if not r["proposals"]:
        print("nothing repeats often enough yet")
    for n, u in r["applied"].items():
        print(f"installed {n}: used {u['uses']}x since {u['since']}")
    print("details: MINE.md; install: tw mine apply ID")
    return 0


def cmd_tool(a):
    from . import mine
    p = _p()
    if not a.name:
        idx = mine.tools_index(p)
        for n, t in idx.items():
            print(f"{n:24} {'; '.join(t['cmds'])[:90]}")
        if not idx:
            print("no tools yet: `tw mine`")
        return 0
    return mine.run_tool(p, a.name)


def cmd_digest(a):
    from . import mine
    p = _p()
    print(mine.digest(p, _cfg(p), a.path))
    return 0


def cmd_status(a):
    from . import status
    print(status.write(_p()), end="")
    return 0


def cmd_msg(a):
    from . import mail
    p = _p()
    if a.action == "send":
        if not (a.from_ and a.to and a.text):
            print('tw msg send --from A --to B|all|owner "text" [--ref PATH] [--kind KIND]')
            return 2
        m = mail.send(p, _cfg(p), a.from_, a.to, " ".join(a.text), a.ref, a.kind)
        print(f"sent {m['id']}" + (" (pushed)" if m.get("pushed") else ""))
        return 0
    if a.action == "inbox":
        if not a.text:
            print("tw msg inbox ROLE [--unread]")
            return 2
        ms = mail.inbox(p, a.text[0], unread=a.unread)
        for m in ms:
            print(("  " if m["read"] else "* ") + mail.line(m))
        if not ms:
            print("no messages" + (" unread" if a.unread else ""))
        return 0
    if not a.text:
        print("tw msg ack ID [--as ROLE]")
        return 2
    for mid in a.text:
        m = mail.ack(p, mid, a.as_)
        print(f"acked {m['id']}")
    return 0


def cmd_team(a):
    from . import team
    p = _p()
    cfg = _cfg(p)
    if a.action == "run":
        if not a.name:
            print("tw team run NAME [--dry-run]")
            return 2
        r = team.run(p, cfg, a.name, dry=a.dry_run)
        print(f"{a.name}: {r['outcome']}{' (dry run)' if r['dry'] else ''}, ${r['cost_usd']:.3f}, "
              f"{r['duration_s']}s, posted {len(r['posted'])}, acked {len(r['acked'])}")
        for e in r["errors"]:
            print(f"  error: {e}")
        return 0 if r["outcome"] == "ok" else 1
    if a.action == "check":
        t = team.load(p, cfg)
        print(f"team.yaml ok: {len(t['employees'])} employees, shares "
              f"{sum(e['budget_share'] for e in t['employees']):.2f} of ${cfg['budgets']['per_day_usd']}/day")
        return 0
    if a.action == "install":
        for x in team.install(p, cfg):
            print(x)
        return 0
    if a.action == "uninstall":
        gone = team.uninstall(p)
        print("removed " + (", ".join(gone) if gone else "nothing"))
        return 0
    if a.action == "list":
        print("\n".join(team.listing(p, cfg)))
        return 0
    r = team.standup(p, cfg, push=not a.no_push)
    print(r["text"], end="")
    print(r["line"] + (" (pushed)" if r["pushed"] else ""))
    return 0


def _msg_args(s):
    s.add_argument("action", choices=["send", "inbox", "ack"])
    s.add_argument("text", nargs="*", help="send: the message; inbox: ROLE; ack: ID...")
    s.add_argument("--from", dest="from_")
    s.add_argument("--to")
    s.add_argument("--ref")
    s.add_argument("--kind", default="info", choices=["task", "done", "blocked", "review", "info"])
    s.add_argument("--unread", action="store_true")
    s.add_argument("--as", dest="as_", help="ack: the reader (needed for messages to all)")
    s.set_defaults(f=cmd_msg, cmd="msg")
    return s


def build() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tw", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"tierwright {__version__}")
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("init", help="set up a project (asks subscription / api / both)")
    s.add_argument("--backend", choices=["subscription", "api", "both"])
    s.add_argument("--per-day", type=float)
    s.add_argument("--per-goal", type=float)
    s.add_argument("--goal")
    s.add_argument("--done", action="append", help="done-bar command (repeatable)")
    s.add_argument("--no-probe", action="store_true", help="skip the one-call backend check")
    s.add_argument("--force", action="store_true")
    s.add_argument("--yes", "-y", action="store_true", help="never prompt")
    s.add_argument("--lite", action="store_true",
                   help="no job contracts; plain-language checks (file:, words:, contains:, review:)")
    s.add_argument("--templates", action="store_true",
                   help="existing project: add missing subagents, slash commands and role prompts only "
                   "(with --force: also rewrite tw-builder*/tw-task* agents)")
    s.set_defaults(f=cmd_init)

    for name in ("adopt", "plan"):
        s = sp.add_parser(name, help="codebase + goal -> validated step ladder and GAP.md")
        s.add_argument("--no-model", action="store_true", help="T0 only: plan from the fit table")
        s.add_argument("--refresh", action="store_true", help="re-plan the steps not yet passed")
        s.add_argument("--map-limit", type=int, default=60)
        s.set_defaults(f=cmd_adopt)

    s = sp.add_parser("step", help="the step ladder")
    s.add_argument("action", choices=["show", "list", "check"])
    s.add_argument("id", nargs="?")
    s.set_defaults(f=cmd_step)

    sp.add_parser("done", help="run the goal's done bar").set_defaults(f=cmd_done)

    s = sp.add_parser("check", help="run one check now, e.g. tw check 'words: out/post.md 300-500'")
    s.add_argument("check")
    s.set_defaults(f=cmd_check)

    s = sp.add_parser("submit", help="queue a job with an output contract")
    s.add_argument("file")
    s.add_argument("--name")
    s.set_defaults(f=cmd_submit)

    s = sp.add_parser("queue", help="run or stop jobs")
    s.add_argument("action", choices=["run", "stop"])
    s.add_argument("name", nargs="?")
    s.add_argument("--watch", action="store_true", help="keep running and wait for new jobs")
    s.set_defaults(f=cmd_queue)

    sp.add_parser("dispatch", help="process unread events").set_defaults(f=cmd_dispatch)

    s = sp.add_parser("brief", help="the compact JSON for one finished job")
    s.add_argument("job")
    s.set_defaults(f=cmd_brief)

    s = sp.add_parser("contract", help="lint contracts; no files = the contract reference")
    s.add_argument("lint", nargs="?", choices=["lint"])
    s.add_argument("files", nargs="*")
    s.set_defaults(f=cmd_contract)

    s = sp.add_parser("rule", help="triage rules")
    s.add_argument("action", choices=["list", "add", "backtest"])
    s.add_argument("--name")
    s.add_argument("--re")
    s.add_argument("--rc", type=int)
    s.add_argument("--action", dest="rule_action", choices=["ok", "ignore", "resubmit", "diagnose"])
    s.add_argument("--class", dest="cls")
    s.add_argument("--incident")
    s.add_argument("--job", help="the incident job the rule must match")
    s.set_defaults(f=cmd_rule)

    s = sp.add_parser("ask", help="call a role through the router")
    s.add_argument("role")
    s.add_argument("file", nargs="?")
    s.set_defaults(f=cmd_ask)

    s = sp.add_parser("route", help="role -> tier / backend / model")
    s.add_argument("role", nargs="?")
    s.set_defaults(f=cmd_route)

    s = sp.add_parser("spend", help="model spend by role / tier / backend, plus Claude Code agent use")
    s.add_argument("--days", type=float, default=7, help="agent usage window (default 7)")
    s.add_argument("--subagents-only", action="store_true", help="leave out main sessions")
    s.add_argument("--no-agents", action="store_true", help="skip the transcript scan")
    s.add_argument("--transcripts", nargs="*", help="transcript dirs (default: this project's)")
    s.set_defaults(f=cmd_spend)

    s = sp.add_parser("watch", help="register a condition the dispatcher checks; returns at once")
    s.add_argument("job", nargs="?")
    s.add_argument("--until", help="e.g. 'success>=0.9|stalled|ended'")
    s.add_argument("--clear", action="store_true")
    s.set_defaults(f=cmd_watch)

    s = sp.add_parser("ledger", help="recent ledger lines, or `dnr` for do-not-repeat")
    s.add_argument("what", nargs="?", choices=["dnr"])
    s.add_argument("-n", type=int, default=15)
    s.set_defaults(f=cmd_ledger)

    s = sp.add_parser("mine", help="turn what agents repeat most into tools, rules and digests")
    s.add_argument("action", nargs="?", choices=["apply"])
    s.add_argument("id", nargs="?")
    s.add_argument("--days", type=float, default=14)
    s.add_argument("--min", type=int, default=3, help="minimum repeats")
    s.add_argument("--transcripts", nargs="*", help="transcript dirs/files (default: this project's)")
    s.add_argument("--no-check", action="store_true", help="rank only, skip validation")
    s.add_argument("--force", action="store_true", help="install a tool that is not read-only (unverified)")
    s.set_defaults(f=cmd_mine)

    s = sp.add_parser("tool", help="list or run mined tools")
    s.add_argument("name", nargs="?")
    s.set_defaults(f=cmd_tool)

    s = sp.add_parser("digest", help="cached T1 summary of a file (refreshed when it changes)")
    s.add_argument("path")
    s.set_defaults(f=cmd_digest)

    sp.add_parser("status", help="<= 20 lines; writes STATUS.md and HANDOFF.md").set_defaults(f=cmd_status)

    _msg_args(sp.add_parser("msg", help="the team message board: send, inbox, ack"))

    s = sp.add_parser("team", help="scheduled employees from team.yaml")
    s.add_argument("action", choices=["run", "install", "uninstall", "list", "standup", "check"])
    s.add_argument("name", nargs="?")
    s.add_argument("--dry-run", action="store_true", help="print the prompt; one cheap T1 test call")
    s.add_argument("--no-push", action="store_true", help="standup: no Pushover line")
    s.set_defaults(f=cmd_team)
    return ap


def main(argv: list[str] | None = None) -> int:
    from .project import ProjectError
    from .contract import ContractError
    from .router import BudgetExceeded, CallFailed
    import subprocess
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = []
    if argv[:1] == ["submit"] and "--" in argv:   # tw submit JOB [--name N] -- ARGS for submit_cmd
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    if argv[:1] == ["msg"]:     # message text may follow the options: parse intermixed
        a = _msg_args(argparse.ArgumentParser(prog="tw msg")).parse_intermixed_args(argv[1:])
    else:
        a = build().parse_args(argv)
    a.extra = extra
    if a.cmd == "rule" and a.action in ("add", "backtest"):
        miss = [k for k in ("name", "rule_action", "cls", "incident") if not getattr(a, k)]
        if miss:
            print("tw rule " + a.action + " needs --" + ", --".join(m.replace("rule_", "").replace("cls", "class") for m in miss))
            return 2
    if a.cmd == "queue" and a.action == "stop" and not a.name:
        print("tw queue stop NAME")
        return 2
    try:
        return a.f(a)
    except (ProjectError, ContractError, BudgetExceeded, CallFailed, FileNotFoundError, ValueError,
            subprocess.TimeoutExpired) as e:
        print(f"tw: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
