"""Withdraw mis-recorded bench references by number and propagate the impact.

Rules implemented here:

* A reference is withdrawn by its ``ref`` code; withdrawal is idempotent and a
  retry never dispatches duplicate recompute jobs.
* Every score records the reference numbers it used (``pressure_fits.used_refs``).
* Un-borrowed same-profile fittings that used the withdrawn reference are put on
  signing hold and recomputed (empty + loaded) with live references only.
* Same-profile un-borrowed legacy cases whose used references cannot be traced
  (scores without ``used_refs``) are held and recomputed as well.
* A late old scoring job never clears a hold; only the withdrawal-triggered
  recompute task does, after verifying the new provenance.
* Fittings that already have a loan keep their original verdict and loan ticket;
  the withdrawn reference is annotated on the case instead.
* Withdrawal and loan signing serialize on the fitting row lock: whichever
  transaction commits first wins, so a signing that commits first counts as
  already borrowed.
"""
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from core.errors import DomainError
from domain import pressure_review, seat_inventory as inv

RECOMPUTE_KIND = "recompute_after_withdrawal"
CLEARED_BY_WORKER = "recompute-worker"

HOLD_REASON_USED = "reference_withdrawn"
HOLD_REASON_UNKNOWN = "reference_usage_unknown"

NOTE_USED = "withdrawn_reference_used"
NOTE_UNVERIFIED = "withdrawn_reference_unverified"


