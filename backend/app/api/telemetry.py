"""Public, bounded metadata collector. No free text or user-supplied identity."""

import asyncio
import json
import time
import uuid
from collections import OrderedDict
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role, security_scheme
from app.models.account import Account
from app.models.account_member import AccountMember
from app.models.user import User
from app.observability.alerts import classify
from app.observability.store import capture, connection, enabled, get_state

router = APIRouter()
SITE_ORIGINS = {"https://aoriarh.fr", "https://www.aoriarh.fr"}
ORIGINS = SITE_ORIGINS | {"https://app.aoriarh.fr"}
APP_ONLY = "COALESCE(json_extract(payload, '$.source'), '') != 'site'"
_buckets = OrderedDict()


class IncidentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: uuid.UUID
    source: Literal["site", "app", "nextjs"]
    code: Literal[
        "javascript_error",
        "unhandled_rejection",
        "resource_error",
        "http_error",
        "network_error",
        "request_timeout",
        "react_error",
        "ui_error",
        "stream_error",
        "stream_incomplete",
        "stream_parse_error",
        "turnstile_error",
        "turnstile_timeout",
        "form_invalid",
        "server_render_error",
    ]
    location: str = Field(
        default="unknown", max_length=180, pattern=r"^[a-zA-Z0-9_./:{}@\[\]()-]+$"
    )
    reason: (
        Literal[
            "provider_quota_exhausted",
            "provider_rate_limited",
            "server_error",
            "resource_next_script",
            "resource_next_stylesheet",
            "resource_turnstile",
            "resource_analytics",
            "resource_image",
            "resource_stylesheet",
            "resource_script",
            "resource_frame",
            "resource_other",
        ]
        | None
    ) = None
    request_id: uuid.UUID | None = None
    visitor_id: uuid.UUID | None = None
    status: int | None = Field(default=None, ge=400, le=599)
    occurred_at: int | None = Field(default=None, ge=0, le=4_102_444_800_000)
    elapsed_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    timeout_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    online: bool | None = None
    visibility: Literal["visible", "hidden"] | None = None
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"] | None = None
    operation: (
        Literal[
            "users.me",
            "billing.quota",
            "organisations.list",
            "conventions.organisation",
            "conversations.list",
            "conversations.read",
            "conversations.messages",
            "dossiers.list",
            "auth.session",
            "auth",
            "documents",
            "billing",
            "admin",
            "api.other",
            "frontend.other",
        ]
        | None
    ) = None


def allow_client(ip):
    now = time.monotonic()
    start, count = _buckets.get(ip, (now, 0))
    if now - start > 60:
        start, count = now, 0
    _buckets[ip] = (start, count + 1)
    _buckets.move_to_end(ip)
    while len(_buckets) > 10000:
        _buckets.popitem(last=False)
    return count < 120


@router.post("/incidents", status_code=202)
async def receive_incident(
    request: Request,
    credentials=Depends(security_scheme),
    db: AsyncSession = Depends(get_db),
):
    if request.headers.get("origin") not in ORIGINS:
        raise HTTPException(403, "Origin not allowed")
    # Acknowledge cached marketing clients without recording or retrying their events.
    if request.headers.get("origin") in SITE_ORIGINS:
        return {"ignored": True, "reason": "site_notifications_disabled"}
    if not allow_client(request.client.host if request.client else "unknown"):
        raise HTTPException(429, "Telemetry rate limit", headers={"Retry-After": "60"})
    size = 0
    parts = []
    async for part in request.stream():
        size += len(part)
        if size > 2048:
            raise HTTPException(413, "Metadata too large")
        parts.append(part)
    try:
        incident = IncidentInput.model_validate_json(b"".join(parts))
    except ValidationError:
        raise HTTPException(422, "Invalid incident metadata") from None
    if incident.source == "site":
        return {"ignored": True, "reason": "site_notifications_disabled"}
    if not enabled():
        raise HTTPException(503, "Incident collector not configured")
    data = incident.model_dump(mode="json", exclude_none=True)
    if credentials is not None:
        # Identity comes exclusively from a valid live session. Invalid/expired
        # authentication or a DB outage must not prevent storing the incident.
        try:
            async with asyncio.timeout(1):
                user = await get_current_user(credentials=credentials, db=db)
            data["user_id"] = str(user.id)
            data["identity_status"] = "authenticated"
        except HTTPException:
            data["identity_status"] = "unverified"
        except (SQLAlchemyError, TimeoutError):
            data["identity_status"] = "unavailable"
    key = (
        "request:" + str(incident.request_id)
        if incident.request_id
        else "browser:" + str(incident.id)
    )
    event_id = capture(data.pop("code"), key=key, **{k: v for k, v in data.items() if k != "id"})
    if event_id is None:
        raise HTTPException(503, "Incident persistence unavailable")
    return {"incident_id": event_id}


