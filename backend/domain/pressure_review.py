"""Run both load scenarios with references from the actual hull family."""
from core.errors import DomainError
from core.jobs import enqueue
from domain import kernel_pressure, seat_inventory, static_maps


def queue(conn, row):
    if {trial["load_state"] for trial in static_maps.tests(conn,row["code"])} != {"empty","loaded"}:
        raise DomainError(409,"A fitting requires separate empty and occupied recorded maps")
    conn.execute("UPDATE seat_fittings SET phase='queued' WHERE code=%s",(row["code"],))
    return enqueue(conn,"reconstruct_seat_pressure",{"code":row["code"]})


def live_references(conn, style, name):
    """Current calibration references for one hull profile and load state.

    Withdrawn references stay on file for provenance but never enter a new score.
    """
    return conn.execute(
        "SELECT r.ref, r.meter_points FROM pressure_references r "
        "WHERE r.profile=%s AND r.load_state=%s "
        "AND NOT EXISTS (SELECT 1 FROM reference_withdrawals w WHERE w.ref=r.ref) "
        "ORDER BY r.ref LIMIT 160",
        (style, name),
    ).fetchall()


def score_fitting(conn, fitting):
    """Score both states of a fitting against live references.

    Every pressure_fits row records the exact reference numbers used; the rows are
    upserted so a withdrawal-triggered recompute can replace the old verdict.
    """
    code = fitting["code"]
    style = conn.execute("SELECT profile FROM rental_hulls WHERE code=%s",
                         (fitting["hull"],)).fetchone()["profile"]
    for actual in static_maps.tests(conn, code):
        name = actual["load_state"]
        rows = live_references(conn, style, name)
        projected = kernel_pressure.reconstruct(rows, actual["meter_points"])
        used_refs = [row["ref"] for row in rows]
        conn.execute(
            "INSERT INTO pressure_fits(fitting,load_state,reconstructed,kernel_axes,relative_residual,"
            "maximum_residual,training_digest,used_refs) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (fitting,load_state) DO UPDATE SET "
            "reconstructed=EXCLUDED.reconstructed, kernel_axes=EXCLUDED.kernel_axes, "
            "relative_residual=EXCLUDED.relative_residual, maximum_residual=EXCLUDED.maximum_residual, "
            "training_digest=EXCLUDED.training_digest, used_refs=EXCLUDED.used_refs",
            (code, name, *projected, used_refs),
        )
    conn.execute("UPDATE seat_fittings SET phase='assessed' WHERE code=%s", (code,))
    return scores(conn, code)


def estimate(conn, code):
    # Original scoring job: it never clears a withdrawal hold. A late old verdict
    # must not lift the signing suspension; only the recompute task does that.
    fitting = seat_inventory.load(conn, code, lock=True, phase="queued")
    return {"states": score_fitting(conn, fitting)}


def scores(conn, code):
    return conn.execute("SELECT * FROM pressure_fits WHERE fitting=%s ORDER BY load_state",(code,)).fetchall()
