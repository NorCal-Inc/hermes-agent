"""Repair-gate check for Launch Board cards (lesson #1827).

Every repair of a Launch Board card is checked, whatever its failure reason says:
matching verifier wording let a rephrased reason skip the check. It cannot turn its
gate green by correcting text on a row that waits on Christopher: it must name
the row it picked, account for every higher-ranked row, and that row's "Next
real step" must differ from what it was when the repair opened. A row is
eligible only when its whole "Needs Christopher" cell says Nothing or None
(optionally "now"/"needed"); "Nothing until ..." is a dependency, not eligibility.
With no baseline, or no fully readable board, the gate refuses. A board edit
alone never passes: --change must also name a proof file written since the
repair opened ("Proof: /abs/path"), and adding or dropping filler words is not a
new step. That file must be bound to the work: a "Step performed:" line quoting
the repair-start step (the baseline, not the replacement text) and a "Result:"
line saying what came of it; a Result paragraph stating negation or
non-completion anywhere is refused, except a separate "no reply yet" clause. That
is a word list, so wording outside it is still the verifier's to catch.

The gate proves selection, a reworded step and evidence that claims that step.
Whether the claim is true is judged by the independent verifier, whose
card for a Launch Board subject carries ``verifier_brief`` saying so.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Optional

BOARD_PATH = Path(
    "/home/chris/services/life-wiki/vault/Business/Operations/Launch-Board.md"
)
TITLE_PREFIX = "launch board: move the top row"
_HELD_RE = re.compile(r"\bon hold\b|\bdo not work\b", re.IGNORECASE)
# Whole cell, not a prefix: any trailing condition makes the row wait.
_NOTHING_RE = re.compile(
    r"^\W*(nothing|none)(\s+(right\s+)?now|\s+needed|\s+required)?\W*$",
    re.IGNORECASE,
)


# A cell holding only one of these (or no words at all) is not a step.
_NO_STEP = {"", "nothing", "none", "na", "tbd", "todo", "done"}


# The whole Result paragraph is read: a denial in a later clause or line counts.
_DENIED_RE = re.compile(
    r"\b(no|not|never|none|nothing|nobody|nowhere|neither|nor|cannot|without)\b"
    r"|n['\u2019]t\b|\b(didnt|wasnt|werent|couldnt|isnt|hasnt|havent|wont|cant|dont)\b"
    r"|\b(fail(s|ed|ure)?|unable|incomplete|pending|remain(s|ed|ing)?|still|skipped"
    r"|blocked|deferred|postponed|abandoned|aborted|cancell?ed|bounced|rejected"
    r"|declined|refused|will|would|should|tomorrow|later)\b"
    r"|\bun(?!der|ited|ified|ique)\w+(ed|en|ne|nt|de|id)\b"
    r"|(?<![\w.])(0|zero)\s+[a-z]",
    re.IGNORECASE,
)
# The only allowed negatives: a whole clause saying the other side has not answered.
_REPLY_CAVEAT_RE = re.compile(
    r"(^|[;,.(])\s*(no (reply|response|answer)( yet)?"
    r"|not yet (acknowledged|answered)"
    r"|awaiting (a )?(reply|response|answer|acknowledge?ment))"
    r"(?=\s*($|[;,.)]))",
    re.IGNORECASE,
)


def _result_blocks(text: str) -> list:
    """Each "Result:" value with the lines under it, up to a blank or next field."""
    blocks, current = [], None
    for line in text.splitlines():
        value = _field(line, "result")
        if value:
            current = [value[0]]
            blocks.append(current)
        elif not line.strip() or _field(line, "step performed"):
            current = None
        elif current is not None:
            current.append(line)
    return ["\n".join(b) for b in blocks]


def _denies(result: str) -> bool:
    """True when a Result states non-completion, or is only a missing reply."""
    text = re.sub(r"\w+://\S+", "link", result.strip(" *_`"))
    rest = _REPLY_CAVEAT_RE.sub(r"\1", " ".join(text.split("\n")))
    caveat_only = bool(text) and not re.search(r"\w", rest)
    return caveat_only or bool(_DENIED_RE.search(rest))


def _words(cell: str) -> str:
    """Cell text without case, spacing, punctuation or markdown."""
    return "".join(ch for ch in cell.lower() if ch.isalnum())


_FILLER = {"a", "an", "the", "to", "please", "now", "then", "and"}


def _gist(cell: str) -> str:
    """Cell words without filler, so "send the packet" equals "send packet"."""
    return "".join(
        w for w in re.findall(r"[^\W_]+", cell.lower()) if w not in _FILLER
    )


def _field(text: str, label: str) -> list:
    """Values of "label: value" lines, allowing list markers and bold."""
    return re.findall(
        rf"^[ \t>*_#-]*{label}[ \t*_]*:[*_]*(.*)$", text, re.IGNORECASE | re.MULTILINE
    )


def _proof_problem(
    change: str, started_at: Optional[int], step: str, new_step: str,
) -> Optional[str]:
    """Why --change shows no evidence that a step was performed, or None."""
    named = re.search(r"\bproof\s*:\s*(/[^\s;,]+)", change, re.IGNORECASE)
    if named is None:
        return "--change names no 'Proof: /absolute/path' file for the step performed"
    path = Path(named.group(1).rstrip(".)'\"`"))
    try:
        if path.resolve() == BOARD_PATH.resolve():
            return "the board itself is not proof that its step was performed"
        if not path.is_file() or not path.read_bytes().strip():
            return f"proof {path} is not a non-empty file"
        if started_at and path.stat().st_mtime < started_at:
            return f"proof {path} was written before this repair opened"
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return f"proof {path} cannot be read"
    if _gist(step) not in {_gist(v) for v in _field(text, "step performed")}:
        return (
            f"proof {path} has no 'Step performed:' line quoting the repair-start "
            f"step '{step}'"
        )
    results = _field(text, "result")
    if any(_denies(block) for block in _result_blocks(text)):
        return (
            f"proof {path} has a 'Result:' saying '{step}' did not happen (state "
            "only what was done; the one negative allowed is a separate clause "
            "such as 'no reply yet')"
        )
    restated = {_gist(step), _gist(new_step)}
    if not any(
        _words(v) not in _NO_STEP and _gist(v) not in restated for v in results
    ):
        return (
            f"proof {path} has no 'Result:' line saying what came of performing "
            f"'{step}'"
        )
    return None


def _day(cell: str) -> Optional[date]:
    text = cell.strip(" *_`")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def read_rows() -> dict:
    """{rank: {"next", "needs", "moved"}}; {} if any ranked row is unreadable."""
    try:
        text = BOARD_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    rows = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.lstrip().startswith("|") and cells[0].isdigit():
            if len(cells) != 6 or int(cells[0]) in rows:
                return {}  # a silently dropped row could outrank the pick
            rows[int(cells[0])] = {
                "next": cells[3], "needs": cells[4], "moved": cells[5],
            }
    return rows


def snapshot(title: Optional[str]) -> Optional[dict]:
    """Baseline stored on ``repair_started``; None for non-board cards."""
    if not (title or "").strip().lower().startswith(TITLE_PREFIX):
        return None
    # String keys: the payload round-trips through JSON.
    return {str(k): v["next"] for k, v in read_rows().items()} or None


def verifier_brief(title: Optional[str]) -> str:
    """Extra verifier instruction for Launch Board subjects, else "".

    Code cannot read whether a proof file shows real launch work, so the
    verifier is told to, on every such card.
    """
    if TITLE_PREFIX not in (title or "").lower():
        return ""
    return (
        "\n\nLaunch board subject: open each file named after `Proof:` in the "
        "subject's recorded changes and evidence. Answer FAIL unless its content "
        "shows the picked row's Next real step being performed. Here "
        '"Next real step" means the repair-start step: the board text when the '
        "repair opened (the `launch_board` baseline in the subject's events), "
        "not replacement text written since. A `Step performed:` line only "
        "claims it; check the `Result:` is real output of that step. A reworded board "
        "cell, a status or count correction, or an unrelated file is not "
        "performance. If the board says no row is eligible, check that claim "
        "against every row instead."
    )


def problem(
    title: Optional[str], change: str,
    baseline: Optional[dict], started_at: Optional[int],
) -> Optional[str]:
    """Why this repair may not pass its gate, or None."""
    if not (title or "").strip().lower().startswith(TITLE_PREFIX):
        return None
    head = "this Launch Board repair is not proven to have advanced an eligible row: "
    rows = read_rows()
    if not rows:
        return (
            f"{head}the board at {BOARD_PATH} could not be fully read (every "
            "ranked row needs six cells and a unique rank). Fix the board and "
            "re-run the gate."
        )
    how = (
        " Re-pick the highest-ranked row whose next step does not wait on "
        "Christopher, do it, update its Next real step and Last moved, and put "
        "in --change: 'Picked row N. row K waits: <what it waits on>;' for each "
        "higher rank K, plus 'Proof: /absolute/path' to output from performing "
        "the step (rewording the board is not performing it). That file needs a "
        "'Step performed: <the row's Next real step as the repair opened>' line "
        "and a 'Result: <what came of it>' line."
    )
    waits = {
        int(m.group(1))
        for m in re.finditer(r"\brow (\d+) waits\s*:\s*[^\s;]", change, re.IGNORECASE)
    }
    # A row the board itself marks as needing nothing cannot be declared waiting.
    false_waits = sorted(
        k for k in waits if k in rows and _NOTHING_RE.search(rows[k]["needs"])
    )
    picked = re.search(r"\bpicked row (\d+)\b", change, re.IGNORECASE)
    if picked is None:
        if re.search(r"\bno eligible row\b", change, re.IGNORECASE):
            missing = sorted(set(rows) - waits)
            if not missing and not false_waits:
                return None
            return (
                f"{head}'no eligible row' needs a 'row K waits: ...' entry for "
                f"every row (missing {missing}, board says Nothing for {false_waits})."
                + how
            )
        return head + "--change names no picked row." + how
    n = int(picked.group(1))
    if n not in rows:
        return f"{head}row {n} is not on the board." + how
    if _HELD_RE.search(rows[n]["needs"]):
        return f"{head}row {n} is on hold." + how
    # Eligible only when the board itself says so; any other cell is a pending
    # ask. A stale cell has to be corrected on the board first.
    if not _NOTHING_RE.search(rows[n]["needs"]):
        return (
            f"{head}row {n} waits on Christopher (Needs Christopher does not "
            "say only Nothing or None)." + how
        )
    missing = sorted(k for k in rows if k < n and k not in waits)
    skipped = [k for k in false_waits if k < n]
    if missing or skipped:
        return (
            f"{head}higher-ranked rows not accounted for {missing}; board says "
            f"Nothing is needed for {skipped}." + how
        )
    if not baseline or str(n) not in baseline:
        return (
            f"{head}no repair-start baseline for row {n}, so movement cannot "
            "be shown. The current board is now the baseline: advance the row "
            "and re-run the gate." + how
        )
    step = rows[n]["next"]
    if _words(step) in _NO_STEP or _NOTHING_RE.search(step):
        return f"{head}row {n}'s Next real step is blank or a placeholder." + how
    if _gist(baseline[str(n)]) == _gist(step):
        return (
            f"{head}row {n}'s Next real step is unchanged since the repair "
            "opened (correcting status or counts is not advancement)." + how
        )
    moved = _day(rows[n]["moved"])
    if moved is None or moved > date.today():
        return f"{head}row {n}'s Last moved is not a real YYYY-MM-DD date up to today." + how
    if started_at and moved < date.fromtimestamp(started_at):  # noqa: DTZ012
        day = date.fromtimestamp(started_at).isoformat()  # noqa: DTZ012
        return f"{head}row {n}'s Last moved is older than {day}." + how
    unproven = _proof_problem(change, started_at, baseline[str(n)], step)
    if unproven:
        return f"{head}{unproven}." + how
    return None
