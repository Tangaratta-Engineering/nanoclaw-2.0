#!/usr/bin/env python3
"""Pain and medication diary CLI. See SKILL.md. Times are Sydney time unless DIARY_TZ is set."""
import argparse
import datetime as dt
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_core as c  # noqa: E402


def when(a, ref):
    t, note = c.parse_when(getattr(a, "at", None) or "now", ref)
    return t, note


def person(a, need_meds=True):
    """(key or None for the default person, display name, that person's drugs or None).

    Without --person nothing but the default person's own files is touched (meds.json only if needed)."""
    if getattr(a, "person", None) is None:
        return None, None, (c.load_meds(a.meds) if need_meds else None)
    return c.resolve_person(c.load_config(a.meds), a.person)


def cmd_now(a, ref):
    return f"{ref:%A %d %B %Y %H:%M} ({ref:%Z}, {ref.isoformat(timespec='seconds')})"


def cmd_log(a, ref):
    key, disp, _ = person(a, need_meds=False)
    t, note = when(a, ref)
    rec = {"kind": "pain" if a.severity is not None else "note", "at": t.isoformat(timespec="minutes")}
    for k in ("severity", "location", "character", "onset", "duration", "text", "helped", "not_helped", "trigger", "red_flags", "plan"):
        v = getattr(a, k)
        if k == "severity" and v is not None and v == int(v):
            v = int(v)
        if v is not None:
            rec[k] = v
    if a.severity is not None and not 0 <= a.severity <= 10:
        raise ValueError("severity must be 0-10")
    c.append(rec, key)
    out = f"Logged {rec['kind']}{for_(key, disp)} at {c.fmt(t)}" + (f" severity {rec['severity']}/10" if a.severity is not None else "") + f" (id {rec['id']})"
    return out + (f"\nNote: {note}" if note else "")


def for_(key, disp):
    return f" for {disp or key}" if key is not None else ""


_LIMIT_KEYS = ("per_dose_max_mg", "min_interval_h", "max_24h_mg", "max_24h_units")


def _has_limit(cfg):
    return bool(cfg.get("stopped")) or any(cfg.get(k) is not None for k in _LIMIT_KEYS)


def need_limits(key, disp, drug, meds):
    """A non-default person never gets a dose logged or checked without real limits for it (and its ingredients)."""
    if key is None:
        return

    def refuse(what):
        raise ValueError(f"no limits set for {disp or key} and {what}: ask George to set them; children's doses depend on weight and age")
    if drug not in meds:
        refuse(drug)
    cfg = meds[drug]
    groups = list((cfg.get("counts_as") or {}))
    for g in groups:
        if g not in meds:
            refuse(g)
    if not _has_limit(cfg) and not any(_has_limit(meds[g]) for g in groups):
        refuse(drug)


def report(before, after, meds):
    """Findings the new entry introduced (on itself or on an existing dose it now crowds), breaches first."""
    known = {(f[0], f[2]) for f in c.evaluate(before, meds)}
    fresh = [f for f in c.evaluate(after, meds) if (f[0], f[2]) not in known]
    return [f"{sev.upper()}: {msg}" for sev in ("breach", "warning", "note") for _, _, msg, s in fresh if s == sev]


def cmd_dose(a, ref):
    key, disp, meds = person(a)
    need_limits(key, disp, a.drug.lower(), meds)
    t, note = when(a, ref)
    rec = c.make_dose(a.drug.lower(), meds, mg=a.mg, units=a.units, at=t, ref=ref)
    if a.note:
        rec["text"] = a.note
    before = c.doses(c.load(key))
    c.append(rec, key)
    ds = c.doses(c.load(key))
    lines = report(before, ds, meds)
    head = f"Logged {rec['drug']} {rec['mg']:g} mg{for_(key, disp)} at {c.fmt(t)} (id {rec['id']})"
    out = lines + [head] + ([f"Note: {note}"] if note else []) + c.status(ds, meds, ref)
    return "\n".join(out)


