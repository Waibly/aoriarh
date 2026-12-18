"""Single durable Slack dispatcher + independent documentary watchdog.

Run separately from ARQ: python -m app.observability.notifier.
No business operation or LLM call is retried here.
"""

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx

from app.observability import alerts
from app.observability.store import capture, connection, get_state, set_state

MAX_ATTEMPTS = 8
GROUP_INTERVAL = 60
MAX_BATCH = 1000
# Stable technical fields only. Identities remain on individual incident records.
GROUP_FIELDS = (
    "source",
    "code",
    "reason",
    "location",
    "status",
    "method",
    "exception_type",
    "job_name",
    "sync_type",
    "release",
    "user_id",
)
GROUP_SQL = (
    "json_array("
    + ",".join(f"json_extract(i.payload, '$.{field}')" for field in GROUP_FIELDS)
    + ")"
)


def slack_message(row, batch=None, who=None):
    """Kept as the notifier's entry point; wording lives in app.observability.alerts."""
    return alerts.slack_message(row, batch, who)


async def _pg():
    import asyncpg

    return await asyncpg.connect(
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        database=os.environ["POSTGRES_DB"],
        timeout=5,
        command_timeout=10,
    )


async def _user_identity(db, user_id):
    row = await db.fetchrow(
        """SELECT u.full_name, u.email, (u.role = 'admin' OR u.staff_role IS NOT NULL) AS staff,
                  a.id AS account_id, a.name AS account_name, a.plan
           FROM users u
           LEFT JOIN account_members am ON am.user_id = u.id
           LEFT JOIN accounts a ON a.id = am.account_id OR a.owner_id = u.id
           WHERE u.id = $1
           ORDER BY (a.owner_id = u.id) DESC NULLS LAST
           LIMIT 1""",
        user_id,
    )
    if row is None:
        return {}
    organisation = await db.fetchval(
        """SELECT o.name FROM memberships m JOIN organisations o ON o.id = m.organisation_id
           WHERE m.user_id = $1 ORDER BY m.created_at LIMIT 1""",
        user_id,
    )
    return {
        "name": row["full_name"],
        "email": row["email"],
        "staff": bool(row["staff"]),
        "account_id": str(row["account_id"]) if row["account_id"] else None,
        "account_name": row["account_name"],
        "plan": row["plan"],
        "organisation": organisation or row["account_name"],
    }


async def resolve_identity(payload, db=None):
    """Names for the Slack message, read at send time: the outbox stores only IDs.

    Best effort: any failure returns what is known so far and the alert still goes out.
    """
    if not os.environ.get("POSTGRES_HOST"):
        return {}
    who = {}
    own = db is None
    try:
        if own:
            db = await _pg()
        user_id = payload.get("user_id")
        organisation_id = payload.get("organisation_id")
        if payload.get("message_id"):
            row = await db.fetchrow(
                "SELECT c.user_id, c.organisation_id FROM messages m "
                "JOIN conversations c ON c.id = m.conversation_id WHERE m.id = $1",
                uuid.UUID(payload["message_id"]),
            )
            if row:
                user_id = user_id or str(row["user_id"])
                organisation_id = str(row["organisation_id"]) if row["organisation_id"] else None
            who["kinds"] = sorted(
                {
                    r["kind"]
                    for r in await db.fetch(
                        "SELECT kind FROM quality_findings "
                        "WHERE message_id = $1 AND validation = 'confirmed'",
                        uuid.UUID(payload["message_id"]),
                    )
                }
            )
        if payload.get("document_id") and not organisation_id:
            value = await db.fetchval(
                "SELECT organisation_id FROM documents WHERE id = $1",
                uuid.UUID(payload["document_id"]),
            )
            organisation_id = str(value) if value else None
        if user_id:
            who.update(await _user_identity(db, uuid.UUID(user_id)))
        if organisation_id:
            row = await db.fetchrow(
                "SELECT o.name, o.account_id, a.name AS account_name, a.plan FROM organisations o "
                "LEFT JOIN accounts a ON a.id = o.account_id WHERE o.id = $1",
                uuid.UUID(organisation_id),
            )
            if row:
                who["organisation_id"] = organisation_id
                who["organisation"] = row["name"]
                who.setdefault("account_id", str(row["account_id"]) if row["account_id"] else None)
                who.setdefault("account_name", row["account_name"])
                who.setdefault("plan", row["plan"])
    except Exception:
        print("aoria_notifier_identity_failed", flush=True)
    finally:
        if own and db is not None:
            await db.close()
    return who


