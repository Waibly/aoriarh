# ruff: noqa: E402 -- Configure logging before importing application modules.
"""ARQ worker — processus séparé pour les tâches lourdes (ingestion, sync Judilibre).

Lancer avec :
    arq app.worker.WorkerSettings
"""

import asyncio
import os
import uuid
from datetime import date

from app.core.logging import setup_logging

setup_logging(json_output=os.getenv("LOG_FORMAT", "json") == "json")

import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from arq.worker import func
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.document import Document
from app.observability.jobs import (
    observed_job,  # noqa: E402 - initialize logging before app imports
)
from app.rag.ingestion import IngestionPipeline

logger = structlog.get_logger(__name__)


async def on_startup(ctx: dict) -> None:
    """Create shared DB engine and session factory at worker startup."""
    logger.info("Worker startup: creating shared DB engine")
    engine = create_async_engine(
        settings.database_url,
        echo=False,
        pool_size=settings.worker_db_pool_size,
        max_overflow=settings.worker_db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_recycle=1800,
    )
    ctx["engine"] = engine
    ctx["session_factory"] = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    # Warm the cached BM25 model before polling jobs. Its first load is blocking
    # and must not delay Redis connection/DNS timeouts during ingestion.
    from app.rag.search import _get_sparse_model

    await asyncio.to_thread(_get_sparse_model)
    from app.observability.jobs import heartbeat

    ctx["incident_heartbeat"] = asyncio.create_task(heartbeat())


async def on_shutdown(ctx: dict) -> None:
    """Dispose DB engine on worker shutdown."""
    logger.info("Worker shutdown: disposing DB engine")
    heartbeat_task = ctx.get("incident_heartbeat")
    if heartbeat_task:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
    engine = ctx.get("engine")
    if engine:
        await engine.dispose()


# --- SyncLog helpers ---------------------------------------------------------


async def _create_sync_log(
    session_factory,
    sync_type: str,
    idcc: str | None = None,
):
    """Create a SyncLog row with status='running' in its own session.

    Returns the row id (str). The caller must call _finish_sync_log later.
    Using a dedicated short session avoids holding a long transaction open.
    """
    from datetime import UTC, datetime

    from app.models.sync_log import SyncLog

    async with session_factory() as db:
        row = SyncLog(
            sync_type=sync_type,
            idcc=idcc,
            status="running",
            started_at=datetime.now(UTC),
        )
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return str(row.id)


async def _finish_sync_log(
    session_factory,
    sync_log_id: str,
    *,
    success: bool,
    items_fetched: int = 0,
    items_created: int = 0,
    items_updated: int = 0,
    items_skipped: int = 0,
    errors: int = 0,
    error_message: str | None = None,
    duration_ms: int | None = None,
    deferred: bool = False,
) -> None:
    """Record completion; quota deferral is distinct from a technical failure."""
    import uuid as _uuid
    from datetime import UTC, datetime

    from app.models.sync_log import SyncLog

    async with session_factory() as db:
        row = await db.get(SyncLog, _uuid.UUID(sync_log_id))
        if row is None:
            return
        row.status = "error" if not success or errors else ("deferred" if deferred else "success")
        row.items_fetched = items_fetched
        row.items_created = items_created
        row.items_updated = items_updated
        row.items_skipped = items_skipped
        row.errors = errors
        if error_message:
            row.error_message = error_message[:4000]
        row.completed_at = datetime.now(UTC)
        if duration_ms is not None:
            row.duration_ms = duration_ms
        await db.commit()
    if not success or errors:
        from app.observability.store import capture

        capture("sync_failed", sync_id=sync_log_id, items_failed=errors)


async def run_storage_recovery(ctx: dict) -> dict:
    """Bounded technical cleanup of registered object keys, disabled by default."""
    if not settings.storage_recovery_enabled:
        return {"status": "disabled"}
    from app.services.storage_operation_service import StorageOperationService
    from app.services.storage_service import StorageService

    async with ctx["session_factory"]() as db:
        result = await StorageOperationService(db, StorageService()).recover(limit=25)
    logger.info("Storage recovery: %s", result)
    return result


async def run_ingestion(ctx: dict, document_id: str, expected_source: str | None = None) -> None:
    """Tâche d'ingestion exécutée par le worker ARQ."""
    logger.info("Worker: ingestion started for document %s", document_id)
    session_factory = ctx["session_factory"]
    try:
        async with session_factory() as db:
            if not settings.judilibre_ca_collection_enabled:
                from app.models.judilibre import JudilibreRecord

                registered = await db.scalar(
                    select(JudilibreRecord.source_id).where(
                        JudilibreRecord.document_id == uuid.UUID(document_id)
                    )
                )
                if registered:
                    logger.info("Worker: Judilibre CA ingestion suspended for %s", document_id)
                    return
            pipeline = IngestionPipeline()
            await pipeline.ingest(uuid.UUID(document_id), db, expected_source=expected_source)
            document = await db.get(Document, uuid.UUID(document_id))
            if document is not None and document.indexation_status == "error":
                from app.observability.store import capture

                capture("document_indexation_failed", document_id=document_id)
                logger.error("Worker: ingestion ended in error for document %s", document_id)
                return
        logger.info("Worker: ingestion finished for document %s", document_id)
    except Exception:
        logger.exception("Worker: ingestion failed for document %s", document_id)


async def run_judilibre_sync(
    ctx: dict,
    user_id: str,
    *,
    date_start: str | None = None,
    date_end: str | None = None,
    chamber: str = "soc",
    publication: str = "b",
    max_decisions: int | None = None,
) -> None:
    """Tâche de synchronisation Judilibre exécutée par le worker ARQ."""
    logger.info("Worker: Judilibre sync started (chamber=%s, pub=%s)", chamber, publication)
    session_factory = ctx["session_factory"]
    try:
        from app.services.judilibre_service import JudilibreService

        service = JudilibreService()
        async with session_factory() as db:
            result = await service.sync(
                db=db,
                user_id=uuid.UUID(user_id),
                date_start=date.fromisoformat(date_start) if date_start else None,
                date_end=date.fromisoformat(date_end) if date_end else None,
                chamber=chamber,
                publication=publication,
                max_decisions=max_decisions,
            )
        logger.info(
            "Worker: Judilibre sync completed — %d fetched, %d new, %d existing, %d errors",
            result.total_fetched,
            result.new_ingested,
            result.already_exists,
            result.errors,
        )
    except Exception:
        logger.exception("Worker: Judilibre sync failed")


