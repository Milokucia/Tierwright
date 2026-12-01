"""`tw msg`: a message board for scheduled roles (see team.py).

    tw msg send --from A --to B|all|owner "text" [--ref PATH] [--kind KIND]
    tw msg inbox ROLE [--unread]
    tw msg ack ID [--as ROLE]

Append-only store under .tierwright/mail/:
    messages.jsonl   {id, ts, from, to, kind, text, ref, dry}
    acks.jsonl       {id, role, ts}   (a message to `all` is acked per role)

KIND is task | done | blocked | review | info. Text is one short line, capped
at MAX_TEXT characters (longer text is refused, not clipped: put detail in a
file and pass --ref). A message to `owner` of kind `blocked` also goes to
Pushover (watch.notify). With a team.yaml, --from and --to must be employees
(or `owner`; --to may also be `all`).
"""

from __future__ import annotations

import re
import uuid

from . import ledger
from .project import Project, ProjectError, append_jsonl, clip, now, read_jsonl

KINDS = ("task", "done", "blocked", "review", "info")
MAX_TEXT = 600
NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
SPECIAL_TO = ("all", "owner")


class MailError(ProjectError):
    pass


def _dir(p: Project):
    return p.state / "mail"


def _msgs(p: Project) -> list[dict]:
    return read_jsonl(_dir(p) / "messages.jsonl")


def _acks(p: Project) -> set[tuple[str, str]]:
    return {(a["id"], a["role"]) for a in read_jsonl(_dir(p) / "acks.jsonl")}


def _roster(p: Project) -> list[str] | None:
    from . import team
    if not team.path(p).exists():
        return None
    return [e["name"] for e in team.load(p)["employees"]]


def validate(p: Project, frm: str, to: str, text: str, kind: str, ref: str | None) -> list[str]:
    errs = []
    if kind not in KINDS:
        errs.append(f"kind must be one of {KINDS}, got {kind!r}")
    t = (text or "").strip()
    if not t:
        errs.append("text is empty")
    elif len(t) > MAX_TEXT:
        errs.append(f"text is {len(t)} chars (max {MAX_TEXT}): put detail in a file and pass --ref")
    elif "\n" in t:
        errs.append("text must be one line: put detail in a file and pass --ref")
    for k, v in (("from", frm), ("to", to)):
        if not isinstance(v, str) or not NAME.match(v):
            errs.append(f"--{k} {v!r} is not a role name (lowercase, [a-z0-9_-])")
    if frm in ("all",):
        errs.append("--from cannot be all")
    if ref is not None and (not ref.strip() or "\n" in ref or len(ref) > 300):
        errs.append("--ref must be one path or URL")
    roster = _roster(p)
    if roster is not None and not errs:
        if frm not in roster + ["owner"]:
            errs.append(f"--from {frm}: not an employee in team.yaml ({', '.join(roster)}) or owner")
        if to not in roster + list(SPECIAL_TO):
            errs.append(f"--to {to}: not an employee in team.yaml ({', '.join(roster)}), all or owner")
    return errs


def send(p: Project, cfg: dict, frm: str, to: str, text: str, ref: str | None = None,
         kind: str = "info", dry: bool = False) -> dict:
    errs = validate(p, frm, to, text, kind, ref)
    if errs:
        raise MailError("message refused: " + "; ".join(errs))
    rec = {"id": uuid.uuid4().hex[:8], "ts": now(), "from": frm, "to": to, "kind": kind,
           "text": " ".join(text.split()), "ref": ref, "dry": bool(dry)}
    append_jsonl(_dir(p) / "messages.jsonl", rec)
    if to == "owner" and kind == "blocked" and not dry:
        from . import watch
        rec["pushed"] = watch.notify(cfg, f"{frm} blocked", rec["text"])
        ledger.record(p, "note", f"msg:{frm}", "unknown", note=f"blocked -> owner: {rec['text']}")
    return rec


def get(p: Project, mid: str) -> dict:
    for m in _msgs(p):
        if m["id"] == mid:
            return m
    raise MailError(f"no message {mid}")


def inbox(p: Project, role: str, unread: bool = False, include_dry: bool = True) -> list[dict]:
    acks = _acks(p)
    out = []
    for m in _msgs(p):
        if m["to"] != role and not (m["to"] == "all" and m["from"] != role):
            continue
        if not include_dry and m.get("dry"):
            continue
        m = {**m, "read": (m["id"], role) in acks}
        if unread and m["read"]:
            continue
        out.append(m)
    return out


def ack(p: Project, mid: str, role: str | None = None) -> dict:
    m = get(p, mid)
    if role is None:
        if m["to"] == "all":
            raise MailError(f"{mid} went to all: say who read it with --as ROLE")
        role = m["to"]
    if m["to"] not in (role, "all"):
        raise MailError(f"{mid} is to {m['to']}, not {role}")
    if (mid, role) not in _acks(p):
        append_jsonl(_dir(p) / "acks.jsonl", {"id": mid, "role": role, "ts": now()})
    return m


def since(p: Project, ts: float, frm: str | None = None) -> list[dict]:
    return [m for m in _msgs(p) if m["ts"] >= ts and (frm is None or m["from"] == frm)]


def unread_count(p: Project, role: str) -> int:
    return len(inbox(p, role, unread=True, include_dry=False))


def line(m: dict) -> str:
    from .project import stamp
    return (f"{m['id']} {stamp(m['ts'])[5:16]} {m['from']}->{m['to']} [{m['kind']}] "
            f"{clip(m['text'], 160)}" + (f" (ref {m['ref']})" if m.get("ref") else "")
            + (" (dry)" if m.get("dry") else ""))