def route_normal_incidents():
    """Expected noise is kept for the admin page and the summary, never sent alone."""
    with connection() as db:
        rows = db.execute(
            "SELECT id, payload FROM incidents WHERE state='pending' LIMIT 2000"
        ).fetchall()
        quiet = [
            r["id"]
            for r in rows
            if alerts.classify(json.loads(r["payload"])).level == alerts.NORMAL
        ]
        for start in range(0, len(quiet), 500):
            chunk = quiet[start : start + 500]
            db.execute(
                "UPDATE incidents SET state='ignored', last_error='summary_only' "
                "WHERE state='pending' AND id IN (" + ",".join("?" for _ in chunk) + ")",
                chunk,
            )


# Browser-side connectivity loss (sleep/wake, Wi-Fi, tab resumed, restart during a
# deployment) and the generic error message it displays do not identify a fault of
# AORIA. Real outages are detected by the public probe and server-side alerts.
CLIENT_ONLY_CODES = ("network_error", "ui_error")


def exclude_site_incidents():
    """Retain historical records, but never send/retry non-actionable incidents."""
    with connection() as db:
        db.execute(
            "UPDATE incidents SET state='ignored',last_error='site_notifications_disabled' "
            "WHERE state IN ('pending','failed') AND json_extract(payload, '$.source')='site'"
        )
        db.execute(
            "UPDATE incidents SET state='ignored',last_error='client_connectivity_not_notified' "
            "WHERE state IN ('pending','failed') AND json_extract(payload, '$.source')='app' "
            "AND json_extract(payload, '$.code') IN ("
            + ",".join("?" for _ in CLIENT_ONLY_CODES)
            + ")",
            CLIENT_ONLY_CODES,
        )


async def deliver_one(client, webhook):
    exclude_site_incidents()
    route_normal_incidents()
    # Worker and watchdog retain separate evidence, but one sync run only needs
    # one notification. Keep the earliest record as the durable delivery owner.
    with connection() as db:
        db.execute("""
            UPDATE incidents AS duplicate
            SET state='ignored', last_error='duplicate_sync_notification'
            WHERE duplicate.state IN ('pending','failed')
              AND json_extract(duplicate.payload, '$.sync_id') IS NOT NULL
              AND EXISTS (
                SELECT 1 FROM incidents AS original
                WHERE json_extract(original.payload, '$.sync_id')
                    = json_extract(duplicate.payload, '$.sync_id')
                  AND original.state != 'ignored'
                  AND (original.created < duplicate.created OR
                    (original.created = duplicate.created AND original.id < duplicate.id))
              )
        """)
    now = time.time()
    if now < get_state("slack_backoff", 0):
        return False
    with connection() as db:
        # A cooldown suppresses repeated Slack messages, never incident collection.
        # SQL skips cooling groups so another category is not blocked behind them.
        row = db.execute(
            "SELECT i.*, " + GROUP_SQL + " AS group_key FROM incidents i "
            "LEFT JOIN state s ON s.key='slack_group:' || " + GROUP_SQL + " "
            "WHERE i.state='pending' AND i.next_attempt<=? AND i.created<=? "
            "AND COALESCE(json_extract(i.payload, '$.source'), '') != 'site' "
            "AND COALESCE(CAST(s.value AS REAL),0)<=? ORDER BY i.created LIMIT 1",
            (now, now - 2, now),
        ).fetchone()
        if row is None:
            return False
        batch = db.execute(
            "SELECT i.* FROM incidents i WHERE i.state='pending' "
            "AND i.next_attempt<=? AND i.created<=? AND " + GROUP_SQL + "=? "
            "ORDER BY i.created LIMIT ?",
            (now, now - 2, row["group_key"], MAX_BATCH),
        ).fetchall()
    who = await resolve_identity(json.loads(row["payload"]))
    try:
        response = await client.post(webhook, json=slack_message(row, batch, who))
        success = response.status_code == 200 and response.text.strip() == "ok"
        retryable = response.status_code == 429 or response.status_code >= 500
        error = "http_" + str(response.status_code)
        try:
            delay = max(1, min(int(response.headers.get("Retry-After", "0")), 86400))
        except ValueError:
            delay = 1
        if response.status_code == 429:
            set_state("slack_backoff", now + delay)
    except (httpx.TransportError, httpx.TimeoutException):
        success, retryable, error, delay = False, True, "transport_error", 0
    with connection() as db:
        for incident in batch:
            attempts = incident["attempts"] + 1
            state = (
                "delivered"
                if success
                else ("pending" if retryable and attempts < MAX_ATTEMPTS else "failed")
            )
            db.execute(
                "UPDATE incidents SET "
                "state=?,attempts=?,next_attempt=?,delivered=?,last_error=? WHERE id=?",
                (
                    state,
                    attempts,
                    now + max(delay, min(3600, 15 * 2 ** (attempts - 1))),
                    now if success else None,
                    None if success else error,
                    incident["id"],
                ),
            )
        if success:
            db.execute(
                "INSERT OR REPLACE INTO state VALUES(?,?)",
                ("slack_group:" + row["group_key"], json.dumps(time.time() + GROUP_INTERVAL)),
            )
    set_state(
        "slack_last_result", {"at": now, "success": success, "error": None if success else error}
    )
    return True


