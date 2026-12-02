"""Static fitting intake, review and physical loan custody."""
from fastapi import APIRouter, Depends, Query
from core.access import allow
from core.db import transaction
from domain import pad_checkout, pressure_review, reference_withdrawal as withdrawal, seat_inventory as inv, static_maps

router=APIRouter(tags=["Boat seat pad static fittings"])


@router.post("/hulls",status_code=201)
def hull(data:inv.HullInput,_user=Depends(allow("admin"))):
    with transaction() as conn:
        return inv.add_hull(conn,data)


@router.post("/pads",status_code=201)
def pad(data:inv.PadInput,_user=Depends(allow("admin"))):
    with transaction() as conn:
        return inv.add_pad(conn,data)


@router.get("/inventory")
def inventory(_user=Depends(allow())):
    with transaction() as conn:
        return {"hulls":conn.execute("SELECT * FROM rental_hulls ORDER BY code").fetchall(),
                "pads":conn.execute("SELECT * FROM seat_pads ORDER BY code").fetchall()}


@router.get("/references")
def references(_user=Depends(allow())):
    with transaction() as conn:
        rows=conn.execute(
            "SELECT r.ref,r.profile,r.load_state,r.meter_points,"
            "w.withdrawn_at,w.withdrawn_by,w.reason AS withdraw_reason "
            "FROM pressure_references r "
            "LEFT JOIN reference_withdrawals w ON w.ref=r.ref "
            "ORDER BY r.profile,r.load_state,r.ref",
        ).fetchall()
        return {"references": rows}


@router.get("/reference-withdrawals")
def reference_withdrawals(_user=Depends(allow())):
    with transaction() as conn:
        rows=conn.execute(
            "SELECT ref,profile,load_state,reason,withdrawn_by,withdrawn_at "
            "FROM reference_withdrawals ORDER BY withdrawn_at, ref",
        ).fetchall()
        return {"withdrawals": rows}


@router.get("/withdrawals")
def withdrawals_alias(_user=Depends(allow())):
    return reference_withdrawals(_user)


@router.post("/references",status_code=201)
def reference(data:static_maps.ReferenceInput,_user=Depends(allow("admin"))):
    with transaction() as conn:
        return static_maps.reference(conn,data)


def _withdraw_by_ref(ref:str, reason:str|None, user:dict):
    with transaction() as conn:
        return withdrawal.withdraw(conn,ref,user["username"],reason)


@router.post("/references/{ref}/withdraw")
def withdraw_reference(ref:inv.Code,data:withdrawal.WithdrawInput=None,
                       user=Depends(allow("admin"))):
    return _withdraw_by_ref(ref,data.reason if data else None,user)


@router.post("/references/withdraw")
def withdraw_reference_by_body(data:withdrawal.WithdrawalRequest,
                               user=Depends(allow("admin"))):
    # 按编号撤回的集合式别名：{"ref": "...", "reason": "..."}
    return _withdraw_by_ref(data.ref,data.reason,user)


@router.delete("/references/{ref}")
def delete_reference(ref:inv.Code,reason:str|None=Query(default=None,max_length=500),
                     user=Depends(allow("admin"))):
    # 按编号撤回的 REST 别名，与 POST .../withdraw 共用同一幂等流程。
    return _withdraw_by_ref(ref,reason,user)


@router.post("/reference-withdrawals",status_code=201)
def create_reference_withdrawal(data:withdrawal.WithdrawalRequest,
                                user=Depends(allow("admin"))):
    return _withdraw_by_ref(data.ref,data.reason,user)


@router.post("/withdrawals",status_code=201)
def create_withdrawal_alias(data:withdrawal.WithdrawalRequest,
                            user=Depends(allow("admin"))):
    return _withdraw_by_ref(data.ref,data.reason,user)


@router.post("/fittings",status_code=201)
def setup(data:inv.FitInput,_user=Depends(allow("operator","admin"))):
    with transaction() as conn:
        return inv.open_fit(conn,data)


@router.get("/fittings/{code}")
def fitting(code:inv.Code,_user=Depends(allow())):
    with transaction() as conn:
        row=inv.load(conn,code)
        ledger=conn.execute("SELECT * FROM pad_loans WHERE fitting=%s",(code,)).fetchone()
        signing=withdrawal.signing_view(conn,code,ledger)
        return {"fitting":row,"maps":static_maps.tests(conn,code),
                "projection":pressure_review.scores(conn,code),"loan":ledger,
                "signing":signing,"sign_state":signing["state"],
                "sign_hold":signing["hold"],"reference_notes":signing["annotations"]}


@router.post("/fittings/{code}/maps",status_code=201)
def add_map(code:inv.Code,data:static_maps.TrialInput,user=Depends(allow("operator"))):
    with transaction() as conn:
        return static_maps.add(conn,inv.load(conn,code,lock=True,phase="setup"),data,user["username"])


@router.post("/fittings/{code}/estimate",status_code=202)
def estimate(code:inv.Code,_user=Depends(allow("operator","admin"))):
    with transaction() as conn:
        return pressure_review.queue(conn,inv.load(conn,code,lock=True,phase="setup"))


@router.post("/fittings/{code}/recompute",status_code=202)
def recompute(code:inv.Code,_user=Depends(allow("operator","admin"))):
    with transaction() as conn:
        inv.load(conn,code,lock=True)
        return withdrawal.enqueue_recompute(conn,code)


@router.post("/fittings/{code}/loan",status_code=201)
def loan(code:inv.Code,data:pad_checkout.LoanInput,user=Depends(allow("admin"))):
    with transaction() as conn:
        return pad_checkout.signature(conn,inv.load(conn,code,lock=True,phase="assessed"),data,user["username"])


@router.post("/fittings/{code}/return")
def return_pad(code:inv.Code,data:pad_checkout.ReturnInput,user=Depends(allow("operator","admin"))):
    with transaction() as conn:
        return pad_checkout.reclaim(conn,inv.load(conn,code,lock=True,phase="loaned"),data,user["username"])