# Separate authenticated operations; public reports never choose trusted user IDs.


@router.get("/admin/incidents")
async def list_incidents(
    state: Literal["pending", "failed", "delivered"] | None = None,
    offset: int = Query(default=0, ge=0),
    account_id: uuid.UUID | None = None,
    _user=Depends(require_role(["admin"])),
    db: AsyncSession = Depends(get_db),
):
    if not enabled():
        return {"configured": False, "items": [], "counts": {}}
    where, args = (" AND state=?", [state]) if state else ("", [])
    if account_id is not None:
        # One client's problems over 30 days: its members' incidents plus the
        # incidents recorded against the account itself (quality alerts).
        members = await db.execute(
            select(AccountMember.user_id).where(AccountMember.account_id == account_id)
        )
        owner = await db.execute(select(Account.owner_id).where(Account.id == account_id))
        ids = {str(u) for u in members.scalars()} | {str(u) for u in owner.scalars()}
        marks = ",".join("?" for _ in ids) or "NULL"
        where += (
            " AND created>=? AND (json_extract(payload, '$.account_id')=?"
            " OR json_extract(payload, '$.user_id') IN (" + marks + "))"
        )
        args += [time.time() - 30 * 86400, str(account_id), *ids]
    with connection() as incident_db:
        rows = incident_db.execute(
            "SELECT * FROM incidents WHERE "
            + APP_ONLY
            + where
            + " ORDER BY created DESC LIMIT 100 OFFSET ?",
            [*args, offset],
        ).fetchall()
        counts = {
            r[0]: r[1]
            for r in incident_db.execute(
                "SELECT state,count(*) FROM incidents WHERE " + APP_ONLY + " GROUP BY state"
            )
        }
    items = [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]
    user_ids = set()
    for item in items:
        try:
            user_ids.add(uuid.UUID(item["payload"].get("user_id", "")))
        except ValueError:
            pass
    users = {}
    if user_ids:
        result = await db.execute(
            select(User.id, User.full_name, User.email).where(User.id.in_(user_ids))
        )
        users = {str(row.id): {"name": row.full_name, "email": row.email} for row in result}
    for item in items:
        item["user"] = users.get(item["payload"].get("user_id"))
        alert = classify(item["payload"])
        item["alert"] = {"level": alert.level, "title": alert.title, "what": alert.what}
    return {
        "configured": True,
        "counts": counts,
        "last_delivery": get_state("slack_last_result"),
        "items": items,
    }


@router.post("/admin/incidents/{incident_id}/retry")
async def retry_incident(incident_id: uuid.UUID, _user=Depends(require_role(["admin"]))):
    with connection() as db:
        result = db.execute(
            "UPDATE incidents SET "
            "state='pending',attempts=0,next_attempt=0,last_error=NULL WHERE "
            "id=? AND state='failed' AND " + APP_ONLY,
            (str(incident_id),),
        )
    if not result.rowcount:
        raise HTTPException(409, "Incident absent ou non en échec de livraison")
    return {"queued": True}


@router.get("/health")
async def delivery_health():
    """No incident details. Used by an external monitor when local monitoring dies."""
    if not enabled():
        return Response(status_code=503)
    try:
        with connection() as db:
            oldest = db.execute(
                "SELECT min(created) FROM incidents WHERE state='pending'"
            ).fetchone()[0]
            failed = db.execute("SELECT count(*) FROM incidents WHERE state='failed'").fetchone()[0]
        now = time.time()
        healthy = (
            get_state("slack_configured", False)
            and now - get_state("notifier_tick", 0) < 60
            and now - get_state("watchdog_ok", 0) < 180
            and now - get_state("worker_heartbeat", 0) < 90
            and not failed
            and (oldest is None or now - oldest < 120)
        )
        return Response(status_code=200 if healthy else 503)
    except Exception:
        return Response(status_code=503)
