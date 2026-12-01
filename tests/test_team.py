import json
import subprocess
import sys

import pytest
import yaml

from tierwright import config, ledger, mail, team, watch


def tw(cwd, *args, env=None):
    import os
    return subprocess.run([sys.executable, "-m", "tierwright", *args], cwd=cwd, capture_output=True,
                          text=True, timeout=120, env={**os.environ, **(env or {})})


ROSTER = {
    "version": 1, "timezone": "America/Denver", "report_to": "lead",
    "rules": ["no polling"],
    "employees": [
        {"name": "lead", "charter": "Assigns tasks. Never pushes.", "tier": "T3", "backend": "subscription",
         "agent": "tw-team-t3", "schedule": "*-*-* 07:00:00", "budget_share": 0.4},
        {"name": "reviewer", "charter": "Reviews diffs. Never edits.", "tier": "T2", "backend": "subscription",
         "agent": "tw-team-t2", "schedule": ["*-*-* 12:00:00", "*-*-* 17:00:00"], "budget_share": 0.2,
         "context": ["echo diff-here"]},
        {"name": "builder", "charter": "Builds one task.", "tier": "T3", "backend": "subscription",
         "agent": "tw-team-t3", "schedule": "*-*-* 09:00:00", "budget_share": 0.3, "writes_code": True,
         "worktree": "/tmp/tw-test-wt-builder", "branch": "team/builder", "allowed_paths": ["src/"]},
    ],
}


@pytest.fixture
def tm(proj):
    (proj.root / "team.yaml").write_text(yaml.safe_dump(ROSTER))
    return proj


def write(p, roster):
    (p.root / "team.yaml").write_text(yaml.safe_dump(roster))


# ── msg ─────────────────────────────────────────────────────────────────────
def test_msg_send_inbox_ack(proj, cfg):
    m = mail.send(proj, cfg, "lead", "builder", "fix the gate", ref="steps/001.yaml", kind="task")
    mail.send(proj, cfg, "lead", "all", "standup at 9")
    assert [x["id"] for x in mail.inbox(proj, "builder", unread=True)][0] == m["id"]
    assert len(mail.inbox(proj, "builder")) == 2 and mail.inbox(proj, "lead") == []   # own broadcast skipped
    mail.ack(proj, m["id"])
    assert len(mail.inbox(proj, "builder", unread=True)) == 1
    allm = mail.inbox(proj, "builder", unread=True)[0]
    with pytest.raises(mail.MailError, match="--as"):
        mail.ack(proj, allm["id"])
    mail.ack(proj, allm["id"], "builder")
    assert mail.inbox(proj, "builder", unread=True) == []
    assert len(mail.inbox(proj, "reviewer", unread=True)) == 1                       # per-role acks
    lines = (proj.state / "mail" / "messages.jsonl").read_text().splitlines()
    assert len(lines) == 2                                                           # append-only


def test_msg_rejects_bad_input(proj, cfg):
    for kw, why in ((dict(kind="urgent"), "kind"), (dict(text=""), "empty"),
                    (dict(text="x" * (mail.MAX_TEXT + 1)), "max"), (dict(text="a\nb"), "one line"),
                    (dict(frm="Lead!"), "role name"), (dict(frm="all"), "cannot be all")):
        a = dict(frm="lead", to="builder", text="hi", kind="info") | kw
        with pytest.raises(mail.MailError, match=why):
            mail.send(proj, cfg, a["frm"], a["to"], a["text"], kind=a["kind"])
    assert not (proj.state / "mail" / "messages.jsonl").exists()