DIGEST_HOUR = 9
DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
MONTHS = (
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
)


async def send_digest(client, webhook, now=None):
    """Once a day at 9:00 Paris time: yesterday in a few lines, even when all is well."""
    local = datetime.fromtimestamp(now or time.time(), UTC).astimezone(alerts.PARIS)
    today = local.date().isoformat()
    if local.hour < DIGEST_HOUR or get_state("digest_last") == today:
        return False
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = midnight - timedelta(days=1)
    with connection() as db:
        rows = [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM incidents WHERE created>=? AND created<? "
                "AND COALESCE(json_extract(payload, '$.source'), '') != 'site'",
                (yesterday.timestamp(), midnight.timestamp()),
            )
        ]
    who_by_user = {}
    users = {
        p["user_id"]
        for p in rows
        if p.get("user_id") and alerts.classify(p).level == alerts.CLIENT
    }
    if users and os.environ.get("POSTGRES_HOST"):
        db = None
        try:
            db = await _pg()
            for user_id in users:
                who_by_user[user_id] = await resolve_identity({"user_id": user_id}, db)
        except Exception:
            print("aoria_notifier_digest_identity_failed", flush=True)
        finally:
            if db is not None:
                await db.close()
    label = f"{DAYS[yesterday.weekday()]} {yesterday.day} {MONTHS[yesterday.month - 1]}"
    try:
        response = await client.post(webhook, json=alerts.digest_message(label, rows, who_by_user))
        sent = response.status_code == 200
    except (httpx.TransportError, httpx.TimeoutException):
        sent = False
    if sent:
        set_state("digest_last", today)
    else:
        # Retry in ten minutes rather than every loop turn.
        set_state("digest_retry_at", time.time() + 600)
    return sent