def cmd_check(a, ref):
    """What would happen if a dose were taken now (or at --at)? Nothing is recorded."""
    key, disp, meds = person(a)
    need_limits(key, disp, a.drug.lower(), meds)
    t, _ = when(a, ref)
    ds = c.doses(c.load(key))
    cand = dict(c.make_dose(a.drug.lower(), meds, mg=a.mg, units=a.units, at=t, ref=ref), id="candidate")
    cand["t"] = t
    fs = [f for f in c.evaluate(ds + [cand], meds) if f[0] == "candidate"]
    if any(f[3] == "breach" for f in fs):
        lines = [f"NOT ALLOWED{for_(key, disp)}: {m}" for _, _, m, s in fs if s == "breach"]
        nxt = c.next_allowed(a.drug.lower(), meds, ds, ref, mg=cand["mg"])
        lines.append("Earliest allowed: " + (c.fmt(nxt) if nxt else "not within 72 h"))
        return "\n".join(lines)
    return f"OK: {cand['drug']} {cand['mg']:g} mg{for_(key, disp)} at {c.fmt(t)} is within the limits on file." + "".join(f"\nNOTE: {m}" for _, _, m, s in fs)


def cmd_status(a, ref):
    key, disp, meds = person(a)
    head = [f"{disp or key}'s medication status"] if key is not None else []
    return "\n".join(head + c.status(c.doses(c.load(key)), meds, ref))


def cmd_amend(a, ref):
    key, disp, _ = person(a, need_meds=False)
    recs = {r["id"]: r for r in c.load(key)}
    if a.id not in recs:
        hint = "; it belongs to another person: pass --person" if c.other_people_with(a.id, key) else ""
        raise ValueError(f"no entry {a.id}" + (f" for {disp or key}" if key is not None else "") + hint)
    fields = {}
    if a.at:
        fields["at"] = c.parse_when(a.at, ref)[0].isoformat(timespec="minutes")
    for k in ("severity", "mg", "units", "location", "text"):
        v = getattr(a, k)
        if v is not None:
            fields[k] = v
    if a.void:
        fields["voided"] = True
    if not fields:
        raise ValueError("nothing to change")
    c.append({"kind": "amend", "amends": a.id, "fields": fields, "reason": a.reason or ""}, key)
    return f"Amended {a.id}: {fields} (original kept in the file)"


def day_key(r):
    return dt.datetime.fromisoformat(r["at"]).astimezone(c.TZ).date()


def cmd_render(a, ref):
    key, disp, _ = person(a, need_meds=False)
    recs = sorted(c.load(key), key=lambda r: r["at"])
    since = ref.date() - dt.timedelta(days=a.days - 1)
    if a.date:
        since, until = dt.date.fromisoformat(a.date), dt.date.fromisoformat(a.date)
    else:
        until = ref.date()
    recs = [r for r in recs if since <= day_key(r) <= until]
    if not recs:
        return f"No entries for {disp or key} in that range." if key is not None else "No entries in that range."
    out, cur = [], None
    for r in recs:
        d = day_key(r)
        if d != cur:
            out.append(f"\n## {d:%A %d %B %Y}")
            cur = d
        t = dt.datetime.fromisoformat(r["at"]).astimezone(c.TZ).strftime("%H:%M")
        if r["kind"] == "dose":
            out.append(f"- **{t} — medication:** {r['drug']} {r['mg']:g} mg" + (f" ({r['text']})" if r.get("text") else ""))
        else:
            bits = [f"- **{t} — {'pain' if r['kind'] == 'pain' else 'note'}:**"]
            if r.get("severity") is not None:
                bits.append(f"{r['severity']}/10")
            for k, label in (("location", "location"), ("character", "character"), ("onset", "onset"), ("duration", "duration"), ("text", ""), ("helped", "helped"), ("not_helped", "didn't help"), ("trigger", "trigger"), ("red_flags", "red flags"), ("plan", "plan")):
                if r.get(k):
                    bits.append(f"{label + ': ' if label else ''}{r[k]}")
            out.append(" ".join(bits))
    body = "\n".join(out).strip()
    return f"# {disp or key}'s pain and medication diary\n\n{body}" if key is not None else body