def test_msg_roster_and_owner_pushover(tm, cfg, monkeypatch):
    with pytest.raises(mail.MailError, match="not an employee"):
        mail.send(tm, cfg, "lead", "nobody", "hi")
    sent = []
    monkeypatch.setattr(watch, "SENDER", lambda url, data: sent.append(data))
    monkeypatch.setenv("PUSHOVER_TOKEN", "t")
    monkeypatch.setenv("PUSHOVER_USER", "u")
    mail.send(tm, cfg, "lead", "owner", "need a decision", kind="info")
    assert sent == []                                           # only blocked pages
    r = mail.send(tm, cfg, "lead", "owner", "env-batch-next release?", kind="blocked")
    assert r["pushed"] and len(sent) == 1 and b"lead+blocked" in sent[0]


def test_msg_cli(tm):
    r = tw(tm.root, "msg", "send", "--from", "lead", "--to", "reviewer", "--kind", "task", "review", "it")
    assert r.returncode == 0 and r.stdout.startswith("sent "), r.stderr
    mid = r.stdout.split()[1]
    assert "review it" in tw(tm.root, "msg", "inbox", "reviewer", "--unread").stdout
    assert tw(tm.root, "msg", "ack", mid).returncode == 0
    assert "no messages unread" in tw(tm.root, "msg", "inbox", "reviewer", "--unread").stdout
    bad = tw(tm.root, "msg", "send", "--from", "lead", "--to", "x", "hi")
    assert bad.returncode == 1 and "not an employee" in bad.stderr


# ── config ──────────────────────────────────────────────────────────────────
def test_team_config_validation(tm, cfg):
    assert len(team.load(tm, cfg)["employees"]) == 3
    bad = json.loads(json.dumps(ROSTER))
    bad["timezone"] = "Mars/Olympus"
    bad["employees"][0]["tier"] = "T9"
    bad["employees"][1]["name"] = "lead"
    bad["employees"][1]["budget_share"] = 0.9
    bad["employees"][2]["branch"] = "main"
    bad["employees"][2]["worktree"] = "relative/wt"
    bad["employees"].append({"name": "x", "charter": "", "tier": "T1", "backend": "subscription",
                             "schedule": [], "budget_share": 0.1, "surprise": 1})
    errs = team.validate(bad, cfg)
    for want in ("timezone", "tier must be", "duplicate", "branch must", "worktree must",
                 "charter is empty", "agent", "schedule must", "unknown key", "shares sum"):
        assert any(want in e for e in errs), (want, errs)
    write(tm, bad)
    with pytest.raises(team.TeamError, match="team.yaml invalid"):
        team.load(tm, cfg)
    api = json.loads(json.dumps(ROSTER))
    api["employees"][0]["backend"] = "api"          # project backend is subscription
    assert any("tierwright.yaml backend" in e for e in team.validate(api, cfg))


# ── run ─────────────────────────────────────────────────────────────────────
def test_run_lock_refuses_overlap(tm, cfg, fake):
    fake({"*": {"messages": [{"to": "lead", "kind": "info", "text": "dry-run ok", "ref": ""}], "note": ""}})
    with team.lock(tm, "reviewer"):
        with pytest.raises(team.TeamError, match="already running"):
            team.run(tm, cfg, "reviewer", dry=True, echo=lambda s: None)
    assert team.run(tm, cfg, "reviewer", dry=True, echo=lambda s: None)["outcome"] == "ok"


def test_budget_refusal(tm, cfg, fake):
    fake({"*": {"messages": [{"to": "lead", "kind": "done", "text": "x", "ref": ""}], "note": ""}})
    (tm.state / "team").mkdir(parents=True, exist_ok=True)
    with open(tm.state / "team" / "runs.jsonl", "a") as f:     # reviewer's share is 0.2 * $5 = $1
        f.write(json.dumps({"id": "a", "ts": team.now(), "name": "reviewer", "outcome": "ok",
                            "cost_usd": 1.5}) + "\n")
    with pytest.raises(team.TeamError, match="budget: reviewer spent \\$1.50 today"):
        team.run(tm, cfg, "reviewer")
    assert ledger.entries(tm, "team", "reviewer")[-1]["verdict"] == "fail"
    assert team.run(tm, cfg, "lead")["outcome"] == "ok"        # others keep their share