async def documentary_watchdog():
    """Monitor results and close orphaned sync states beyond the worker timeout."""
    since = get_state("watchdog_cursor", time.time())
    now = time.time()
    db = await _pg()
    try:
        # Overlap prevents transaction/scan races. Stable keys prevent repeat delivery.
        cutoff = datetime.fromtimestamp(since - 300, UTC)
        activated = datetime.fromtimestamp(get_state("activated_at", now), UTC)
        if not get_state("documentary_baseline"):
            for code, query in [
                (
                    "existing_document_errors",
                    "SELECT count(*) FROM documents WHERE retired_at IS NULL AND "
                    "indexation_status='error' AND updated_at<=$1",
                ),
                (
                    "existing_stalled_documents",
                    "SELECT count(*) FROM documents WHERE retired_at IS NULL AND "
                    "indexation_status IN ('pending','indexing') AND updated_at<=$1 AND "
                    "updated_at<now()-interval '5 hours'",
                ),
                (
                    "existing_stalled_syncs",
                    "SELECT count(*) FROM sync_logs WHERE status='running' AND "
                    "started_at<=$1 AND started_at<now()-interval '5 hours'",
                ),
            ]:
                count = await db.fetchval(query, activated)
                if count:
                    capture(code, key="baseline:" + code, source="watchdog", items_failed=count)
            set_state("documentary_baseline", True)
        for row in await db.fetch(
            """SELECT id,sync_type,errors,completed_at,started_at FROM sync_logs
            WHERE (status='error' OR errors>0) AND COALESCE(completed_at,started_at)>$1""",
            cutoff,
        ):
            version = str(row["completed_at"] or row["started_at"])
            capture(
                "sync_result_failed",
                key=f"sync:{row['id']}:{version}:{row['errors']}",
                source="watchdog",
                sync_id=str(row["id"]),
                sync_type=row["sync_type"],
                items_failed=row["errors"],
            )
        for row in await db.fetch(
            """SELECT id,organisation_id,updated_at,indexation_status FROM documents
            WHERE retired_at IS NULL AND ((indexation_status='error' AND updated_at>$1)
              OR (indexation_status IN ('pending','indexing') AND updated_at > $2
              AND updated_at < now()-interval '5 hours'))""",
            cutoff,
            activated,
        ):
            capture(
                "document_" + ("failed" if row["indexation_status"] == "error" else "stalled"),
                key=f"document:{row['id']}:{row['updated_at']}",
                source="watchdog",
                document_id=str(row["id"]),
                organisation_id=str(row["organisation_id"]) if row["organisation_id"] else None,
            )
        for row in await db.fetch(
            # ARQ enforces a four-hour job timeout. An extra hour allows cleanup;
            # preserve the unknown completion time instead of inventing one.
            "UPDATE sync_logs SET status='interrupted', errors=GREATEST(errors,1), "
            "error_message=concat_ws('; ', NULLIF(error_message,''), "
            "'Fin non enregistrée après le délai maximal du worker ; exécution interrompue.') "
            "WHERE status='running' AND completed_at IS NULL "
            "AND started_at < now()-interval '5 hours' RETURNING id,sync_type",
        ):
            capture(
                "sync_stalled",
                key="sync-stalled:" + str(row["id"]),
                source="watchdog",
                sync_id=str(row["id"]),
                sync_type=row["sync_type"],
            )
        set_state("watchdog_cursor", now)
        set_state("watchdog_ok", now)
    finally:
        await db.close()


# Mirrors active cron schedules, with a grace period for queue and restart delays.
SCHEDULES = {
    "run_storage_recovery": (None, None, None, 10),
    "run_legislation_sync": (5, 2, 0, None),
    "run_scheduled_sync": (6, 2, 0, None),
    "run_curated_sources_sync": (5, 6, 0, None),
    "run_social_ca_sync": (None, 7, 0, None),
    "run_daily_bocc_check": (None, 2, 30, None),
    "run_scheduled_boss_sync": (None, 5, 0, None),
    "run_billing_lifecycle": (None, 9, 0, None),
    "run_data_retention_purge": (None, 10, 0, None),
    "run_emailing_campaigns": (None, None, 0, 60),
    "run_model_health_check": (None, 8, 15, None),
    "run_jurisprudence_presence_check": ("monthly", 3, 0, None),
    "run_ani_sync": ("monthly", 4, 0, None),
}