def cmd_export(a, ref):
    key, disp, meds = person(a)
    recs = [r for r in c.load(key) if dt.date.fromisoformat(a.start) <= day_key(r) <= dt.date.fromisoformat(a.end)]
    pains = [r for r in recs if r["kind"] == "pain" and r.get("severity") is not None]
    ds = c.doses(c.load(key))
    mine = {r["id"] for r in recs}
    lines = [f"Clinician summary{for_(key, disp)} {a.start} to {a.end}", f"Entries: {len(recs)}; pain entries: {len(pains)}"]
    days = {}
    for r in pains:
        days.setdefault(day_key(r), []).append(r["severity"])
    for d in sorted(days):
        lines.append(f"- {d:%a %d %b}: max {max(days[d])}/10 ({len(days[d])} entries)")
    totals = {}
    for d in ds:
        if d["id"] in mine:
            totals[d["drug"]] = totals.get(d["drug"], 0) + d["mg"]
    lines.append("Medication totals: " + ("; ".join(f"{k} {v:g} mg" for k, v in sorted(totals.items())) or "none logged"))
    breaches = [f for f in c.evaluate(ds, meds) if f[3] == "breach" and f[0] in mine]
    lines.append("Limit breaches: " + ("none" if not breaches else ""))
    lines += [f"- {m}" for _, _, m, _ in breaches]
    return "\n".join(lines)


def build():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ref", help="ISO time to treat as 'now' (e.g. the time George's message arrived)")
    ap.add_argument("--meds", help="path to meds.json (default: <data dir>/meds.json)")
    ap.add_argument("--person", help="whose diary (default: the default person); accepted before or after the sub-command")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser

    def add_parser(name):
        sp = add(name)
        sp.add_argument("--person", default=argparse.SUPPRESS, help=argparse.SUPPRESS)  # don't clobber a top-level value
        return sp
    sub.add_parser = add_parser
    sub.add_parser("now")
    s = sub.add_parser("log")
    s.add_argument("--at"); s.add_argument("--severity", type=float)
    for k in ("location", "character", "onset", "duration", "text", "helped", "not-helped", "trigger", "red-flags", "plan"):
        s.add_argument("--" + k)
    for n in ("dose", "check"):
        s = sub.add_parser(n)
        s.add_argument("--drug", required=True); s.add_argument("--mg", type=float); s.add_argument("--units", type=float); s.add_argument("--at")
        if n == "dose":
            s.add_argument("--note")
    sub.add_parser("status")
    s = sub.add_parser("amend")
    s.add_argument("id"); s.add_argument("--at"); s.add_argument("--severity", type=float); s.add_argument("--mg", type=float); s.add_argument("--units", type=float)
    s.add_argument("--location"); s.add_argument("--text"); s.add_argument("--void", action="store_true"); s.add_argument("--reason")
    s = sub.add_parser("render")
    s.add_argument("--days", type=int, default=7); s.add_argument("--date")
    s = sub.add_parser("export")
    s.add_argument("--start", required=True); s.add_argument("--end", required=True)
    return ap


COMMANDS = {"now": cmd_now, "log": cmd_log, "dose": cmd_dose, "check": cmd_check, "status": cmd_status, "amend": cmd_amend, "render": cmd_render, "export": cmd_export}


def main(argv=None):
    a = build().parse_args(argv)
    try:
        print(COMMANDS[a.cmd](a, c.now(a.ref)))
        return 0
    except (ValueError, KeyError) as e:
        print(f"diary: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