def test_dry_run_prints_prompt_and_posts_dry_message(tm, cfg, fake):
    fake({"team:reviewer:dry": {"messages": [{"to": "reviewer", "kind": "info", "text": "dry-run ok",
                                              "ref": ""}], "note": "test"}})
    mail.send(tm, cfg, "lead", "reviewer", "review branch team/builder", kind="task")
    out = []
    r = team.run(tm, cfg, "reviewer", dry=True, echo=out.append)
    assert r["outcome"] == "ok" and r["dry"] and len(r["posted"]) == 1 and r["acked"] == []
    prompt = out[0]
    for want in ("Reviews diffs", "no polling", "review branch team/builder", "## tw status",
                 "diff-here", "tw msg send --from reviewer"):
        assert want in prompt, want
    assert len(mail.inbox(tm, "reviewer", unread=True, include_dry=False)) == 1   # inbox not consumed
    assert team.runs_today(tm, team.load(tm, cfg), "reviewer") == 0              # dry runs don't count
    std = team.standup(tm, cfg, push=False)
    assert "dry-run ok" not in std["text"]


def test_dry_run_rejects_a_bad_answer(tm, cfg, fake):
    fake({"*": {"messages": [{"to": "reviewer", "kind": "info", "text": "hello", "ref": ""}], "note": ""}})
    assert team.run(tm, cfg, "reviewer", dry=True, echo=lambda s: None)["outcome"] == "fail"
    fake({"*": {"messages": [], "note": ""}})
    r = team.run(tm, cfg, "reviewer", dry=True, echo=lambda s: None)
    assert r["outcome"] == "fail" and "without posting" in r["errors"][0]


def test_real_run_acks_inbox_and_requires_a_message(tm, cfg, fake):
    m = mail.send(tm, cfg, "lead", "reviewer", "review it", kind="task")
    fake({"team:reviewer": {"messages": [], "note": "did nothing"}})
    r = team.run(tm, cfg, "reviewer")
    assert r["outcome"] == "fail" and r["acked"] == []
    assert mail.inbox(tm, "lead", unread=True)[-1]["kind"] == "blocked"         # report_to notified
    fake({"team:reviewer": {"messages": [{"to": "builder", "kind": "review", "text": "approve",
                                          "ref": ""}], "note": ""}})
    r = team.run(tm, cfg, "reviewer")
    assert r["outcome"] == "ok" and r["acked"] == [m["id"]]
    assert mail.inbox(tm, "reviewer", unread=True) == []
    with pytest.raises(team.TeamError, match="already ran 2x"):                 # max_runs_per_day
        team.run(tm, cfg, "reviewer")
    assert "team:reviewer" in " ".join(json.loads(f.read_text())["role"] for f in tm.runs.glob("*.json"))


def test_outside_allowed_paths():
    assert team.outside(["src/a.py", "docs/x.md", "src"], ["src/"]) == ["docs/x.md"]
    assert team.outside(["a/b.yaml"], ["a/*.yaml"]) == []


# ── systemd, list, standup ──────────────────────────────────────────────────
def test_install_list_uninstall(tm, cfg, tmp_path, monkeypatch):
    d = tmp_path / "units"
    monkeypatch.setenv("TIERWRIGHT_SYSTEMD_DIR", str(d))
    monkeypatch.setenv("TIERWRIGHT_SYSTEMCTL", "true")
    monkeypatch.setattr(team, "check_calendar", lambda s: None)
    out = team.install(tm, cfg)
    pre = team.prefix(tm)
    assert len(out) == 3 and (d / f"{pre}lead.timer").exists()
    tmr = (d / f"{pre}reviewer.timer").read_text()
    assert "OnCalendar=*-*-* 12:00:00 America/Denver" in tmr and "OnCalendar=*-*-* 17:00:00 America/Denver" in tmr
    svc = (d / f"{pre}builder.service").read_text()
    assert "team run builder" in svc and f"TIERWRIGHT_ROOT={tm.root}" in svc and "TimeoutStartSec=" in svc
    r2 = json.loads(json.dumps(ROSTER))
    r2["employees"].pop()
    write(tm, r2)
    assert any("removed stale" in x for x in team.install(tm, cfg))
    assert not (d / f"{pre}builder.timer").exists()
    ls = team.listing(tm, cfg)
    assert len(ls) == 3 and ls[1].startswith("lead") and "never" in ls[1]
    assert len(team.uninstall(tm)) == 4 and not list(d.iterdir())