def expected_start(now, schedule):
    weekday, hour, minute, interval = schedule
    if interval:
        stamp = int(now.timestamp()) // (interval * 60) * interval * 60
        return datetime.fromtimestamp(stamp, UTC)
    result = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if result > now:
        result -= timedelta(days=1)
    if weekday == "monthly":
        result = result.replace(day=1)
    elif weekday is not None:
        result -= timedelta(days=(result.weekday() - weekday) % 7)
    return result


def check_jobs():
    now = time.time()
    activated = get_state("activated_at", now)
    # Use a 20-minute grace period, then check the most recent due execution.
    clock = datetime.fromtimestamp(now - 1200, UTC)
    for name, schedule in SCHEDULES.items():
        due = expected_start(clock, schedule).timestamp()
        latest = get_state("schedule:" + name, {})
        if due > activated and latest.get("started", 0) < due:
            capture(
                "schedule_missing", key=f"schedule:{name}:{due}", source="watchdog", job_name=name
            )
    with connection() as db:
        jobs = db.execute("SELECT key,value FROM state WHERE key LIKE 'job:%'").fetchall()
    for row in jobs:
        job = json.loads(row["value"])
        if job["status"] == "queued" and now - job["started"] > 1800:
            capture(
                "job_queue_stalled",
                key=row["key"],
                source="watchdog",
                job_id=row["key"][4:],
                job_name=job["name"],
            )
        elif job["status"] == "running" and now - job["started"] > 4 * 3600 + 120:
            capture(
                "job_stalled",
                key=row["key"],
                source="watchdog",
                job_id=row["key"][4:],
                job_name=job["name"],
            )
        elif job["status"] not in {"running", "queued"} and now - job["updated"] > 7 * 86400:
            with connection() as db:
                db.execute("DELETE FROM state WHERE key=?", (row["key"],))


class Metrics(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        with connection() as db:
            counts = {
                r[0]: r[1]
                for r in db.execute("SELECT state,count(*) FROM incidents GROUP BY state")
            }
            oldest = db.execute(
                "SELECT min(created) FROM incidents WHERE state='pending'"
            ).fetchone()[0]
        values = {
            "pending": counts.get("pending", 0),
            "failed": counts.get("failed", 0),
            "oldest_pending_seconds": time.time() - oldest if oldest else 0,
            "loop_timestamp": get_state("notifier_tick", 0),
            "watchdog_timestamp": get_state("watchdog_ok", 0),
            "worker_timestamp": get_state("worker_heartbeat", 0),
            "slack_configured": int(bool(os.environ.get("AORIA_SLACK_WEBHOOK_URL"))),
        }
        body = "".join(f"aoria_incidents_{k} {v}\n" for k, v in values.items()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def main():
    exclude_site_incidents()
    if get_state("activated_at") is None:
        set_state("activated_at", time.time())
        set_state("watchdog_cursor", time.time())
    Thread(
        target=ThreadingHTTPServer(("0.0.0.0", 9117), Metrics).serve_forever, daemon=True
    ).start()
    webhook = os.environ.get("AORIA_SLACK_WEBHOOK_URL", "")
    if webhook and not webhook.startswith("https://hooks.slack.com/services/"):
        raise RuntimeError("Invalid Slack webhook host")
    set_state("slack_configured", bool(webhook))
    last_watch = 0
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        while True:
            try:
                set_state("notifier_tick", time.time())
                if time.time() - last_watch > 60:
                    last_watch = time.time()
                    try:
                        await documentary_watchdog()
                        check_jobs()
                    except Exception as exc:
                        capture(
                            "watchdog_failed",
                            key="watchdog:" + str(int(time.time() // 3600)),
                            source="notifier",
                            exception_type=type(exc).__name__,
                        )
                    with connection() as db:
                        db.execute(
                            "DELETE FROM incidents WHERE state='delivered' AND delivered<?",
                            (time.time() - 30 * 86400,),
                        )
                if webhook:
                    await deliver_one(client, webhook)
                    if time.time() >= get_state("digest_retry_at", 0):
                        await send_digest(client, webhook)
            except Exception:
                print("aoria_notifier_loop_failed", flush=True)
            await asyncio.sleep(1.1)


if __name__ == "__main__":
    asyncio.run(main())