async def run_jurisprudence_presence_check(ctx: dict) -> None:
    """Contrôle de présence mensuel (LECTURE SEULE).

    Repère les arrêts qu'on détient mais qui ont disparu de Judilibre
    (retirés en amont par la Cour de cassation, cf. incident 2026-06-23).
    SIGNALE seulement : ne supprime rien. La liste part dans les logs et un
    résumé dans le SyncLog (visible au cockpit corpus). La suppression reste
    une décision humaine (sauvegarde + DELETE /admin/documents/{id}).
    """
    import time as _time

    logger.info("Worker: jurisprudence presence check started")
    session_factory = ctx["session_factory"]
    log_id = await _create_sync_log(session_factory, "juris_presence")
    t0 = _time.monotonic()
    try:
        from app.services.judilibre_service import JudilibreService

        service = JudilibreService()
        async with session_factory() as db:
            res = await service.find_deleted_decisions(db)

        gone = res.gone
        if gone:
            logger.warning(
                "Worker: presence check — %d décision(s) DISPARUE(S) de Judilibre "
                "(à examiner/retirer)",
                len(gone),
            )
            for g in gone:
                logger.warning(
                    "  DISPARUE | %s | n° %s | %s | doc_id=%s",
                    g.source_type,
                    g.numero_pourvoi,
                    g.name,
                    g.doc_id,
                )
            summary = f"{len(gone)} disparue(s) : " + "; ".join(g.numero_pourvoi for g in gone[:30])
        else:
            logger.info("Worker: presence check — aucune décision disparue")
            summary = "aucune décision disparue"

        await _finish_sync_log(
            session_factory,
            log_id,
            success=True,
            items_fetched=res.checked,
            items_skipped=res.present,
            items_updated=res.unknown,
            errors=len(gone),
            error_message=summary,
            duration_ms=int((_time.monotonic() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: jurisprudence presence check failed")
        await _finish_sync_log(
            session_factory,
            log_id,
            success=False,
            error_message=str(exc),
            duration_ms=int((_time.monotonic() - t0) * 1000),
        )


async def run_kali_install(
    ctx: dict,
    org_convention_id: str,
    user_id: str,
    force_refetch: bool = False,
) -> None:
    """Tâche d'installation d'une convention collective depuis KALI."""
    logger.info(
        "Worker: KALI install started for org_convention %s (force_refetch=%s)",
        org_convention_id,
        force_refetch,
    )
    session_factory = ctx["session_factory"]
    try:
        from app.models.ccn import OrganisationConvention
        from app.services.kali_service import KaliService

        service = KaliService()
        async with session_factory() as db:
            org_conv = await db.get(OrganisationConvention, uuid.UUID(org_convention_id))
            if org_conv is None:
                logger.error("OrganisationConvention %s not found", org_convention_id)
                return
            result = await service.install_convention(
                db,
                org_conv,
                uuid.UUID(user_id),
                force_refetch=force_refetch,
            )
        logger.info(
            "Worker: KALI install completed — %d articles, %d docs, %d errors",
            result.articles_count,
            result.documents_created,
            result.errors,
        )

        # Post-install health check: retry only jobs that have already failed.
        # Fresh documents are legitimately pending while the queued ingestion
        # jobs start; re-enqueueing them here indexes every CCN twice.
        if result.documents_created > 0:
            from app.rag.tasks import enqueue_ingestion as _enqueue

            async with session_factory() as db2:
                org_conv2 = await db2.get(OrganisationConvention, uuid.UUID(org_convention_id))
                if org_conv2:
                    broken_q = await db2.execute(
                        select(Document).where(
                            Document.organisation_id.is_(None),
                            Document.name.like("CCN %"),
                            Document.name.ilike(f"%IDCC {org_conv2.idcc}%"),
                            Document.indexation_status == "error",
                        )
                    )
                    broken = list(broken_q.scalars().all())
                    for doc in broken:
                        doc.indexation_status = "pending"
                        doc.indexation_error = None
                    await db2.commit()
                    for doc in broken:
                        await _enqueue(str(doc.id))
                    if broken:
                        logger.info(
                            "Worker: post-install re-enqueued %d broken docs for IDCC %s",
                            len(broken),
                            org_conv2.idcc,
                        )
    except Exception:
        logger.exception("Worker: KALI install failed for %s", org_convention_id)
        try:
            from app.models.ccn import OrganisationConvention

            async with session_factory() as db_err:
                row = await db_err.get(OrganisationConvention, uuid.UUID(org_convention_id))
                if row and row.status not in ("ready", "error"):
                    row.status = "error"
                    row.error_message = (
                        "L'installation de cette convention collective a échoué. "
                        "Veuillez réessayer. Si le problème persiste, contactez le support."
                    )
                    await db_err.commit()
                    logger.info("Worker: marked org_convention %s as error", org_convention_id)
        except Exception:
            logger.exception("Worker: failed to mark org_convention %s as error", org_convention_id)


async def run_bocc_sync(
    ctx: dict,
    user_id: str,
    *,
    year: int | None = None,
    week: int | None = None,
) -> None:
    """Tâche de synchronisation BOCC."""
    import time as _time

    logger.info("Worker: BOCC sync started (year=%s, week=%s)", year, week)
    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "bocc")
    t0 = _time.perf_counter()
    try:
        from app.models.bocc_issue import BoccIssue
        from app.services.bocc_service import BoccService

        service = BoccService()

        if year is None or week is None:
            import datetime as dt

            published = {}
            for catalog_year in (dt.date.today().year - 1, dt.date.today().year):
                published.update(await service.discover_archives(catalog_year))
            if not published:
                raise ValueError("Aucune archive BOCC publiée dans les catalogues consultés")
            code = max(published)
            year, week = int(code[:4]), int(code[4:])

        async with session_factory() as db:
            # Check if already processed
            existing = await db.execute(
                select(BoccIssue).where(BoccIssue.numero == f"{year}-{week:02d}")
            )
            previous = existing.scalar_one_or_none()
            if previous is not None and previous.status in {"processed", "review_pending"}:
                logger.info("BOCC %d-%02d already processed, skipping", year, week)
                await _finish_sync_log(
                    session_factory,
                    sync_log_id,
                    success=True,
                    items_skipped=1,
                    error_message=f"BOCC {year}-{week:02d} déjà traité",
                    duration_ms=int((_time.perf_counter() - t0) * 1000),
                )
                return

            result = await service.process_issue(db, year, week, uuid.UUID(user_id))

            # Cas normal d'un cron quotidien : DILA n'a pas encore publié le
            # BOCC pour la semaine demandée. On ne logge pas en BoccIssue
            # (rien à enregistrer) et on marque le sync_log en succès vide.
            if result.not_yet_available:
                logger.info(
                    "Worker: BOCC %d-%02d pas encore disponible côté DILA — skip sans erreur",
                    year,
                    week,
                )
                await _finish_sync_log(
                    session_factory,
                    sync_log_id,
                    success=True,
                    items_fetched=0,
                    error_message=None,
                    duration_ms=int((_time.perf_counter() - t0) * 1000),
                )
                return

            if previous is not None:
                await db.refresh(previous)
            service.record_result(db, previous, year, week, result)
            await db.commit()

        logger.info(
            "Worker: BOCC %d-%02d completed — %d found, %d ingested, %d stored, %d errors",
            year,
            week,
            result.avenants_found,
            result.avenants_ingested,
            result.avenants_stored,
            result.errors,
        )
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.avenants_found,
            items_created=result.avenants_ingested,
            errors=result.errors,
            error_message="; ".join(result.error_messages[:3]) if result.error_messages else None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: BOCC sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_code_travail_sync(ctx: dict, user_id: str) -> None:
    """Tâche de synchronisation du Code du travail."""
    import time as _time

    logger.info("Worker: Code du travail sync started")
    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "code_travail")
    t0 = _time.perf_counter()
    try:
        from app.services.legi_service import LegiService

        service = LegiService()
        async with session_factory() as db:
            result = await service.sync_code_travail(db, uuid.UUID(user_id))
        logger.info(
            "Worker: Code du travail sync completed — %d législatifs, %d réglementaires, "
            "changed=%s/%s, %d errors",
            result.articles_legislatif,
            result.articles_reglementaire,
            result.legislatif_changed,
            result.reglementaire_changed,
            result.errors,
        )
        changed = result.legislatif_changed or result.reglementaire_changed
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.articles_legislatif + result.articles_reglementaire,
            items_created=1 if changed else 0,
            items_skipped=0 if changed else 1,
            errors=result.errors,
            error_message="; ".join(result.error_messages) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: Code du travail sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_code_sync(ctx: dict, user_id: str, code_key: str) -> None:
    """Tâche de synchronisation d'un code juridique (civil, pénal, CSS, CASF)."""
    logger.info("Worker: sync %s started", code_key)
    session_factory = ctx["session_factory"]
    try:
        from app.services.legi_service import LegiService

        service = LegiService()
        async with session_factory() as db:
            result = await service.sync_code(db, uuid.UUID(user_id), code_key)
        logger.info(
            "Worker: %s sync completed — %d leg, %d regl, changed=%s/%s, %d errors",
            code_key,
            result.articles_legislatif,
            result.articles_reglementaire,
            result.legislatif_changed,
            result.reglementaire_changed,
            result.errors,
        )
    except Exception:
        logger.exception("Worker: %s sync failed", code_key)


async def run_all_codes_sync(ctx: dict, user_id: str) -> None:
    """Sync ALL legal codes (Code travail + civil + pénal + CSS + action sociale + santé publique).

    Hash-gated : chaque code n'est ré-ingéré que si son contenu Légifrance
    a réellement changé depuis la dernière sync.
    """
    import time as _time

    logger.info("Worker: all codes sync started")
    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "codes")
    t0 = _time.perf_counter()
    total_articles = 0
    total_changed = 0
    total_errors = 0
    error_messages = []
    try:
        from app.services.legi_service import SYNCABLE_CODES, LegiService

        service = LegiService()
        for code_key in SYNCABLE_CODES:
            try:
                async with session_factory() as db:
                    result = await service.sync_code(db, uuid.UUID(user_id), code_key)
                logger.info(
                    "Worker: %s — %d articles, changed=%s, %d errors",
                    code_key,
                    result.articles_legislatif + result.articles_reglementaire,
                    result.legislatif_changed or result.reglementaire_changed,
                    result.errors,
                )
                total_articles += result.articles_legislatif + result.articles_reglementaire
                if result.legislatif_changed or result.reglementaire_changed:
                    total_changed += 1
                total_errors += result.errors
                error_messages.extend(f"{code_key}: {message}" for message in result.error_messages)
            except Exception as exc:
                logger.exception("Worker: %s sync failed, continuing", code_key)
                total_errors += 1
                error_messages.append(f"{code_key}: {type(exc).__name__}: {exc}")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=total_errors == 0,
            items_fetched=total_articles,
            items_created=total_changed,
            errors=total_errors,
            error_message="; ".join(error_messages) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: all codes sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_jorf_sync(ctx: dict, user_id: str) -> None:
    """Tâche de synchronisation des textes JORF (lois/décrets/arrêtés RH)."""
    import time as _time

    logger.info("Worker: JORF sync started")
    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "jorf")
    t0 = _time.perf_counter()
    try:
        from app.services.jorf_service import JorfService

        service = JorfService()
        async with session_factory() as db:
            result = await service.sync(db, uuid.UUID(user_id))
        logger.info(
            "Worker: JORF sync completed — %d listés, %d ingérés, %d filtrés, %d erreurs",
            result.total_fetched,
            result.new_ingested,
            result.filtered_out,
            result.errors,
        )
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.total_fetched,
            items_created=result.new_ingested,
            items_skipped=result.filtered_out + result.already_exists,
            errors=result.errors,
            error_message="; ".join(result.error_messages) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: JORF sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_boss_sync(ctx: dict, user_id: str) -> None:
    """Tâche de synchronisation du BOSS (Bulletin Officiel de la Sécurité Sociale).

    Crawle les 8 rubriques de boss.gouv.fr ; les pages nouvelles ou modifiées
    sont indexées avec leurs notes de version (et archivées).
    """
    import time as _time

    logger.info("Worker: BOSS sync started")
    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "boss")
    t0 = _time.perf_counter()
    try:
        from app.services.boss_service import BossService

        service = BossService()
        async with session_factory() as db:
            result = await service.sync(db, uuid.UUID(user_id))
        logger.info(
            (
                "Worker: BOSS sync completed — %d pages, %d créées, %d maj, %d "
                "inchangées, %d erreurs"
            ),
            result.pages_crawled,
            result.docs_created,
            result.docs_updated,
            result.docs_unchanged,
            result.errors,
        )
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.pages_crawled,
            items_created=result.docs_created,
            items_updated=result.docs_updated,
            items_skipped=result.docs_unchanged,
            errors=result.errors,
            error_message="; ".join(result.error_messages[:5]) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: BOSS sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_scheduled_boss_sync(ctx: dict) -> None:
    """Veille quotidienne BOSS : les pages modifiées sont réindexées."""
    from app.models.user import User

    session_factory = ctx["session_factory"]
    async with session_factory() as db:
        admin_result = await db.execute(
            select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
        )
        admin = admin_result.scalar_one_or_none()
        if not admin:
            logger.error("No active admin user found — cannot run BOSS sync")
            return
        admin_id = str(admin.id)
    await run_boss_sync(ctx, admin_id)


