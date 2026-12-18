"""Fixture test: done card + commit retires its lesson; done card w/o commit waits; exposures print."""
import json, sys, tempfile, time, io, contextlib
from pathlib import Path
sys.path.insert(0, "/home/chris/.hermes/scripts")
import lesson_sync as ls
kb = ls.kb

tmp = Path(tempfile.mkdtemp())
ls.REPORTS = tmp / "rep"; ls.STATE = ls.REPORTS / "weekly-state.json"
ls.BASKET = tmp / "basket"
conn = kb.connect(tmp / "k.db")
now = int(time.time())
def lesson(txt):
    return ls.insert(conn, lesson=txt, error_text="boom failure x", created_by="t", active=True,
                     applicability="x", source="fx", extra={})
a, b = lesson("fixture lesson committed"), lesson("fixture lesson unlanded")
conn.execute("UPDATE task_lessons SET created_at=?", (now - 8000,))
for tid, res in (("t_aaaa0001", "Fixed in commit 1ddf9d2 and tested."),
                 ("t_bbbb0002", "Drafted the change; it isn't live.")):
    conn.execute("INSERT INTO tasks (id,title,status,created_at,completed_at,result) VALUES (?,?,?,?,?,?)",
                 (tid, "fx", "done", now - 9999, now - 5000, res))
for lid in (a, b):
    for i in range(3):
        subj = f"t_subj{lid}{i % 2}"
        conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                     (subj, "repair_started", json.dumps({"subject_id": subj, "cause": "boom failure x",
                      "matched_lessons": [lid]}), now - 3000 + i))
conn.commit()
ls.open_card = lambda *a, **k: "t_fake0000"
st = {"carded": {str(a): "t_aaaa0001", str(b): "t_bbbb0002"}}
ls.REPORTS.mkdir(parents=True); ls.STATE.write_text(json.dumps(st))
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ls.cmd_weekly(conn)
out = buf.getvalue()
ra = conn.execute("SELECT retired_at, retired_reason FROM task_lessons WHERE id=?", (a,)).fetchone()
rb = conn.execute("SELECT retired_at FROM task_lessons WHERE id=?", (b,)).fetchone()
assert ra["retired_at"] and ra["retired_reason"] == "mechanism:t_aaaa0001", dict(ra)
assert rb["retired_at"] is None
assert f"Fix waiting to go live (nothing staged in skill-basket): #{b}" in out
assert "Turned into automatic fixes: 1." in out, out
assert "## Exposures vs repeats" in out and f"#{a} exposures 3, repeats 1" in out, out
print("PASS")
# recurrence: two same-signature repairs after retirement -> one follow-up card, key lesson-recur-<id>
keys = []
ls.open_card = lambda title, body, key: keys.append(key) or "t_fake0001"
# single event matching by BOTH lesson id and signature must count once (< RECUR_MIN)
conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
             ("t_one", "repair_started", json.dumps({"cause": "boom failure x", "matched_lessons": [a]}),
              int(time.time()) + 4))
conn.commit(); time.sleep(1)
with contextlib.redirect_stdout(io.StringIO()):
    ls.cmd_weekly(conn, dry_run=False)
assert not keys, keys
print("PASS single-event")
for i in range(2):
    conn.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                 ("t_new", "repair_started", json.dumps({"cause": "boom failure x", "matched_lessons": []}),
                  int(time.time()) + 5 + i))
conn.commit()
time.sleep(1)
with contextlib.redirect_stdout(io.StringIO()) as b2:
    ls.cmd_weekly(conn, dry_run=False)
assert f"lesson-recur-{a}" in keys, keys
print("PASS recur")

# --- t_30a120e5 repair 1: retirement independent of hit threshold; stale record; signature required
conn2 = kb.connect(tmp / "k2.db")
def lesson2(txt, err):
    return ls.insert(conn2, lesson=txt, error_text=err, created_by="t", active=True,
                     applicability="x", source="fx", extra={})
c, d = lesson2("two-exposure committed", "alpha failure q"), lesson2("stale persisted done", "beta failure r")
conn2.execute("UPDATE task_lessons SET created_at=?", (now - 8000,))
for tid, res in (("t_cccc0003", "Fixed in commit 2aaf9d2 and tested."), ("t_dddd0004", "Drafted; not live.")):
    conn2.execute("INSERT INTO tasks (id,title,status,created_at,completed_at,result) VALUES (?,?,?,?,?,?)",
                  (tid, "fx", "done", now - 9999, now - 5000, res))
for lid in (c, d):  # only TWO exposures (< HOOK_THRESHOLD)
    for i in range(2):
        conn2.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                      (f"t_s{lid}{i}", "repair_started", json.dumps({"cause": "x", "matched_lessons": [lid]}), now - 3000 + i))
