"""INC-2026-11-27-01: no task-record free text may reach the shared startup payload."""
import sqlite3
import time

from test_boot_context_kanban_pin import _BootCopy, _board, _continuity


def test_task_free_text_never_reaches_the_payload(tmp_path):
    boot = _BootCopy(tmp_path)
    _board(boot.default_db, "t_running0", "SENTINEL-TITLE-RUNNING")
    old = int(time.time()) - 30 * 86400
    con = sqlite3.connect(boot.default_db)
    con.execute("UPDATE tasks SET body='SENTINEL-BODY', last_failure_error='SENTINEL-FAILURE'")
    # Old archived card: outside every window, reachable only through a link.
    con.execute(
        "INSERT INTO tasks (id,title,assignee,status,created_at) VALUES (?,?,?,?,?)",
        ("t_archived", "SENTINEL-TITLE-ARCHIVED", "default", "archived", old),
    )
    con.execute("INSERT INTO task_links VALUES ('t_archived','t_running0')")
    for run, task, summary, error in (
        (1, "t_running0", "SENTINEL-SUMMARY-RUNNING", "SENTINEL-ERROR-RUNNING"),
        (2, "t_archived", "FAIL SENTINEL-SUMMARY-ARCHIVED", "SENTINEL-ERROR-ARCHIVED"),
    ):
        con.execute(
            "INSERT INTO task_runs (id,task_id,status,outcome,summary,error) VALUES (?,?,?,?,?,?)",
            (run, task, "done", "completed", summary, error),
        )
    con.commit()
    con.close()

    payload = boot.run(pin=None)
    body = _continuity(payload)

    assert "SENTINEL" not in payload, body
    assert "t_running0 | RUNNING" in body, body
    assert "t_archived | FAILED_VERIFICATION" in body, body
    assert "latest_run=id:2" in body, body
    assert "t_archived -> t_running0" in body, body