async def run_legislation_sync(ctx: dict) -> None:
    """Cron du samedi — groupe « Lois & codes » : 9 codes + JORF.

    Les deux sous-tâches gèrent chacune leur propre SyncLog (codes / jorf).
    """
    from app.models.user import User

    session_factory = ctx["session_factory"]
    logger.info("Worker: legislation sync (codes + JORF) started")

    async with session_factory() as db:
        admin_result = await db.execute(
            select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
        )
        admin = admin_result.scalar_one_or_none()
        if not admin:
            logger.error("No active admin user found — cannot run legislation sync")
            return
        admin_id = str(admin.id)

    # 1. Les 9 codes (hash-gated : zéro coût si rien n'a changé)
    await run_all_codes_sync(ctx, admin_id)
    # 2. Le JORF (lois/décrets/arrêtés RH publiés sur les 30 derniers jours)
    await run_jorf_sync(ctx, admin_id)

    logger.info("Worker: legislation sync completed")


async def run_ccn_reference_refresh(ctx: dict) -> None:
    """Liste des conventions proposées aux utilisateurs, relue depuis KALI.

    Conventions en vigueur étendues ET non étendues, seulement celles qui ont
    au moins un texte en vigueur (installables). Mensuel + bouton admin."""
    import time as _time

    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "ccn_reference")
    t0 = _time.perf_counter()
    try:
        from app.services.kali_service import KaliService

        async with session_factory() as db:
            result = await KaliService().refresh_ccn_reference(db)
        logger.info(
            "Worker: CCN reference refresh — %d créées (%s), %d mises à jour, "
            "%d non installables, %d erreurs",
            result.created,
            ", ".join(result.created_idcc[:50]),
            result.updated,
            result.not_installable,
            result.errors,
        )
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.containers,
            items_created=result.created,
            items_updated=result.updated,
            items_skipped=result.not_installable,
            errors=result.errors,
            error_message="; ".join(result.error_messages[:5]) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: CCN reference refresh failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc)[:500],
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def run_ani_sync(ctx: dict) -> None:
    """Cron mensuel — ANI (accords nationaux interprofessionnels) encore applicables.

    Ajoute les nouveaux textes (base + avenants), réingère ceux modifiés dans
    KALI et retire ceux abrogés, périmés ou dénoncés.
    """
    import time as _time

    from app.models.user import User

    session_factory = ctx["session_factory"]
    logger.info("Worker: ANI sync started")
    sync_log_id = await _create_sync_log(session_factory, "ani")
    t0 = _time.perf_counter()
    try:
        from app.services.kali_service import KaliService

        async with session_factory() as db:
            admin_result = await db.execute(
                select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
            )
            admin = admin_result.scalar_one_or_none()
            if not admin:
                logger.error("No active admin user found — cannot run ANI sync")
                await _finish_sync_log(
                    session_factory,
                    sync_log_id,
                    success=False,
                    errors=1,
                    error_message="no active admin user",
                    duration_ms=int((_time.perf_counter() - t0) * 1000),
                )
                return

            result = await KaliService().sync_ani(db, admin.id)

        logger.info(
            "Worker: ANI sync completed — %d listés, %d créés, %d maj, %d retirés, "
            "%d inchangés, %d erreurs",
            result.fetched,
            result.created,
            result.updated,
            result.removed,
            result.skipped,
            result.errors,
        )
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=result.errors == 0,
            items_fetched=result.fetched,
            items_created=result.created,
            items_updated=result.updated + result.removed,
            items_skipped=result.skipped,
            errors=result.errors,
            error_message="; ".join(result.error_messages[:5]) or None,
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
    except Exception as exc:
        logger.exception("Worker: ANI sync failed")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message=str(exc),
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )


async def _run_jurisprudence_passes(
    db,
    session_factory,
    admin_id,
    date_start,
    date_end,
    *,
    cc_max_decisions: int | None = None,
    ca_max_decisions: int | None = 0,
) -> None:
    """Run the jurisprudence passes (Cass soc/cr/comm/civ2 + CA soc + Conseil constit).

    Factorisé pour être réutilisé par run_scheduled_sync (cron auto) et
    run_full_jurisprudence_sync (déclenchement manuel admin). Aussi
    réutilisé par run_jurisprudence_initialization avec des fenêtres
    plus larges (1 an Cass, 3 mois CA) et des caps plus hauts.

    Chaque passe écrit son propre SyncLog row avec sync_type='jurisprudence'.
    Les exceptions sont systématiquement persistées dans error_message
    pour ne plus jamais avoir d'échecs silencieux.
    """
    import time as _time
    import traceback
    from datetime import UTC, datetime

    from app.models.sync_log import SyncLog
    from app.services.judilibre_service import JudilibreService

    juris_service = JudilibreService()

    # Valid Judilibre chamber codes : soc, cr (criminelle), comm (commerciale),
    # civ2 (sécurité sociale et AT/MP), pl (Assemblée plénière), mi (chambre
    # mixte). 3e élément = publication : None pour la chambre sociale (TOUTES
    # les décisions, inédits inclus, ~170/mois — cœur du droit du travail),
    # "b" (Bulletin) pour les autres chambres (volume + pertinence). AP et MI
    # sont rares mais font jurisprudence pour toutes les chambres.
    cc_passes = [
        ("Cass. soc", "soc", None),
        ("Cass. cr (criminelle)", "cr", "b"),
        ("Cass. comm (commerciale)", "comm", "b"),
        ("Cass. civ2 (sécu / AT-MP)", "civ2", "b"),
        ("Cass. AP (Assemblée plénière)", "pl", "b"),
        ("Cass. mi (Chambre mixte)", "mi", "b"),
    ]

    for pass_label, chamber_code, pub in cc_passes:
        t_start = _time.perf_counter()
        sync_log = SyncLog(
            sync_type="jurisprudence",
            status="running",
            started_at=datetime.now(UTC),
        )
        db.add(sync_log)
        await db.commit()
        try:
            result = await juris_service.sync(
                db=db,
                user_id=admin_id,
                date_start=date_start,
                date_end=date_end,
                jurisdiction="cc",
                chamber=chamber_code,
                publication=pub,
                source_type="arret_cour_cassation",
                max_decisions=cc_max_decisions,
            )
            duration = int((_time.perf_counter() - t_start) * 1000)
            sync_log.status = "success" if result.errors == 0 else "error"
            sync_log.items_fetched = result.total_fetched
            sync_log.items_created = result.new_ingested
            sync_log.items_skipped = result.already_exists + result.filtered_out
            sync_log.errors = result.errors
            sync_log.error_message = (
                "; ".join(result.error_messages[:3]) if result.error_messages else None
            )
            sync_log.duration_ms = duration
            sync_log.completed_at = datetime.now(UTC)
            await db.commit()
            logger.info(
                "Jurisprudence pass %s: %d new, %d skipped, %d errors (%.1fs)",
                pass_label,
                result.new_ingested,
                result.already_exists,
                result.errors,
                duration / 1000,
            )
        except Exception as exc:
            # A failed commit leaves the session unusable: reset it so this log
            # is closed and the remaining passes still run.
            await db.rollback()
            sync_log.status = "error"
            sync_log.errors = 1
            # Persist the actual exception so it surfaces in the UI and
            # in /admin/health/corpus instead of being lost in container logs.
            sync_log.error_message = (
                f"{type(exc).__name__}: {str(exc)[:300]}\n"
                f"{traceback.format_exc().splitlines()[-1] if traceback.format_exc() else ''}"
            )[:500]
            sync_log.completed_at = datetime.now(UTC)
            sync_log.duration_ms = int((_time.perf_counter() - t_start) * 1000)
            await db.commit()
            logger.exception("Jurisprudence pass %s failed", pass_label)

    # CA collection is durable and paced separately; no chamber or total cap.
    if ca_max_decisions != 0:
        await juris_service.sync_ca_chambre_sociale(
            db=db,
            user_id=admin_id,
            date_start=date_start,
            date_end=date_end,
        )

    # 6th pass: Conseil constitutionnel via PISTE Légifrance (different service)
    cc_t0 = _time.perf_counter()
    cc_log = SyncLog(
        sync_type="jurisprudence",
        status="running",
        started_at=datetime.now(UTC),
    )
    db.add(cc_log)
    await db.commit()
    try:
        from app.services.conseil_constit_service import ConseilConstitService

        cc_service = ConseilConstitService()
        cc_result = await cc_service.sync(
            db=db,
            user_id=admin_id,
            date_start=date_start,
            date_end=date_end,
            max_decisions=30,
        )
        duration = int((_time.perf_counter() - cc_t0) * 1000)
        cc_log.status = "success" if cc_result.errors == 0 else "error"
        cc_log.items_fetched = cc_result.total_fetched
        cc_log.items_created = cc_result.new_ingested
        cc_log.items_skipped = cc_result.already_exists
        cc_log.errors = cc_result.errors
        cc_log.error_message = (
            "; ".join(cc_result.error_messages[:3]) if cc_result.error_messages else None
        )
        cc_log.duration_ms = duration
        cc_log.completed_at = datetime.now(UTC)
        await db.commit()
        logger.info(
            "Jurisprudence pass Conseil constit: %d new, %d skipped, %d errors (%.1fs)",
            cc_result.new_ingested,
            cc_result.already_exists,
            cc_result.errors,
            duration / 1000,
        )
    except Exception as exc:
        await db.rollback()
        cc_log.status = "error"
        cc_log.errors = 1
        cc_log.error_message = f"{type(exc).__name__}: {str(exc)[:300]}"
        cc_log.completed_at = datetime.now(UTC)
        cc_log.duration_ms = int((_time.perf_counter() - cc_t0) * 1000)
        await db.commit()
        logger.exception("Jurisprudence pass Conseil constit failed")


async def run_full_jurisprudence_sync(ctx: dict, user_id: str) -> None:
    """Manuel : déclenche les passes jurisprudence (Cass soc/cr/comm/civ2 + CA soc + Conseil constit).

    Identique à ce que fait le cron auto pour la jurisprudence, mais
    déclenchable depuis l'admin via le bouton 'Jurisprudence' du SyncBanner.
    Fenêtre 30 jours, cap CA à 300 décisions.
    """  # noqa: E501 -- Preserve literal text.
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.models.user import User

    logger.info("Worker: full jurisprudence sync started")
    session_factory = ctx["session_factory"]
    async with session_factory() as db:
        # Find admin user (le user_id passé par l'API peut être un user normal)
        admin = (
            await db.execute(
                select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
            )
        ).scalar_one_or_none()
        admin_id = admin.id if admin else uuid.UUID(user_id)

        date_end = date.today()
        date_start = date_end - timedelta(days=30)
        await _run_jurisprudence_passes(
            db, session_factory, admin_id, date_start, date_end, ca_max_decisions=None
        )

    logger.info("Worker: full jurisprudence sync completed")