def test_install_refuses_bad_calendar(tm, cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("TIERWRIGHT_SYSTEMD_DIR", str(tmp_path / "u"))
    monkeypatch.setenv("TIERWRIGHT_SYSTEMCTL", "true")
    monkeypatch.setattr(team, "check_calendar", lambda s: "bad" if "07:00" in s else None)
    with pytest.raises(team.TeamError, match="bad schedule"):
        team.install(tm, cfg)
    assert not (tmp_path / "u").exists()


def test_standup_writes_status_section_and_pushes(tm, cfg, monkeypatch):
    sent = []
    monkeypatch.setattr(watch, "SENDER", lambda url, data: sent.append(data))
    monkeypatch.setenv("PUSHOVER_TOKEN", "t")
    monkeypatch.setenv("PUSHOVER_USER", "u")
    mail.send(tm, cfg, "builder", "reviewer", "branch team/builder ready", kind="done")
    mail.send(tm, cfg, "builder", "lead", "rehearse fails on main", kind="blocked")
    r = team.standup(tm, cfg)
    assert "1 done, 1 blocked" in r["line"] and r["pushed"] and len(sent) == 1
    from tierwright import status
    status.write(tm)                                     # tw status keeps the standup section
    st = (tm.root / "STATUS.md").read_text()
    assert st.count(team.MARK_A) == 1 and "rehearse fails" in st and "Tierwright status" in st
    team.standup(tm, cfg, push=False)
    assert (tm.root / "STATUS.md").read_text().count(team.MARK_A) == 1


def test_team_cli(tm, tmp_path):
    fakef = tmp_path / "f.json"
    fakef.write_text(json.dumps({"*": {"messages": [{"to": "lead", "kind": "info", "text": "dry-run ok",
                                                     "ref": ""}], "note": ""}}))
    assert "3 employees" in tw(tm.root, "team", "check").stdout
    r = tw(tm.root, "team", "run", "lead", "--dry-run", env={"TIERWRIGHT_FAKE": str(fakef)})
    assert r.returncode == 0 and "Assigns tasks" in r.stdout and "lead: ok (dry run)" in r.stdout, r.stdout + r.stderr
    assert tw(tm.root, "team", "run", "nobody", "--dry-run").returncode == 1


def test_find_root_honours_tierwright_root(tm, tmp_path_factory, monkeypatch):
    from tierwright.project import find_root
    elsewhere = tmp_path_factory.mktemp("wt")
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("TIERWRIGHT_ROOT", str(tm.root))
    assert find_root() == tm.root


def test_env_file_never_reaches_a_subscription_run(tm, cfg, monkeypatch):
    (tm.root / "keys.env").write_text("ANTHROPIC_API_KEY=sk-x\nBOX=ubuntu@h\n")
    r = dict(ROSTER, env_file="keys.env")
    write(tm, r)
    t = team.load(tm, cfg)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("BOX", raising=False)
    assert sorted(team.load_env(tm, t)) == ["ANTHROPIC_API_KEY", "BOX"]     # api employee
    team.load_env(tm, t, plan=True)                                       # e.g. systemd loaded it
    import os
    assert "ANTHROPIC_API_KEY" not in os.environ and os.environ["BOX"] == "ubuntu@h"
    assert "EnvironmentFile" not in "".join(team.units(tm, t).values())
