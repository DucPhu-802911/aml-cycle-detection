"""/api/v1/tenants/{tenant_id}/... case-management routes for signed-in analysts and reviewers.

Every route:
1. verifies the Supabase Auth token (api.aml_service.auth),
2. requires the user to be a member of the tenant (aml_my_memberships), else 403,
3. calls one SECURITY DEFINER function; the database enforces roles, four-eyes, revisions and the
   append-only audit, and its tagged errors map to 422/409/403/404.
Routes are plain `def`, so FastAPI runs the blocking database calls in its threadpool.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from . import auth
from .repo import RepoError, get_repo

router = APIRouter(prefix="/api/v1", tags=["case management"])


# cases.revision is a PostgreSQL integer: out-of-range values are input errors (422), not 503s.
Revision = Annotated[int, Field(ge=1, le=2_147_483_647)]


class OpenCase(BaseModel):
    alert_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    title: str = Field(min_length=1, max_length=200)


class Assign(BaseModel):
    assignee: uuid.UUID
    expected_revision: Revision


class Note(BaseModel):
    note: str = Field(min_length=1, max_length=4000)
    expected_revision: Revision


class Propose(BaseModel):
    decision: Literal["str_filed", "no_action"]
    reason: str = Field(min_length=10, max_length=4000)
    expected_revision: Revision


class Review(BaseModel):
    action: Literal["approve", "return"]
    reason: str = Field(min_length=10, max_length=4000)
    expected_revision: Revision


def _call(fn: str, args: dict[str, Any]) -> Any:
    try:
        return get_repo().call(fn, args)
    except RepoError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


def _member(authorization: str | None, tenant_id: uuid.UUID) -> tuple[str, str]:
    user = auth.user_from_authorization(authorization)
    for m in _call("aml_my_memberships", {"p_user_id": user}) or []:
        if str(m["tenant_id"]) == str(tenant_id):
            return user, m["role"]
    raise HTTPException(status_code=403, detail="You are not a member of this tenant.")


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _cursor(created_at: datetime | None, before_id: uuid.UUID | None) -> dict[str, Any]:
    if (created_at is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="Pass both before_created_at and before_id, or neither.")
    return {"p_before_created_at": created_at, "p_before_id": before_id}


@router.get("/me")
def me(authorization: str | None = Header(default=None)):
    user = auth.user_from_authorization(authorization)
    return {"user_id": user, "memberships": _jsonable(_call("aml_my_memberships", {"p_user_id": user}) or [])}


@router.get("/tenants/{tenant_id}/alerts")
def list_alerts(
    tenant_id: uuid.UUID,
    status: Literal["open", "in_case", "closed"] | None = None,
    limit: int = Query(50, ge=1, le=200),
    before_created_at: datetime | None = None,
    before_id: uuid.UUID | None = None,
    authorization: str | None = Header(default=None),
):
    _member(authorization, tenant_id)
    rows = _call("aml_read_alerts", {"p_tenant_id": tenant_id, "p_status": status, "p_limit": limit,
                                     **_cursor(before_created_at, before_id)}) or []
    return {"items": _jsonable(rows), "next_cursor": (
        {"before_created_at": _jsonable(rows[-1]["created_at"]), "before_id": str(rows[-1]["id"])}
        if len(rows) == limit else None)}


@router.get("/tenants/{tenant_id}/cases")
def list_cases(
    tenant_id: uuid.UUID,
    status: Literal["open", "under_review", "closed"] | None = None,
    limit: int = Query(50, ge=1, le=200),
    before_created_at: datetime | None = None,
    before_id: uuid.UUID | None = None,
    authorization: str | None = Header(default=None),
):
    _member(authorization, tenant_id)
    rows = _call("aml_read_cases", {"p_tenant_id": tenant_id, "p_status": status, "p_limit": limit,
                                    **_cursor(before_created_at, before_id)}) or []
    return {"items": _jsonable(rows), "next_cursor": (
        {"before_created_at": _jsonable(rows[-1]["created_at"]), "before_id": str(rows[-1]["id"])}
        if len(rows) == limit else None)}


@router.post("/tenants/{tenant_id}/cases", status_code=201)
def open_case(tenant_id: uuid.UUID, body: OpenCase, authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    case_id = _call("aml_case_open", {"p_tenant_id": tenant_id, "p_actor_id": user,
                                      "p_alert_ids": list(body.alert_ids), "p_title": body.title})
    return {"case_id": str(case_id)}


def _case_detail(tenant_id: uuid.UUID, case_id: uuid.UUID) -> dict[str, Any]:
    detail = _call("aml_read_case", {"p_tenant_id": tenant_id, "p_case_id": case_id})
    if not detail:
        raise HTTPException(status_code=404, detail="Case not found.")
    return detail


@router.get("/tenants/{tenant_id}/cases/{case_id}")
def get_case(tenant_id: uuid.UUID, case_id: uuid.UUID, authorization: str | None = Header(default=None)):
    _member(authorization, tenant_id)
    detail = _case_detail(tenant_id, case_id)
    ids = sorted({x for a in detail["alerts"] for x in (a.get("tx_external_ids") or [])})
    # A case may reference any number of transactions; the read takes at most 1,000 ids per call.
    txs: list[dict[str, Any]] = []
    for i in range(0, len(ids), 1000):
        txs.extend(_call("aml_read_transactions", {"p_tenant_id": tenant_id, "p_external_ids": ids[i:i + 1000]}) or [])
    detail["transactions"] = sorted(txs, key=lambda t: (str(t["ts"]), t["external_id"]))
    return _jsonable(detail)


@router.post("/tenants/{tenant_id}/cases/{case_id}/assign")
def assign(tenant_id: uuid.UUID, case_id: uuid.UUID, body: Assign, authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    rev = _call("aml_case_assign", {"p_tenant_id": tenant_id, "p_actor_id": user, "p_case_id": case_id,
                                    "p_assignee": body.assignee, "p_expected_revision": body.expected_revision})
    return {"revision": rev}


@router.post("/tenants/{tenant_id}/cases/{case_id}/notes")
def add_note(tenant_id: uuid.UUID, case_id: uuid.UUID, body: Note, authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    rev = _call("aml_case_note", {"p_tenant_id": tenant_id, "p_actor_id": user, "p_case_id": case_id,
                                  "p_note": body.note, "p_expected_revision": body.expected_revision})
    return {"revision": rev}


@router.post("/tenants/{tenant_id}/cases/{case_id}/propose")
def propose(tenant_id: uuid.UUID, case_id: uuid.UUID, body: Propose, authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    rev = _call("aml_case_propose", {"p_tenant_id": tenant_id, "p_actor_id": user, "p_case_id": case_id,
                                     "p_decision": body.decision, "p_reason": body.reason,
                                     "p_expected_revision": body.expected_revision})
    return {"revision": rev}


@router.post("/tenants/{tenant_id}/cases/{case_id}/review")
def review(tenant_id: uuid.UUID, case_id: uuid.UUID, body: Review, authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    rev = _call("aml_case_review", {"p_tenant_id": tenant_id, "p_actor_id": user, "p_case_id": case_id,
                                    "p_action": body.action, "p_reason": body.reason,
                                    "p_expected_revision": body.expected_revision})
    return {"revision": rev}


def str_draft(detail: dict[str, Any], tenant_name: str) -> dict[str, Any]:
    case = detail["case"]
    alerts = detail["alerts"]
    accounts = sorted({a["account"] for a in alerts if a.get("account")})
    return {
        "notice": "DRAFT for the compliance officer. Not the official form of the State Bank of Vietnam; "
                  "check every field and complete the reporting entity's details before filing.",
        "reporting_tenant": tenant_name,
        "case": {k: case.get(k) for k in ("id", "title", "status", "proposed_decision", "proposal_reason",
                                           "decision", "decision_reason", "created_at", "closed_at", "revision")},
        "decision_is_final": case.get("status") == "closed",
        "subject_accounts": accounts,
        "grounds": [{"source": a["source"], "severity": a["severity"], "score": a.get("score"),
                     "reasons": a.get("reasons"), "as_of": a.get("as_of"),
                     "transactions": a.get("tx_external_ids")} for a in alerts],
        "transactions": detail.get("transactions", []),
        # Proposals and returns stay on the record even after a return clears the current proposal.
        "proposal_history": [{"at": e["created_at"], "event": e["event_type"], "role": e["actor_role"],
                              "decision": (e.get("payload") or {}).get("decision"),
                              "reason": (e.get("payload") or {}).get("reason")}
                             for e in detail["events"]
                             if e["event_type"] in ("decision_proposed", "proposal_returned", "case_closed")],
        "timeline": [{"at": e["created_at"], "event": e["event_type"], "role": e["actor_role"]}
                     for e in detail["events"]],
    }


def _one_line(value: Any) -> str:
    """Untrusted text on a single Markdown line: no line breaks."""
    return " ".join(str(value if value is not None else "").split())


def _cell(value: Any) -> str:
    """Untrusted text inside a Markdown table cell: one line, pipes escaped."""
    return _one_line(value).replace("\\", "\\\\").replace("|", "\\|")


def _md(draft: dict[str, Any]) -> str:
    c = draft["case"]
    lines = [f"# STR draft: {_one_line(c['title'])}", "", f"> {draft['notice']}", "",
             f"- Reporting tenant: {_one_line(draft['reporting_tenant'])}", f"- Case: {c['id']} (status {c['status']}, revision {c['revision']})",
             f"- Decision: {c.get('decision') or 'not final'}" + (f" (proposed: {c['proposed_decision']})" if c.get('proposed_decision') else ""),
             f"- Subject accounts: {', '.join(_one_line(a) for a in draft['subject_accounts']) or 'none'}", "", "## Grounds"]
    for g in draft["grounds"]:
        lines.append(f"- {g['source']} ({g['severity']}), as of {g['as_of']}: transactions {', '.join(_one_line(t) for t in g['transactions'] or []) or 'n/a'}")
    lines += ["", "## Transactions", "", "| External id | Time | From | To | Amount | Counterparty |", "|---|---|---|---|---:|---|"]
    for t in draft["transactions"]:
        party = f"{t.get('counterparty_name') or ''} {t.get('counterparty_country') or ''}"
        lines.append(f"| {_cell(t['external_id'])} | {_cell(t['ts'])} | {_cell(t['from_account'])} | {_cell(t['to_account'])} | "
                     f"{_cell(t['amount'])} {_cell(t['currency'])} | {_cell(party)} |")
    returned = any(h["event"] == "proposal_returned" for h in draft["proposal_history"])
    lines += ["", "## Analyst narrative", "",
              c.get("proposal_reason") or ("(returned for rework; no current proposal)" if returned else "(not yet proposed)"), "",
              "## Reviewer decision", "", c.get("decision_reason") or "(not yet reviewed)", ""]
    if draft["proposal_history"]:
        lines += ["## Proposal history", ""]
        lines += [f"- {h['at']}: {h['event']} ({h['role']})" + (f", decision {h['decision']}" if h["decision"] else "")
                  + f": {_one_line(h['reason'])}" for h in draft["proposal_history"]]
        lines.append("")
    lines += ["## Timeline", ""]
    lines += [f"- {e['at']}: {e['event']} ({e['role']})" for e in draft["timeline"]]
    return "\n".join(lines) + "\n"


@router.get("/tenants/{tenant_id}/cases/{case_id}/str-draft")
def get_str_draft(tenant_id: uuid.UUID, case_id: uuid.UUID, format: Literal["json", "md"] = "json",
                  authorization: str | None = Header(default=None)):
    user, _ = _member(authorization, tenant_id)
    detail = get_case(tenant_id, case_id, authorization)
    name = next((m["tenant_name"] for m in _call("aml_my_memberships", {"p_user_id": user}) or []
                 if str(m["tenant_id"]) == str(tenant_id)), "")
    draft = _jsonable(str_draft(detail, name))
    if format == "md":
        return PlainTextResponse(_md(draft), media_type="text/markdown; charset=utf-8")
    return draft