async def run_custom_jurisprudence_sync(
    ctx: dict,
    user_id: str,
    *,
    source: str,
    date_start: str,
    date_end: str,
    max_decisions: int | None = None,
) -> None:
    """Synchronisation jurisprudence personnalisée (1 source + 1 plage choisie).

    Lancée depuis le formulaire admin /admin/corpus → "Synchronisation
    personnalisée". Dispatch vers le bon service selon la source :
      - cass_*       → JudilibreService.sync (jurisdiction=cc)
      - ca_soc       → JudilibreService.sync_ca_chambre_sociale
      - conseil_constit → ConseilConstitService.sync

    Écrit un SyncLog row pour la traçabilité dans /admin/corpus. Idempotent
    grâce à la dédup par numéro de pourvoi (Cass / CA) ou CID (Conseil constit).
    """
    import time as _time
    import traceback
    from datetime import UTC, datetime
    from datetime import date as _date

    from sqlalchemy import select

    from app.models.sync_log import SyncLog
    from app.models.user import User
    from app.services.judilibre_service import SOURCE_DEFINITIONS, JudilibreService

    if source not in SOURCE_DEFINITIONS:
        logger.error("Custom sync: source inconnue '%s'", source)
        return
    spec = SOURCE_DEFINITIONS[source]
    ds = _date.fromisoformat(date_start)
    de = _date.fromisoformat(date_end)

    logger.info(
        "Worker: custom jurisprudence sync started (source=%s, %s → %s, cap=%s)",
        source,
        ds,
        de,
        max_decisions,
    )
    session_factory = ctx["session_factory"]

    async with session_factory() as db:
        admin = (
            await db.execute(
                select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
            )
        ).scalar_one_or_none()
        admin_id = admin.id if admin else uuid.UUID(user_id)

        if spec["service"] == "judilibre_ca":
            await JudilibreService().sync_ca_chambre_sociale(
                db=db,
                user_id=admin_id,
                date_start=ds,
                date_end=de,
            )
            return

        sync_log = SyncLog(
            sync_type="jurisprudence",
            status="running",
            started_at=datetime.now(UTC),
        )
        db.add(sync_log)
        await db.commit()

        t0 = _time.perf_counter()
        try:
            if spec["service"] == "judilibre":
                service = JudilibreService()
                result = await service.sync(
                    db=db,
                    user_id=admin_id,
                    date_start=ds,
                    date_end=de,
                    jurisdiction=spec["jurisdiction"],
                    chamber=spec["chamber"],
                    publication=spec["publication"],
                    source_type=spec["source_type"],
                    max_decisions=max_decisions,
                )
                fetched = result.total_fetched
                created = result.new_ingested
                skipped = result.already_exists + result.filtered_out
                errors = result.errors
                error_msgs = result.error_messages
            elif spec["service"] == "conseil_constit":
                from app.services.conseil_constit_service import ConseilConstitService

                cc_service = ConseilConstitService()
                result = await cc_service.sync(
                    db=db,
                    user_id=admin_id,
                    date_start=ds,
                    date_end=de,
                    max_decisions=max_decisions,
                )
                fetched = result.total_fetched
                created = result.new_ingested
                skipped = result.already_exists
                errors = result.errors
                error_msgs = result.error_messages
            else:
                raise ValueError(f"Service inconnu : {spec['service']}")

            duration = int((_time.perf_counter() - t0) * 1000)
            sync_log.status = "success" if errors == 0 else "error"
            sync_log.items_fetched = fetched
            sync_log.items_created = created
            sync_log.items_skipped = skipped
            sync_log.errors = errors
            sync_log.error_message = "; ".join(error_msgs[:3]) if error_msgs else None
            sync_log.duration_ms = duration
            sync_log.completed_at = datetime.now(UTC)
            await db.commit()
            logger.info(
                "Custom sync %s done: %d new, %d skipped, %d errors (%.1fs)",
                source,
                created,
                skipped,
                errors,
                duration / 1000,
            )
        except Exception as exc:
            # A failed commit leaves the session unusable: reset it so this log
            # is closed and the remaining passes still run.
            await db.rollback()
            sync_log.status = "error"
            sync_log.errors = 1
            sync_log.error_message = (
                f"{type(exc).__name__}: {str(exc)[:300]}\n"
                f"{traceback.format_exc().splitlines()[-1] if traceback.format_exc() else ''}"
            )[:500]
            sync_log.completed_at = datetime.now(UTC)
            sync_log.duration_ms = int((_time.perf_counter() - t0) * 1000)
            await db.commit()
            logger.exception("Custom sync %s failed", source)


async def run_jurisprudence_initialization(ctx: dict, user_id: str) -> None:
    """Initialisation one-shot du corpus jurisprudence.

    À cliquer UNE SEULE FOIS depuis l'admin pour rattraper :
      - Cass soc / cr / comm / civ2 publiés sur 1 an
      - Cours d’appel, toutes chambres, sur un an (reprise automatique)
      - Conseil constit sur 1 an

    Les passes Cass utilisent ``cc_max_decisions=None`` (pas de cap),
    et les caps des passes CA sont relevés. La déduplication par numéro
    de pourvoi protège contre les doublons si jamais on relance.
    """
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.models.user import User

    logger.info("Worker: jurisprudence initialization started (one-shot)")
    session_factory = ctx["session_factory"]
    async with session_factory() as db:
        admin = (
            await db.execute(
                select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
            )
        ).scalar_one_or_none()
        admin_id = admin.id if admin else uuid.UUID(user_id)

        # Phase A : Cass sur 1 an publiés (pas de cap → tout ce qui a été publié)
        date_end = date.today()
        date_start = date_end - timedelta(days=365)
        logger.info(
            "Init phase A: Cass passes (1 an) %s → %s",
            date_start,
            date_end,
        )
        await _run_jurisprudence_passes(
            db,
            session_factory,
            admin_id,
            date_start,
            date_end,
            cc_max_decisions=None,
            ca_max_decisions=0,  # CA fait en phase B
        )

        # CA: all chambers over the same one-year initialization window.
        from app.services.judilibre_service import JudilibreService

        await JudilibreService().sync_ca_chambre_sociale(
            db=db,
            user_id=admin_id,
            date_start=date_start,
            date_end=date_end,
        )

    logger.info("Worker: jurisprudence initialization completed")


async def run_scheduled_sync(ctx: dict) -> None:
    """Tâche planifiée bimensuelle : sync jurisprudence + rotation CCN."""

    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, select

    from app.models.ccn import OrganisationConvention
    from app.models.sync_log import SyncLog
    from app.models.user import User

    session_factory = ctx["session_factory"]
    logger.info("Worker: scheduled sync started")

    async with session_factory() as db:
        # Find admin user for ownership of new documents
        admin_result = await db.execute(
            select(User).where(User.role == "admin", User.is_active.is_(True)).limit(1)
        )
        admin = admin_result.scalar_one_or_none()
        if not admin:
            logger.error("No active admin user found — cannot run scheduled sync")
            return
        admin_id = admin.id

        # --- 1. Jurisprudence sync (6 passes : Cass × 3 + CA + CE + Conseil constit) ---
        # Délégué au helper réutilisable pour rester en sync avec
        # run_full_jurisprudence_sync (déclencheur manuel admin).
        date_end = date.today()
        date_start = date_end - timedelta(days=30)
        await _run_jurisprudence_passes(
            db, session_factory, admin_id, date_start, date_end, ca_max_decisions=0
        )

        # --- 2. CCN rotation sync ---
        # Get 10-15 distinct installed CCN, oldest synced first
        ccn_result = await db.execute(
            select(
                OrganisationConvention.idcc,
                func.min(OrganisationConvention.last_synced_at).label("oldest_sync"),
            )
            .where(OrganisationConvention.status.in_(["ready", "error"]))
            .group_by(OrganisationConvention.idcc)
            .order_by(func.min(OrganisationConvention.last_synced_at).nulls_first())
            .limit(15)
        )
        ccn_to_sync = [row[0] for row in ccn_result.all()]

        if ccn_to_sync:
            logger.info(
                "Scheduled sync: %d CCN to check: %s",
                len(ccn_to_sync),
                ", ".join(ccn_to_sync),
            )
            try:
                from app.services.kali_service import KaliService

                kali = KaliService()
                bulk_result = await kali.bulk_sync_ccn(
                    db=db,
                    idcc_list=ccn_to_sync,
                    user_id=admin_id,
                )

                # Log each CCN result
                for detail in bulk_result.details:
                    ccn_log = SyncLog(
                        sync_type="ccn",
                        idcc=detail.idcc,
                        status="error"
                        if detail.error
                        else ("success" if detail.update_needed else "no_change"),
                        items_fetched=detail.articles_count,
                        items_created=1 if detail.new_document_id else 0,
                        items_updated=0,
                        items_skipped=0 if detail.update_needed else 1,
                        errors=1 if detail.error else 0,
                        error_message=detail.error,
                        started_at=datetime.now(UTC),
                        completed_at=datetime.now(UTC),
                    )
                    db.add(ccn_log)

                await db.commit()
                logger.info(
                    "Scheduled sync: CCN done — %d checked, %d updated, %d unchanged, %d errors",
                    bulk_result.total_idcc,
                    bulk_result.updates_needed,
                    bulk_result.skipped_identical,
                    bulk_result.errors,
                )
            except Exception:
                logger.exception("Scheduled sync: CCN bulk sync failed")
        else:
            logger.info("Scheduled sync: no CCN installed, skipping")

        # BOCC has its own daily catalog/review job. Do not run a second,
        # weekly admission path as part of the other source synchronizations.

        # Legal codes are maintained by Saturday run_legislation_sync.

    logger.info("Worker: scheduled sync completed")