class WithdrawInput(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class WithdrawalRequest(BaseModel):
    ref: inv.Code
    reason: str | None = Field(default=None, max_length=500)


def _withdrawal_dict(row):
    return {
        "ref": row["ref"],
        "profile": row["profile"],
        "load_state": row["load_state"],
        "reason": row["reason"],
        "withdrawn_by": row["withdrawn_by"],
        "withdrawn_at": row["withdrawn_at"],
    }


def _hold_message(code, reason, refs):
    ref_text = "、".join(refs) if refs else "同艇型历史参考"
    if reason == HOLD_REASON_UNKNOWN:
        return (
            f"配案 {code} 属同艇型未借旧案，查不准历次判分用过哪些参考编号，已停签重算；"
            f"空载与带载均须改用未撤回参考重算后再定。本次撤回参考：{ref_text}。"
        )
    return (
        f"配案 {code} 的判分用过已按编号撤回的台架参考 {ref_text}，配案已停签；"
        f"空载与带载均须用未撤回的参考重算后再定，迟到的旧判分不能解禁。"
    )


def ensure_sign_allowed(conn, code):
    """Gate the pad-signing transaction; raises 409 while a hold is open."""
    hold = conn.execute(
        "SELECT * FROM fitting_sign_holds WHERE fitting=%s AND cleared_at IS NULL FOR UPDATE",
        (code,),
    ).fetchone()
    if hold is None:
        return None
    refs = list(hold["withdrawn_refs"] or [])
    raise DomainError(
        409,
        _hold_message(code, hold["reason"], refs),
        code="SIGN_SUSPENDED",
        details={
            "fitting": code,
            "reason": hold["reason"],
            "withdrawn_refs": refs,
            "hold_opened_at": hold["opened_at"],
        },
    )


def enqueue_recompute(conn, code, ref=None):
    """Enqueue one coalesced recompute job per fitting.

    The partial unique index on ``jobs.dedup_key`` for queued rows is the hard
    guarantee; the pre-select gives callers the existing job without relying on
    the exception path.
    """
    key = f"recompute:{code}"
    existing = conn.execute(
        "SELECT id, status FROM jobs WHERE dedup_key=%s AND status='queued' "
        "ORDER BY id LIMIT 1",
        (key,),
    ).fetchone()
    if existing is not None:
        return {"id": existing["id"], "status": existing["status"], "deduped": True}
    try:
        with conn.transaction():
            job = conn.execute(
                "INSERT INTO jobs (kind, payload, dedup_key) VALUES (%s, %s, %s) "
                "RETURNING id, kind, status",
                (RECOMPUTE_KIND, Jsonb({"code": code, "ref": ref}), key),
            ).fetchone()
    except UniqueViolation:
        row = conn.execute(
            "SELECT id, status FROM jobs WHERE dedup_key=%s AND status='queued' "
            "ORDER BY id LIMIT 1",
            (key,),
        ).fetchone()
        return {"id": row["id"], "status": row["status"], "deduped": True}
    return {"id": job["id"], "status": job["status"], "deduped": False}


def _add_borrowed_note(conn, code, ref_code, ref_row, used, actor):
    kind = NOTE_USED if used is not None else NOTE_UNVERIFIED
    ticket = conn.execute(
        "SELECT ticket FROM pad_loans WHERE fitting=%s", (code,)
    ).fetchone()
    ticket_text = ticket["ticket"] if ticket else "?"
    if used is not None:
        note = (
            f"参考 {ref_code}（{ref_row['profile']}/{ref_row['load_state']}）已按编号撤回；"
            f"本配案在撤回前已借（借单 {ticket_text}），保留原判与借单，仅注明撤回的参考，不重算。"
        )
    else:
        note = (
            f"参考 {ref_code}（{ref_row['profile']}/{ref_row['load_state']}）已按编号撤回；"
            f"本配案已借（借单 {ticket_text}），其历史判分未能逐号核实，保留原判与借单并注明该撤回参考。"
        )
    conn.execute(
        "INSERT INTO fitting_reference_notes (fitting, ref, kind, note, created_by) "
        "VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (fitting, ref) DO NOTHING",
        (code, ref_code, kind, note, actor),
    )
    return {
        "fitting": code,
        "classification": "borrowed_kept",
        "reason": "already_borrowed",
        "usage_known": used is not None,
        "loan_ticket": ticket_text,
        "withdrawn_refs": [ref_code],
        "message": note,
    }


def _open_or_merge_hold(conn, code, reason, ref_code, actor):
    hold = conn.execute(
        "SELECT * FROM fitting_sign_holds WHERE fitting=%s FOR UPDATE", (code,)
    ).fetchone()
    if hold is None:
        refs = [ref_code]
        conn.execute(
            "INSERT INTO fitting_sign_holds (fitting, reason, withdrawn_refs, detail, opened_by) "
            "VALUES (%s, %s, %s, %s, %s)",
            (code, reason, refs, Jsonb({"withdrawn_refs": refs}), actor),
        )
        return refs, True
    refs = list(dict.fromkeys([*(hold["withdrawn_refs"] or []), ref_code]))
    merged_reason = hold["reason"]
    if hold["reason"] == HOLD_REASON_UNKNOWN and reason == HOLD_REASON_USED:
        merged_reason = HOLD_REASON_USED
    conn.execute(
        "UPDATE fitting_sign_holds SET reason=%s, withdrawn_refs=%s, detail=%s, "
        "cleared_at=NULL, cleared_by=NULL WHERE fitting=%s",
        (merged_reason, refs, Jsonb({"withdrawn_refs": refs}), code),
    )
    return refs, False


def sweep_profile(conn, ref_row, actor):
    """Find every same-profile fitting and classify its impact."""
    ref_code = ref_row["ref"]
    profile = ref_row["profile"]
    # Lock the whole candidate set in code order so concurrent withdrawal and
    # loan transactions serialize on the same fitting rows without deadlock.
    candidates = conn.execute(
        "SELECT f.code, f.phase FROM seat_fittings f "
        "JOIN rental_hulls h ON h.code = f.hull "
        "WHERE h.profile = %s ORDER BY f.code FOR UPDATE OF f",
        (profile,),
    ).fetchall()

    impacts = []
    for candidate in candidates:
        code = candidate["code"]
        phase = candidate["phase"]
        loan = conn.execute(
            "SELECT ticket FROM pad_loans WHERE fitting=%s", (code,)
        ).fetchone()
        used = conn.execute(
            "SELECT 1 FROM pressure_fits WHERE fitting=%s AND %s = ANY(used_refs) LIMIT 1",
            (code, ref_code),
        ).fetchone()

        if loan is not None:
            impacts.append(_add_borrowed_note(conn, code, ref_code, ref_row, used, actor))
            continue

        score_info = conn.execute(
            "SELECT count(*) AS total, "
            "count(*) FILTER (WHERE coalesce(array_length(used_refs, 1), 0) > 0) AS tracked "
            "FROM pressure_fits WHERE fitting=%s",
            (code,),
        ).fetchone()

        if used is not None:
            reason = HOLD_REASON_USED
        elif score_info["total"] > 0 and score_info["tracked"] == 0:
            # 同艇型未借旧案：判分存在但查不准用过哪些参考。
            reason = HOLD_REASON_UNKNOWN
        elif phase == "queued":
            # 旧判分任务已派出但结果未落地，撤回先于判分完成：其所用参考
            # 无法溯源，一律停签并由撤回重算取代，迟到的旧判分不能解禁。
            reason = HOLD_REASON_UNKNOWN
        else:
            # 从未判分或判分溯源明确且未使用该参考：不受影响。
            continue

        refs, _created = _open_or_merge_hold(conn, code, reason, ref_code, actor)
        job = enqueue_recompute(conn, code, ref_code)
        impacts.append({
            "fitting": code,
            "classification": "suspended",
            "reason": reason,
            "usage_known": used is not None,
            "loan_ticket": None,
            "withdrawn_refs": refs,
            "recompute_job": job,
            "message": _hold_message(code, reason, refs),
        })
    return impacts


def impact_report(conn, ref_code):
    """Rebuild the impact summary for an already-withdrawn reference (retry)."""
    impacts = []
    notes = conn.execute(
        "SELECT n.*, l.ticket FROM fitting_reference_notes n "
        "LEFT JOIN pad_loans l ON l.fitting = n.fitting "
        "WHERE n.ref=%s ORDER BY n.id",
        (ref_code,),
    ).fetchall()
    for note in notes:
        impacts.append({
            "fitting": note["fitting"],
            "classification": "borrowed_kept",
            "reason": "already_borrowed",
            "usage_known": note["kind"] == NOTE_USED,
            "loan_ticket": note["ticket"],
            "withdrawn_refs": [ref_code],
            "message": note["note"],
        })
    holds = conn.execute(
        "SELECT * FROM fitting_sign_holds WHERE %s = ANY(withdrawn_refs) ORDER BY fitting",
        (ref_code,),
    ).fetchall()
    for hold in holds:
        if hold["cleared_at"] is not None:
            classification = "recomputed"
            reason = hold["reason"]
            message = f"配案 {hold['fitting']} 已用未撤回参考完成重算，停签已解除。"
            job = None
        else:
            classification = "suspended"
            reason = hold["reason"]
            message = _hold_message(hold["fitting"], hold["reason"], list(hold["withdrawn_refs"] or []))
            job_row = conn.execute(
                "SELECT id, status FROM jobs WHERE dedup_key=%s AND status='queued' "
                "ORDER BY id LIMIT 1",
                (f"recompute:{hold['fitting']}",),
            ).fetchone()
            job = {"id": job_row["id"], "status": job_row["status"], "deduped": True} if job_row else None
        impacts.append({
            "fitting": hold["fitting"],
            "classification": classification,
            "reason": reason,
            "usage_known": reason == HOLD_REASON_USED,
            "loan_ticket": None,
            "withdrawn_refs": list(hold["withdrawn_refs"] or []),
            "recompute_job": job,
            "message": message,
        })
    return impacts


def withdraw(conn, ref_code, actor, reason=None):
    ref = conn.execute(
        "SELECT ref, profile, load_state, meter_points FROM pressure_references "
        "WHERE ref=%s FOR UPDATE",
        (ref_code,),
    ).fetchone()
    if ref is None:
        raise DomainError(404, f"台架参考编号 {ref_code} 未登记，无法撤回")

    ledger = conn.execute(
        "SELECT * FROM reference_withdrawals WHERE ref=%s", (ref_code,)
    ).fetchone()
    if ledger is not None:
        # Retry of the same withdrawal: return the settled state and never
        # dispatch recompute jobs again.
        return {
            "ref": ref_code,
            "withdrawn": True,
            "retried": True,
            "withdrawal": _withdrawal_dict(ledger),
            "impacts": impact_report(conn, ref_code),
        }

    conn.execute(
        "INSERT INTO reference_withdrawals (ref, profile, load_state, reason, withdrawn_by) "
        "VALUES (%s, %s, %s, %s, %s)",
        (ref_code, ref["profile"], ref["load_state"], reason, actor),
    )
    impacts = sweep_profile(conn, ref, actor)
    ledger = conn.execute(
        "SELECT * FROM reference_withdrawals WHERE ref=%s", (ref_code,)
    ).fetchone()
    return {
        "ref": ref_code,
        "withdrawn": True,
        "retried": False,
        "withdrawal": _withdrawal_dict(ledger),
        "impacts": impacts,
        "counts": {
            "suspended": sum(1 for item in impacts if item["classification"] == "suspended"),
            "borrowed_kept": sum(1 for item in impacts if item["classification"] == "borrowed_kept"),
        },
    }


def recompute(conn, code):
    """Worker entry point: recompute both states with live refs and clear holds."""
    fitting = inv.load(conn, code, lock=True)
    loan = conn.execute(
        "SELECT ticket FROM pad_loans WHERE fitting=%s", (code,)
    ).fetchone()
    if loan is not None:
        # Already-borrowed cases keep the original verdict and loan order.
        raise DomainError(409, f"配案 {code} 已借（借单 {loan['ticket']}），保留原判与借单，不执行撤回重算")

    hold = conn.execute(
        "SELECT * FROM fitting_sign_holds WHERE fitting=%s FOR UPDATE", (code,)
    ).fetchone()

    states = pressure_review.score_fitting(conn, fitting)
    used_refs = sorted({ref for state in states for ref in (state["used_refs"] or [])})

    # Provenance guard: a recompute that still touches a withdrawn reference must
    # never clear the hold (this also rejects any stale/old scoring path).
    stale = conn.execute(
        "SELECT ref FROM reference_withdrawals WHERE ref = ANY(%s) ORDER BY ref",
        (used_refs,),
    ).fetchall()
    if stale:
        stale_refs = ", ".join(row["ref"] for row in stale)
        raise DomainError(409, f"撤回重算结果仍使用已撤回参考：{stale_refs}")
    if len(states) != 2:
        raise DomainError(409, "撤回重算必须同时具备空载与带载两组判分")

    cleared = False
    if hold is not None and hold["cleared_at"] is None:
        conn.execute(
            "UPDATE fitting_sign_holds SET cleared_at=now(), cleared_by=%s WHERE fitting=%s",
            (CLEARED_BY_WORKER, code),
        )
        cleared = True
    return {"code": code, "hold_cleared": cleared, "used_refs": used_refs, "states": states}


def signing_view(conn, code, loan=None):
    """Reason reported by the fitting (配案) interface."""
    if loan is None:
        loan = conn.execute(
            "SELECT * FROM pad_loans WHERE fitting=%s", (code,)
        ).fetchone()
    hold = conn.execute(
        "SELECT * FROM fitting_sign_holds WHERE fitting=%s AND cleared_at IS NULL", (code,)
    ).fetchone()
    notes = conn.execute(
        "SELECT * FROM fitting_reference_notes WHERE fitting=%s ORDER BY id", (code,)
    ).fetchall()

    if hold is not None:
        refs = list(hold["withdrawn_refs"] or [])
        view = {
            "state": "suspended",
            "reason": hold["reason"],
            "message": _hold_message(code, hold["reason"], refs),
            "withdrawn_refs": refs,
            "hold": hold,
            "annotations": notes,
        }
    elif notes:
        refs = sorted({note["ref"] for note in notes})
        ticket = loan["ticket"] if loan else None
        view = {
            "state": "borrowed_affected",
            "reason": "already_borrowed",
            "message": (
                f"配案 {code} 受参考撤回影响，但已借配案保留原判与借单"
                f"（借单 {ticket or '?'}）；已注明撤回参考：{'、'.join(refs)}。"
            ),
            "withdrawn_refs": refs,
            "hold": None,
            "annotations": notes,
        }
    elif loan is not None:
        view = {
            "state": "loaned",
            "reason": None,
            "message": f"配案 {code} 已签垫借出（借单 {loan['ticket']}）。",
            "withdrawn_refs": [],
            "hold": None,
            "annotations": [],
        }
    else:
        view = {
            "state": "normal",
            "reason": None,
            "message": None,
            "withdrawn_refs": [],
            "hold": None,
            "annotations": [],
        }
    return view