conn2.commit()
ls.STATE.write_text(json.dumps({"carded": {str(c): "t_cccc0003", str(d): "t_dddd0004"}}))
with contextlib.redirect_stdout(io.StringIO()):
    ls.cmd_weekly(conn2)
assert conn2.execute("SELECT retired_at FROM task_lessons WHERE id=?", (c,)).fetchone()[0], "two-exposure live fix not retired"
assert conn2.execute("SELECT retired_at FROM task_lessons WHERE id=?", (d,)).fetchone()[0] is None, "stale done record retired without live evidence"
print("PASS two-exposure retire + stale record")
# id match with a DIFFERENT signature must not count toward recurrence
keys.clear()
for i in range(2):
    conn2.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                  (f"t_o{i}", "repair_started", json.dumps({"cause": "totally different error zzz", "matched_lessons": [c]}),
                   int(time.time()) + 5 + i))
conn2.commit(); time.sleep(1)
with contextlib.redirect_stdout(io.StringIO()):
    ls.cmd_weekly(conn2)
assert not keys, keys
print("PASS id-match-different-signature")

# --- report reconciliation: repeating-lesson counters cover only the repeating population;
# below-threshold carded lessons are reported on their own line (verifier t_9ed0d760 / t_b6d700e9).
import re
ls.STATE.write_text(json.dumps({"carded": {str(d): "t_dddd0004"}}))  # d: 2 exposures, done card, not live
buf3 = io.StringIO()
with contextlib.redirect_stdout(buf3):
    ls.cmd_weekly(conn2, dry_run=True)
o = buf3.getvalue()
num = lambda pat: int(re.search(pat, o).group(1))
rep = num(r"lessons repeating \(3\+ repairs in 90 days\): (\d+)")
parts = sum(num(p) for p in (r"fix live, lessons retired \(of these\): (\d+)", r"fix waiting to go live \(card done, not applied\): (\d+)",
            r"fix card open: (\d+)", r"fix card closed without a fix: (\d+)", r"fix cards opened this run: (\d+)",
            r"still written only, no fix card yet: (\d+)"))
assert rep == parts == 0, (rep, parts, o)   # 0 repeating -> nothing counted among them
assert "below the repeat threshold" in o and "waiting 1" in o, o
print("PASS report reconciles with its population")

# --- r4 (verifier t_ae48e304): repeats count without a lesson match; Works keeps waiting lessons
conn4 = kb.connect(tmp / "k4.db")
def lesson4(txt, err):
    return ls.insert(conn4, lesson=txt, error_text=err, created_by="t", active=True,
                     applicability="x", source="fx", extra={})
e, w = lesson4("unmatched repeat", "gamma failure s"), lesson4("ten exposures, fix waiting", "delta failure u")
conn4.execute("UPDATE task_lessons SET created_at=?", (now - 8000,))
conn4.execute("INSERT INTO tasks (id,title,status,created_at,completed_at,result) VALUES (?,?,?,?,?,?)",
              ("t_eeee0005", "fx", "done", now - 9999, now - 5000, "Drafted; not live."))
def repair4(subj, cause, matched, ts):
    conn4.execute("INSERT INTO task_events (task_id,kind,payload,created_at) VALUES (?,?,?,?)",
                  (subj, "repair_started", json.dumps({"subject_id": subj, "cause": cause,
                   "matched_lessons": matched}), ts))
repair4("t_rep", "gamma failure s", [], now - 3100)        # before it was shown: not a repeat
repair4("t_rep", "gamma failure s", [e], now - 3000)       # shown
repair4("t_rep", "gamma failure s", [], now - 2900)        # same failure, no match: repeat 1
repair4("t_rep", "gamma failure s", [e], now - 2800)       # same failure, matched: repeat 2
repair4("t_rep", "unrelated omega crash", [], now - 2700)  # other failure: not a repeat
repair4("t_other", "gamma failure s", [], now - 2600)      # other subject: not a repeat
for i in range(10):
    repair4(f"t_w{i}", "delta failure u", [w], now - 2500 + i)
conn4.commit()
ls.STATE.write_text(json.dumps({"carded": {str(w): "t_eeee0005"}}))
buf4 = io.StringIO()
with contextlib.redirect_stdout(buf4):
    ls.cmd_weekly(conn4, dry_run=True)
o4 = buf4.getvalue()
assert f"#{e} exposures 2, repeats 2:" in o4, o4
assert f"#{w} (t_eeee0005)" in o4 and f"#{w} exposures 10:" in o4.split("## Works")[1], o4
print("PASS unmatched repeat + waiting lesson stays in Works")