async def run_bocc_backfill(ctx: dict, user_id: str) -> None:
    """Tâche de backfill complet des BOCC (3 dernières années)."""
    logger.info("Worker: BOCC backfill started")
    session_factory = ctx["session_factory"]
    try:
        from app.services.bocc_service import BoccService

        service = BoccService()
        async with session_factory() as db:
            result = await service.backfill_all(db, uuid.UUID(user_id))
        logger.info(
            "Worker: BOCC backfill completed — %d issues (%d processed, %d skipped), "
            "%d avenants, %d ingested, %d errors",
            result.total_issues,
            result.issues_processed,
            result.issues_skipped,
            result.total_avenants,
            result.total_ingested,
            result.total_errors,
        )
    except Exception:
        logger.exception("Worker: BOCC backfill failed")


async def run_billing_lifecycle(ctx: dict) -> None:
    """Daily billing lifecycle job.

    - Sends trial reminders J-7 / J-3 / J-1 to any trial ending exactly that
      many days from now.
    - Suspends trials whose expiry is in the past (status='trialing' →
      'suspended') and sends the final notice email.
    - After an unconverted trial: feedback question at J+3 and data deletion
      warning at J+23 (purge at J+30).
    - Revokes expired 'invite' plans back to 'gratuit' (existing behaviour
      preserved via plan_service.resolve_expired_plans).

    Idempotent: we trigger reminders only when the remaining-days count lands
    on one of the exact values (7/3/1). Since the cron runs once a day, each
    account receives each reminder at most once.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app.core.config import settings as app_settings
    from app.core.plans import GRACE_AFTER_TRIAL_END_DAYS
    from app.models.account import Account
    from app.models.user import User
    from app.services.email.sender import send_email
    from app.services.email.templates import (
        render_trial_deletion_warning_email,
        render_trial_expired_email,
        render_trial_feedback_email,
        render_trial_reminder_email,
    )
    from app.services.plan_service import resolve_expired_plans
    from app.services.trial_feedback_service import (
        DELETION_WARNING_EMAIL_DAY,
        FEEDBACK_EMAIL_DAY,
        REASONS,
        feedback_url,
    )

    logger.info("Worker: billing lifecycle job started")
    session_factory = ctx["session_factory"]
    now = datetime.now(UTC)
    upgrade_url = f"{app_settings.frontend_url}/billing"

    reminders_sent = 0
    expirations = 0
    post_trial_emails = 0

    async with session_factory() as db:
        # 1) Revoke expired 'invite' plans (existing behaviour)
        try:
            revoked = await resolve_expired_plans(db)
            if revoked:
                logger.info("Worker: revoked %d expired 'invite' plans", revoked)
        except Exception:
            logger.exception("Worker: resolve_expired_plans failed")

        # 2) Process trial accounts (plan='gratuit')
        result = await db.execute(select(Account).where(Account.plan == "gratuit"))
        trial_accounts = list(result.scalars())

        for account in trial_accounts:
            if account.plan_expires_at is None:
                continue

            owner = await db.get(User, account.owner_id)
            if owner is None or not owner.is_active:
                continue

            expires_at = account.plan_expires_at
            if expires_at.tzinfo is None:  # SQLite (tests) returns naive datetimes
                expires_at = expires_at.replace(tzinfo=UTC)
            remaining = (expires_at - now).total_seconds() / 86400

            # Reminders — fire on days where remaining lands in [n-1, n]
            # (cron runs once a day, so this window covers exactly one tick).
            # J-7 gives time to consider + compare, J-1 creates urgency.
            # J-3 intentionally skipped to avoid perceived spam so close to J-1.
            if account.status in ("trialing", "active"):
                if 6 <= remaining < 7:
                    subject, html = render_trial_reminder_email(
                        full_name=owner.full_name,
                        days_remaining=7,
                        upgrade_url=upgrade_url,
                    )
                    await send_email(owner.email, owner.full_name, subject, html)
                    reminders_sent += 1
                elif 0 <= remaining < 1:
                    subject, html = render_trial_reminder_email(
                        full_name=owner.full_name,
                        days_remaining=1,
                        upgrade_url=upgrade_url,
                    )
                    await send_email(owner.email, owner.full_name, subject, html)
                    reminders_sent += 1

            # Expiration — only once per account (status transition).
            if remaining < 0 and account.status != "suspended":
                subject, html = render_trial_expired_email(
                    full_name=owner.full_name,
                    upgrade_url=upgrade_url,
                )
                await send_email(owner.email, owner.full_name, subject, html)
                account.status = "suspended"
                expirations += 1
                continue

            # After an unconverted trial: one question at J+3, deletion
            # warning at J+23. Same once-a-day window as the reminders.
            if account.status == "suspended" and remaining < 0:
                elapsed = -remaining
                deletion_at = expires_at + timedelta(days=GRACE_AFTER_TRIAL_END_DAYS)
                if FEEDBACK_EMAIL_DAY <= elapsed < FEEDBACK_EMAIL_DAY + 1:
                    subject, html = render_trial_feedback_email(
                        full_name=owner.full_name,
                        choices=[(r.label, feedback_url(account.id, r.code)) for r in REASONS],
                        deletion_at=deletion_at,
                        upgrade_url=upgrade_url,
                        review_url=app_settings.google_review_url,
                    )
                    await send_email(owner.email, owner.full_name, subject, html)
                    post_trial_emails += 1
                elif DELETION_WARNING_EMAIL_DAY <= elapsed < DELETION_WARNING_EMAIL_DAY + 1:
                    subject, html = render_trial_deletion_warning_email(
                        full_name=owner.full_name,
                        deletion_at=deletion_at,
                        upgrade_url=upgrade_url,
                    )
                    await send_email(owner.email, owner.full_name, subject, html)
                    post_trial_emails += 1

        await db.commit()

    logger.info(
        "Worker: billing lifecycle done — %d reminders sent, %d trials expired, "
        "%d post-trial emails sent",
        reminders_sent,
        expirations,
        post_trial_emails,
    )


async def run_data_retention_purge(ctx: dict) -> None:
    """Daily GDPR purge.

    Deletes accounts that have exceeded their retention window:
      - trial ended 30 days ago and never converted,
      - voluntarily canceled 30 days ago,
      - suspended for non-payment for 60 days.

    Operates in dedicated sessions, one per candidate, so a failure on one
    account doesn't block the others. Idempotent: once purged, the account
    row is gone, so the candidate query will no longer match.
    """
    from app.services.data_retention_service import DataRetentionService

    logger.info("Worker: data retention purge started")
    session_factory = ctx["session_factory"]

    purged = 0
    failed = 0

    async with session_factory() as db:
        service = DataRetentionService(db)
        try:
            candidates = await service.find_candidates()
        except Exception:
            logger.exception("Worker: failed to resolve purge candidates")
            return

    logger.info("Worker: %d account(s) eligible for purge", len(candidates))

    for candidate in candidates:
        async with session_factory() as db:
            service = DataRetentionService(db)
            try:
                summary = await service.purge_account(candidate.account_id)
                logger.info(
                    "Worker: purged account %s (%s) — reason=%s summary=%s",
                    candidate.account_id,
                    candidate.owner_email,
                    candidate.reason,
                    summary,
                )
                purged += 1
            except Exception:
                logger.exception(
                    "Worker: purge failed for account %s (%s)",
                    candidate.account_id,
                    candidate.owner_email,
                )
                failed += 1

    logger.info(
        "Worker: data retention purge done — %d purged, %d failed",
        purged,
        failed,
    )


async def run_ccn_blue_green_cleanup(
    ctx: dict,
    old_doc_ids: list[str],
    attempt: int = 0,
    replacement_ids: list[str] | None = None,
) -> None:
    """Remove superseded public documents once their replacement is indexed.

    A replacement still being indexed keeps the old document; the job then
    checks again later (every 5 min, for up to 6 h) instead of giving up and
    leaving both versions in the corpus."""
    logger.info("Worker: blue-green cleanup for %d old doc(s): %s", len(old_doc_ids), old_doc_ids)
    session_factory = ctx["session_factory"]
    try:
        from app.models.document import Document
        from app.services.kali_service import KaliService

        async with session_factory() as db:
            cleaned = await KaliService._cleanup_old_ccn_docs(db, old_doc_ids, replacement_ids)
            remaining = [
                doc_id
                for doc_id in old_doc_ids
                if await db.get(Document, uuid.UUID(doc_id)) is not None
            ]
        logger.info(
            "Worker: blue-green cleanup — %d doc(s) removed, %d waiting", cleaned, len(remaining)
        )
        if remaining and attempt < _CLEANUP_MAX_ATTEMPTS:
            from app.rag.tasks import get_arq_pool

            pool = await get_arq_pool()
            await pool.enqueue_job(
                "run_ccn_blue_green_cleanup",
                remaining,
                attempt + 1,
                replacement_ids=replacement_ids,
                _job_id=f"ccn_cleanup_{'_'.join(remaining[:3])}_{attempt + 1}",
                _defer_by=_CLEANUP_RETRY_SECONDS,
            )
        elif remaining:
            logger.error(
                "Worker: blue-green cleanup gave up, old doc(s) kept: %s (replacement not ready)",
                remaining,
            )
    except Exception:
        logger.exception("Worker: blue-green cleanup failed for docs %s", old_doc_ids)


_CLEANUP_RETRY_SECONDS = 300
_CLEANUP_MAX_ATTEMPTS = 72


async def run_daily_bocc_check(ctx: dict) -> None:
    """Scan published BOCC catalogs, including late issues and failed attempts.

    At most five issues per daily run, one attempt each; no immediate retry.
    Successful issues are skipped. A failed attempt waits at least 24 hours.
    """
    import datetime as dt
    import time as _time

    session_factory = ctx["session_factory"]
    sync_log_id = await _create_sync_log(session_factory, "bocc")
    t0 = _time.perf_counter()

    # Récupère un admin pour attribuer la sync (n'importe lequel — utilisé
    # uniquement pour le champ user_id côté audit).
    async with session_factory() as db:
        from app.models.user import User

        admin_q = await db.execute(select(User).where(User.role == "admin").limit(1))
        admin = admin_q.scalar_one_or_none()
    if admin is None:
        logger.warning("Daily BOCC check: aucun admin trouvé, skip")
        await _finish_sync_log(
            session_factory,
            sync_log_id,
            success=False,
            errors=1,
            error_message="Aucun admin pour attribuer la sync",
            duration_ms=int((_time.perf_counter() - t0) * 1000),
        )
        return
    admin_id = admin.id

    from datetime import UTC, datetime

    from app.models.bocc_issue import BoccIssue
    from app.services.bocc_service import BoccService

    bocc_service = BoccService()

    today = dt.date.today()
    total_found = 0
    total_ingested = 0
    total_processed = 0
    total_skipped = 0
    total_errors = 0
    error_messages: list[str] = []
    candidates: list[tuple[int, int, str]] = []
    for catalog_year in range(2023, today.year + 1):
        try:
            archives = await bocc_service.discover_archives(catalog_year)
            candidates.extend((int(code[:4]), int(code[4:]), url) for code, url in archives.items())
        except Exception as exc:
            total_errors += 1
            error_messages.append(f"Catalogue {catalog_year}: {str(exc)[:120]}")
            logger.exception("Daily BOCC: catalogue %s indisponible", catalog_year)

    attempts = 0
    async with session_factory() as db:
        history = (await db.execute(select(BoccIssue))).scalars().all()
        # New publications first, then oldest failed attempts: permanently
        # broken archives cannot monopolize the daily batch.
        attempt_dates = {item.numero: item.processed_at.timestamp() for item in history}
        candidates.sort(
            key=lambda item: (
                attempt_dates.get(f"{item[0]}-{item[1]:02d}", float("-inf")),
                item[0],
                item[1],
            )
        )
        for year, week, archive_url in candidates:
            numero = f"{year}-{week:02d}"
            existing = await db.execute(select(BoccIssue).where(BoccIssue.numero == numero))
            previous = existing.scalar_one_or_none()
            if previous is not None:
                last_attempt = previous.processed_at
                if last_attempt.tzinfo is None:
                    last_attempt = last_attempt.replace(tzinfo=UTC)
                if previous.status in {"processed", "review_pending"} or datetime.now(
                    UTC
                ) - last_attempt < dt.timedelta(hours=24):
                    total_skipped += 1
                    continue
            if attempts >= 5:
                break
            attempts += 1
            try:
                res = await bocc_service.process_issue(
                    db,
                    year,
                    week,
                    admin_id,
                    archive_url=archive_url,
                )
                if res.not_yet_available:
                    logger.info("Daily BOCC: %s pas encore publié, skip", numero)
                    continue
                if previous is not None:
                    await db.refresh(previous)
                bocc_service.record_result(db, previous, year, week, res)
                await db.commit()
                total_found += res.avenants_found
                total_ingested += res.avenants_ingested
                total_errors += res.errors
                total_processed += 1
                if res.error_messages:
                    error_messages.extend(res.error_messages[:2])
                logger.info(
                    "Daily BOCC: %s traité — %d trouvés, %d ingérés",
                    numero,
                    res.avenants_found,
                    res.avenants_ingested,
                )
            except Exception as exc:
                await db.rollback()
                logger.exception("Daily BOCC: %s a échoué", numero)
                total_errors += 1
                error_messages.append(f"{numero}: {str(exc)[:120]}")

    await _finish_sync_log(
        session_factory,
        sync_log_id,
        success=total_errors == 0,
        items_fetched=total_found,
        items_created=total_ingested,
        items_skipped=total_skipped,
        errors=total_errors,
        error_message="; ".join(error_messages[:3]) if error_messages else None,
        duration_ms=int((_time.perf_counter() - t0) * 1000),
    )
    logger.info(
        "Daily BOCC check done — %d traité, %d skip (déjà fait ou pas publié), %d erreurs",
        total_processed,
        total_skipped,
        total_errors,
    )


def _parse_redis_settings() -> RedisSettings:
    """Parse REDIS_URL into ARQ RedisSettings."""
    from urllib.parse import urlparse

    parsed = urlparse(settings.redis_url)
    return RedisSettings(
        host=parsed.hostname or "localhost",
        port=parsed.port or 6379,
        password=parsed.password,
        database=int(parsed.path.lstrip("/") or 0),
        conn_timeout=10,
        conn_retries=3,
        conn_retry_delay=1,
    )


async def run_quality_review(ctx: dict, message_id: str) -> dict:
    """Automated quality review of one answer (shadow mode: recorded, nobody alerted)."""
    from app.core.database import async_session_factory
    from app.services.quality_review.service import run_quality_review as review_answer

    async with async_session_factory() as session:
        review = await review_answer(session, uuid.UUID(message_id))
        return {"status": review.status if review else "not_reviewed"}


async def run_model_health_check(ctx: dict) -> dict:
    """Daily real call to every OpenAI model we use or offer (incident 18/12/2026)."""
    from app.core.database import async_session_factory
    from app.services.model_health import run_model_checks

    async with async_session_factory() as session:
        results = await run_model_checks(session)
    failed = [r.model for r in results if not r.ok]
    logger.info("Model health check: %d checked, unavailable=%s", len(results), failed)
    return {"checked": len(results), "unavailable": failed}


async def run_emailing_campaigns(ctx: dict) -> None:
    """Hourly job: process active email campaigns and send pending emails."""
    from app.core.database import async_session_factory
    from app.services.emailing_service import process_campaign_emails

    async with async_session_factory() as session:
        total = await process_campaign_emails(session)
        logger.info("Emailing campaigns cron completed: %d emails sent", total)


async def run_judilibre_ca_collection(ctx: dict) -> dict:
    """One collector at a time, including across overlapping worker restarts."""
    from sqlalchemy import text

    from app.services.judilibre_ca_sync import collect_tick

    if not settings.judilibre_ca_collection_enabled:
        return {"status": "paused"}

    # Separate transaction: importer commits must not release this lock.
    # The context releases it on success, exception, cancellation or crash.
    async with ctx["engine"].begin() as connection:
        locked = await connection.scalar(text("SELECT pg_try_advisory_xact_lock(20261008, 1)"))
        if not locked:
            return {"status": "already_running"}
        return await collect_tick(ctx["session_factory"], ctx["redis"])


async def run_curated_sources_sync(ctx: dict) -> dict:
    """Maintain only explicitly admitted guides and CPC articles, with a run budget."""
    import time as _time

    from sqlalchemy import text

    from app.services.curated_source_service import CuratedSourceService

    session_factory = ctx["session_factory"]
    async with ctx["engine"].begin() as lock_connection:
        locked = await lock_connection.scalar(text("SELECT pg_try_advisory_xact_lock(20261008, 2)"))
        if not locked:
            return {"status": "already_running"}
        log_id = await _create_sync_log(session_factory, "curated_sources")
        start = _time.perf_counter()
        try:
            async with session_factory() as db:
                result = await CuratedSourceService().sync(db)
            problems = [
                r.get("name", r["key"]) + ": " + r.get("error", r["status"])
                for r in result["sources"]
                if r["status"] not in {"updated", "unchanged", "disabled"}
            ]
            await _finish_sync_log(
                session_factory,
                log_id,
                success=not problems,
                items_fetched=result["checked"],
                items_updated=result["updated"],
                items_skipped=result["unchanged"],
                errors=result["errors"],
                error_message="; ".join(problems)[:1500] or None,
                duration_ms=int((_time.perf_counter() - start) * 1000),
            )
            return result
        except Exception as exc:
            await _finish_sync_log(
                session_factory,
                log_id,
                success=False,
                errors=1,
                error_message=str(exc)[:500],
                duration_ms=int((_time.perf_counter() - start) * 1000),
            )
            raise


async def run_social_ca_sync(ctx: dict) -> dict:
    """Daily scoped CA maintenance; the former all-matters collector remains paused."""
    import time as _time

    from sqlalchemy import text

    from app.services.social_ca_service import SocialCaService

    factory = ctx["session_factory"]
    async with ctx["engine"].begin() as lock_connection:
        locked = await lock_connection.scalar(text("SELECT pg_try_advisory_xact_lock(20261008, 3)"))
        if not locked:
            return {"status": "already_running"}
        log_id = await _create_sync_log(factory, "social_ca")
        start = _time.perf_counter()
        try:
            async with factory() as db:
                result = await SocialCaService().sync(db)
            pending = result["remaining_eligible"]
            message = "; ".join(result["errors"])
            if pending:
                message = "; ".join(
                    filter(
                        None,
                        [
                            message,
                            f"{pending} décisions en attente des prochains passages quotidiens "
                            "(plafonds de documents et de tokens).",
                        ],
                    )
                )
            await _finish_sync_log(
                factory,
                log_id,
                success=not result["errors"],
                deferred=bool(pending),
                items_fetched=result["inventoried"],
                items_created=result["created"],
                items_updated=result["recovered"],
                items_skipped=result["existing"],
                errors=len(result["errors"]),
                error_message=message[:500] or None,
                duration_ms=int((_time.perf_counter() - start) * 1000),
            )
            return result
        except Exception as exc:
            await _finish_sync_log(
                factory,
                log_id,
                success=False,
                errors=1,
                error_message=str(exc)[:500],
                duration_ms=int((_time.perf_counter() - start) * 1000),
            )
            raise


# Apply before cron construction so scheduled and manually queued jobs use the same observer.
for _job_name, _job_function in list(globals().items()):
    if _job_name.startswith("run_") and asyncio.iscoroutinefunction(_job_function):
        globals()[_job_name] = observed_job(_job_function)


class WorkerSettings:
    functions = [
        run_ingestion,
        run_judilibre_ca_collection,
        run_storage_recovery,
        run_judilibre_sync,
        run_full_jurisprudence_sync,
        run_jurisprudence_initialization,
        run_custom_jurisprudence_sync,
        # No stored result: a fixed job id (one install per organisation
        # convention) would otherwise silently refuse a new request for an
        # hour after the previous run, leaving the convention « pending ».
        func(run_kali_install, keep_result=0),
        run_ccn_blue_green_cleanup,
        run_bocc_sync,
        run_bocc_backfill,
        run_code_travail_sync,
        run_code_sync,
        run_all_codes_sync,
        run_jorf_sync,
        run_legislation_sync,
        run_ani_sync,
        run_ccn_reference_refresh,
        run_boss_sync,
        run_scheduled_boss_sync,
        run_scheduled_sync,
        run_jurisprudence_presence_check,
        run_billing_lifecycle,
        run_data_retention_purge,
        run_daily_bocc_check,
        run_curated_sources_sync,
        run_social_ca_sync,
        run_emailing_campaigns,
        run_model_health_check,
        # One try: a failed review is recorded as failed, never retried in a loop.
        func(run_quality_review, keep_result=0, max_tries=1, timeout=600),
    ]
    cron_jobs = [
        cron(run_judilibre_ca_collection, minute=set(range(60)), second=20),
        cron(run_storage_recovery, minute={0, 10, 20, 30, 40, 50}),
        # Corpus juridique réparti sur 2 jours pour lisser la charge API PISTE
        # (codes + jurisprudence + CCN tapent tous le quota PISTE partagé).
        # La fenêtre de 30j gère le chevauchement entre runs : les doublons
        # sont éliminés par la dédup numero_pourvoi/CID/hash.
        #
        # Samedi 2h UTC (~3-4h Paris) — groupe « Lois & codes » : 9 codes + JORF.
        cron(run_legislation_sync, weekday="sat", hour=2, minute=0),
        # Dimanche 2h UTC — groupe « Jurisprudence & conventions » :
        # jurisprudence + rotation CCN. BOCC has its own daily inventory.
        cron(run_scheduled_sync, weekday="sun", hour=2, minute=0),
        # Selected guides and CPC: Saturday, after the main legislation job.
        cron(run_curated_sources_sync, weekday="sat", hour=6, minute=0),
        # Official social NAC categories only, with daily document/token caps.
        cron(run_social_ca_sync, hour=7, minute=0),
        # BOCC : vérification quotidienne (DILA peut publier n'importe quand).
        # Si rien de nouveau, sync_log = success / 0 items (pas une erreur).
        cron(run_daily_bocc_check, hour=2, minute=30),
        # Contrôle de présence jurisprudence : 1er du mois 3h UTC. Repère les
        # arrêts retirés de Judilibre qu'on détient encore (cf. incident
        # 2026-06-23). Lecture seule, signale dans le SyncLog ; la suppression
        # reste manuelle. ~1-2h de scan (12k+ recherches Cass + export CA).
        cron(run_jurisprudence_presence_check, day=1, hour=3, minute=0),
        # ANI (accords nationaux interprofessionnels) : 1er du mois 4h UTC.
        # Idempotent (dédup sur l'id KALITEXT) : le 1er passage fait le backfill
        # 2010→aujourd'hui, les suivants n'ajoutent que le nouvel ANI (~1-3/an).
        cron(run_ani_sync, day=1, hour=4, minute=0),
        # Liste des conventions proposées (nouvelles CCN, statut d'extension) :
        # 1er du mois 4h30 UTC, ~1 000 appels KALI étalés sur ~10 min.
        cron(run_ccn_reference_refresh, day=1, hour=4, minute=30),
        # Daily BOSS sync: new/changed pages are indexed with their version notes.
        cron(run_scheduled_boss_sync, hour=5, minute=0),
        # Billing lifecycle: every day at 9:00 AM UTC (trial reminders + expirations)
        cron(run_billing_lifecycle, hour=9, minute=0),
        # GDPR data retention purge: every day at 10:00 AM UTC (after the
        # billing lifecycle, so newly suspended accounts don't get purged
        # in the same tick they were suspended in).
        cron(run_data_retention_purge, hour=10, minute=0),
        # Emailing campaigns: toutes les heures (24/7). Pour un envoi immédiat
        # sans attendre le prochain passage, l'admin a un bouton « envoyer
        # maintenant » (POST /admin/emailing/run).
        cron(run_emailing_campaigns, minute=0),
        # Modèles OpenAI : un vrai appel par modèle chaque matin (8h15 UTC), avant
        # l'arrivée des clients ; un modèle retiré déclenche une alerte Slack.
        cron(run_model_health_check, hour=8, minute=15),
    ]
    redis_settings = _parse_redis_settings()
    # Borné pour préserver les recherches interactives : chaque ingestion peut
    # lancer jusqu'à 4 appels Voyage en parallèle. Trois jobs donnent donc un
    # plafond de 12 appels, contre 32 auparavant.
    max_jobs = settings.worker_max_jobs
    job_timeout = 14400  # 4h max (BOCC backfill peut prendre plusieurs heures)
    on_startup = on_startup
    on_shutdown = on_shutdown
