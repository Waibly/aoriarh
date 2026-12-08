"""BOSS synchronisation: new and changed pages enter the corpus automatically.

Each page is indexed with the publication notes the BOSS links to it (« notes
de version »), which state when a change applies: a page announcing a future
rule therefore carries its own application date for the answer. Every observed
version is also archived with its source HTML (``common/boss_review/``).
Identical bodies only refresh technical source metadata; no embedding is queued.

Until Nov. 2026 changed pages were only archived for a human review that had
no tool, so the indexed doctrine stayed frozen at July 2026.
"""

import asyncio
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html import unescape
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.rag.norme_hierarchy import DOCUMENT_TYPE_HIERARCHY
from app.rag.tasks import enqueue_ingestion
from app.services.html_to_markdown import html_to_markdown

logger = logging.getLogger(__name__)

BOSS_BASE_URL = "https://boss.gouv.fr"
_REQUEST_TIMEOUT = 60.0
_MAX_PAGES = 600  # garde-fou anti-boucle (l'arbre réel fait ~150-250 pages)
_MIN_CONTENT_CHARS = 400  # en-dessous : page de navigation, pas de doctrine
_CRAWL_DELAY = 0.4  # politesse entre requêtes (s)
_MAX_VERSION_NOTES = 20  # garde-fou : au-delà, la page est signalée en erreur

# En-têtes navigateur : le WAF de boss.gouv.fr rejette les requêtes « robot ».
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9",
}

# Les 8 rubriques du BOSS (source de vérité du périmètre v1). Le crawl part de
# ces racines et ne suit que les liens de leur sous-arbre respectif.
BOSS_ROOTS: list[tuple[str, str]] = [
    ("/portail/accueil/regles-dassujettissement.html", "Règles d'assujettissement"),
    ("/portail/accueil/exonerations.html", "Exonérations"),
    ("/portail/accueil/autres-elements-de-remuneration.html", "Autres éléments de rémunération"),
    ("/portail/accueil/bulletin-de-paie.html", "Bulletin de paie"),
    ("/portail/accueil/controle.html", "Contrôle"),
    ("/portail/accueil/mesures-exceptionnelles.html", "Mesures exceptionnelles"),
    ("/portail/accueil/rescrits.html", "Rescrits sociaux"),
    ("/portail/accueil/table-des-parametres.html", "Table des paramètres"),
]

# Stem de 1er niveau (« exonerations », « rescrits »…) → libellé de rubrique.
# Chaque page porte dans son en-tête la nav vers les 8 racines : on ne peut donc
# pas déduire la rubrique du parcours BFS. On la dérive du chemin de la page.
_STEM_TO_LABEL: dict[str, str] = {
    path.split("/")[-1].removesuffix(".html"): label for path, label in BOSS_ROOTS
}
_ROOT_STEMS = frozenset(_STEM_TO_LABEL)

_HREF_RE = re.compile(r'href="([^"#?]+\.html)"', re.IGNORECASE)
_ARTICLE_OPEN_RE = re.compile(r'<article\b[^>]*\bid="article"[^>]*>', re.IGNORECASE)
# Pages « Actualités » (notes de version) : le contenu est dans <article class="bloc_actu">.
_NOTE_OPEN_RE = re.compile(r'<article\b[^>]*\bclass="[^"]*\bbloc_actu\b[^"]*"[^>]*>', re.IGNORECASE)
_ARTICLE_TAG_RE = re.compile(r"<article\b[^>]*>|</article>", re.IGNORECASE)
_TITLE_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_A_JOUR_RE = re.compile(r"jour\s+(?:au|le)\s+(\d{2})/(\d{2})/(\d{4})", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class BossSyncResult:
    """Résultat d'une synchronisation BOSS."""

    pages_crawled: int = 0
    docs_created: int = 0
    docs_updated: int = 0
    docs_unchanged: int = 0
    review_candidates: list[dict] = field(default_factory=list)
    errors: int = 0
    error_messages: list[str] = field(default_factory=list)


class BossService:
    """Synchronise la doctrine BOSS et archive chaque version observée."""

    async def sync(self, db: AsyncSession, user_id: uuid.UUID) -> BossSyncResult:
        """Crawle les 8 rubriques et indexe les pages nouvelles ou modifiées."""
        from app.services.storage_service import StorageService

        result = BossSyncResult()
        storage = StorageService()

        # BFS sur l'arbre des 8 rubriques (visited global : chaque page n'est
        # crawlée qu'une fois, quel que soit le chemin de nav qui y mène).
        queue: list[str] = [path for path, _ in BOSS_ROOTS]
        visited: set[str] = set()

        async with httpx.AsyncClient(
            timeout=_REQUEST_TIMEOUT, headers=_HEADERS, follow_redirects=True
        ) as client:
            while queue and len(visited) < _MAX_PAGES:
                path = queue.pop(0)
                if path in visited:
                    continue
                visited.add(path)
                rubrique = self._rubrique_for_path(path)

                try:
                    html = await self._fetch(client, path)
                except Exception as exc:
                    result.errors += 1
                    result.error_messages.append(f"{path}: {str(exc)[:120]}")
                    logger.warning("BOSS: échec récupération %s: %s", path, exc)
                    continue

                result.pages_crawled += 1

                # Découvre les sous-pages du BOSS (toutes rubriques confondues).
                for child in self._extract_child_paths(html):
                    if child not in visited:
                        queue.append(child)

                # Indexe le corps publié avec ses notes de version (et l'archive).
                article_html = self._slice_article(html)
                if not article_html:
                    continue
                markdown = self._article_to_markdown(article_html)
                if len(markdown) < _MIN_CONTENT_CHARS:
                    continue

                try:
                    await self._upsert_document(
                        db,
                        storage,
                        user_id,
                        path,
                        rubrique,
                        html,
                        markdown,
                        result,
                        version_notes=await self._fetch_version_notes(client, article_html),
                    )
                except Exception as exc:
                    result.errors += 1
                    result.error_messages.append(f"{path}: {str(exc)[:120]}")
                    logger.warning("BOSS: échec synchronisation %s: %s", path, exc)
                    await db.rollback()

                await asyncio.sleep(_CRAWL_DELAY)

        if queue:
            result.errors += 1
            result.error_messages.append("Catalogue BOSS incomplet : limite de pages atteinte")
        storage.put_file_bytes(
            "common/boss_review/index.json",
            json.dumps(
                {
                    "captured_at": datetime.now(UTC).isoformat(),
                    "pages_crawled": result.pages_crawled,
                    "created": result.docs_created,
                    "updated": result.docs_updated,
                    "errors": result.error_messages,
                    "candidates": result.review_candidates,
                    "automatic_ingestion": True,
                },
                ensure_ascii=False,
            ).encode(),
            content_type="application/json",
        )
        logger.info(
            "BOSS sync terminée — %d pages crawlées, %d créées, %d mises à jour, "
            "%d inchangées, %d erreurs",
            result.pages_crawled,
            result.docs_created,
            result.docs_updated,
            result.docs_unchanged,
            result.errors,
        )
        return result

    # ---- HTTP ----

    async def _fetch(self, client: httpx.AsyncClient, path: str) -> str:
        """Récupère une page (chemin absolu) avec un retry simple."""
        url = f"{BOSS_BASE_URL}{path}"
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.text
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                await asyncio.sleep(1.0 * (attempt + 1))
        raise last_exc  # type: ignore[misc]

    async def _fetch_version_notes(
        self, client: httpx.AsyncClient, article_html: str
    ) -> list[dict]:
        """Keep linked publication notes with the page, including future applicability."""
        blocks = re.findall(
            r'<div\b[^>]*class=["\'][^"\']*bloc_notes_version[^"\']*["\'][^>]*>(.*?)</div>',
            article_html,
            re.IGNORECASE | re.DOTALL,
        )
        paths = []
        for block in blocks:
            for href in re.findall(r'href=["\']([^"\']+)["\']', block, re.IGNORECASE):
                url = urljoin(BOSS_BASE_URL, unescape(href))
                parsed = urlparse(url)
                if (
                    parsed.scheme == "https"
                    and parsed.netloc == "boss.gouv.fr"
                    and parsed.path.startswith("/portail/accueil/actualites-boss-et-rescrits/")
                    and parsed.path not in paths
                ):
                    paths.append(parsed.path)
        if len(paths) > _MAX_VERSION_NOTES:
            raise ValueError("Too many BOSS version notes: page left unchanged")
        notes = []
        for path in paths:
            note = await self._fetch_version_note(client, path)
            if note:
                notes.append(note)
        return notes

    async def _fetch_version_note(self, client: httpx.AsyncClient, path: str) -> dict | None:
        """One linked note; a broken link must not freeze the page itself.

        Dec. 2026: the BOSS linked its 1 December note with ``actualites-boss/``
        doubled (404), which left 4 pages at their November version for days.
        The duplicated segment is retried once without the doubling; a note
        still missing is left out (and logged) rather than blocking the page.
        """
        candidates = [path]
        deduplicated = re.sub(r"/([^/]+)/\1/", r"/\1/", path)
        if deduplicated != path:
            candidates.append(deduplicated)
        for candidate in candidates:
            try:
                html = await self._fetch(client, candidate)
            except Exception as exc:  # noqa: BLE001
                logger.warning("BOSS: note de version introuvable %s: %s", candidate, exc)
                continue
            return {"url": BOSS_BASE_URL + candidate, "source_html": html}
        return None

    # ---- Parsing HTML ----

    @staticmethod
    def _rubrique_for_path(path: str) -> str:
        """Libellé de rubrique déduit du 1er segment du chemin de la page."""
        rest = path[len("/portail/accueil/") :]
        stem = rest.split("/", 1)[0].removesuffix(".html")
        return _STEM_TO_LABEL.get(stem, "BOSS")

    def _extract_child_paths(self, html: str) -> list[str]:
        """Liens .html appartenant à l'arbre des 8 rubriques (dédupliqués)."""
        out: list[str] = []
        seen: set[str] = set()
        for m in _HREF_RE.finditer(html):
            path = self._normalize_path(m.group(1))
            if path and path not in seen and self._in_scope(path):
                seen.add(path)
                out.append(path)
        return out

    @staticmethod
    def _normalize_path(href: str) -> str | None:
        """Ramène un href (absolu ou relatif au site) à un chemin ``/portail/...``."""
        if href.startswith(BOSS_BASE_URL):
            href = href[len(BOSS_BASE_URL) :]
        if href.startswith("http"):
            return None  # lien externe
        if not href.startswith("/"):
            return None  # relatif ambigu : ignoré (le site utilise des chemins absolus)
        return href

    @staticmethod
    def _in_scope(path: str) -> bool:
        """True si le chemin appartient au sous-arbre d'une des 8 rubriques."""
        if not path.startswith("/portail/accueil/"):
            return False
        rest = path[len("/portail/accueil/") :]
        stem = rest.split("/", 1)[0].removesuffix(".html")
        return stem in _ROOT_STEMS

    @staticmethod
    def _slice_article(html: str, opening: re.Pattern = _ARTICLE_OPEN_RE) -> str | None:
        """Extrait le bloc ``<article id="article">…</article>`` (version en vigueur).

        Scan avec comptage de profondeur pour gérer d'éventuels ``<article>``
        imbriqués sans casser sur le premier ``</article>``.
        """
        m = opening.search(html)
        if not m:
            return None
        start = m.start()
        depth = 0
        end = len(html)
        for tag in _ARTICLE_TAG_RE.finditer(html, m.start()):
            if tag.group(0).startswith("</"):
                depth -= 1
            else:
                depth += 1
            if depth == 0:
                end = tag.end()
                break
        return html[start:end]

    @staticmethod
    def _article_to_markdown(article_html: str) -> str:
        md = html_to_markdown(article_html)
        return re.sub(r"\n{3,}", "\n\n", md).strip()

    def _page_title(self, html: str) -> str:
        m = _TITLE_RE.search(html)
        if not m:
            return ""
        text = _TAG_RE.sub(" ", m.group(1))
        from html import unescape

        return re.sub(r"\s+", " ", unescape(text)).strip()

    @staticmethod
    def _parse_a_jour_date(article_html: str) -> date | None:
        """Date « à jour au JJ/MM/AAAA » si présente sur la page."""
        m = _A_JOUR_RE.search(unescape(_TAG_RE.sub(" ", article_html)))
        if not m:
            return None
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None

    # ---- Persistance ----

    def _build_storage_path(self, page_path: str) -> str:
        """Chemin MinIO déterministe dérivé du chemin de la page BOSS."""
        rel = page_path[len("/portail/accueil/") :].removesuffix(".html")
        rel = re.sub(r"[^a-zA-Z0-9/_-]", "_", rel)
        return f"common/boss/{rel}.md"

    def _version_notes_markdown(self, version_notes: list[dict] | None) -> str:
        """Publication notes linked to the page, as written by the BOSS."""
        sections = []
        for note in version_notes or []:
            note_html = note.get("source_html") or ""
            # Only the note itself: a page without the expected block is kept
            # as a link, never as the whole page with its menus.
            article = self._slice_article(note_html, _NOTE_OPEN_RE) or self._slice_article(
                note_html
            )
            text = self._article_to_markdown(article) if article else ""
            title = self._page_title(note_html)
            heading = f"### {title}" if title else "### Note de version"
            sections.append(
                f"{heading}\n\nSource : {note['url']}" + (f"\n\n{text}" if text else "")
            )
        if not sections:
            return ""
        return (
            "\n\n## Notes de version publiées par le BOSS\n\n"
            "Les notes ci-dessous accompagnent cette page et précisent la date "
            "d'application des modifications.\n\n" + "\n\n".join(sections)
        )

    def _format_markdown(
        self,
        title: str,
        rubrique: str,
        page_path: str,
        body: str,
        version_notes: list[dict] | None = None,
    ) -> str:
        body = body.lstrip()
        # Évite le doublon de titre : l'article porte déjà son propre <h1>.
        if body.startswith("# "):
            body = body.split("\n", 1)[1].lstrip() if "\n" in body else ""
        header = [
            f"# {title}" if title else f"# BOSS — {rubrique}",
            "",
            f"**Source** : BOSS — {rubrique}",
            f"**URL** : {BOSS_BASE_URL}{page_path}",
            "",
            "---",
            "",
        ]
        return "\n".join(header) + body + self._version_notes_markdown(version_notes)

    async def _upsert_document(
        self,
        db: AsyncSession,
        storage,
        user_id: uuid.UUID,
        page_path: str,
        rubrique: str,
        html: str,
        markdown_body: str,
        result: BossSyncResult,
        *,
        version_notes: list[dict] | None = None,
    ) -> None:
        """Crée ou met à jour la page (réindexée) si son contenu a changé."""
        title = self._page_title(html)
        full_md = self._format_markdown(
            title, rubrique, page_path, markdown_body, version_notes=version_notes
        )
        md_bytes = full_md.encode("utf-8")
        file_hash = hashlib.sha256(md_bytes).hexdigest()
        storage_path = self._build_storage_path(page_path)
        source_url = f"{BOSS_BASE_URL}{page_path}"
        content_date = self._parse_a_jour_date(html)
        name = f"BOSS — {rubrique} — {title}" if title else f"BOSS — {rubrique}"

        existing = await db.execute(
            select(Document)
            .where(
                Document.organisation_id.is_(None),
                Document.private_dossier_id.is_(None),
                Document.private_conversation_id.is_(None),
                Document.retired_at.is_(None),
                Document.source_type == "boss",
                or_(
                    Document.storage_path == storage_path,
                    Document.source_url == source_url,
                ),
            )
            .limit(1)
        )
        doc = existing.scalar_one_or_none()

        if doc is not None and doc.file_hash == file_hash:
            doc.source_updated_date = content_date
            doc.source_url = f"{BOSS_BASE_URL}{page_path}"
            await db.commit()
            result.docs_unchanged += 1
            return

        source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, source_url))
        review_path = f"common/boss_review/{source_id}.json"
        candidate = {
            "source_id": source_id,
            "name": name,
            "source_url": source_url,
            "current_document_id": str(doc.id) if doc else None,
            "current_sha256": doc.file_hash if doc else None,
            "candidate_sha256": file_hash,
            "source_updated_date": content_date.isoformat() if content_date else None,
            "status": "admitted",
            "review_path": review_path,
        }
        payload = {
            **candidate,
            "captured_at": datetime.now(UTC).isoformat(),
            "candidate_markdown": full_md,
            "source_html": html,
            "version_notes": version_notes or [],
            "automatic_ingestion": True,
        }
        raw = json.dumps(payload, ensure_ascii=False).encode()
        # Keep each observed body revision, as well as the latest review pointer.
        evidence_hash = hashlib.sha256(
            json.dumps(
                {"html": html, "version_notes": version_notes or []},
                sort_keys=True,
            ).encode()
        ).hexdigest()
        version_path = f"common/boss_review/versions/{source_id}/{file_hash}/{evidence_hash}.json"
        storage.put_file_bytes(version_path, raw, content_type="application/json")
        storage.put_file_bytes(review_path, raw, content_type="application/json")

        # Admission: the page text replaces the previous one. Ingestion swaps the
        # chunks only once the new ones are stored, so a failed indexing keeps
        # the previous version searchable; an in-flight job on the old version
        # stops on the hash change.
        storage.put_file_bytes(storage_path, md_bytes, content_type="text/plain")
        if doc is None:
            hierarchy = DOCUMENT_TYPE_HIERARCHY["boss"]
            doc = Document(
                organisation_id=None,
                name=name[:500],
                source_type="boss",
                norme_niveau=hierarchy["niveau"],
                norme_poids=hierarchy["poids"],
                storage_path=storage_path,
                indexation_status="pending",
                uploaded_by=user_id,
                file_size=len(md_bytes),
                file_format="md",
                file_hash=file_hash,
                date_decision=content_date,
                source_updated_date=content_date,
                source_url=source_url,
            )
            db.add(doc)
            result.docs_created += 1
        else:
            doc.name = name[:500]
            doc.storage_path = storage_path
            doc.file_size = len(md_bytes)
            doc.file_hash = file_hash
            doc.date_decision = content_date
            doc.source_updated_date = content_date
            doc.source_url = source_url
            doc.indexation_status = "pending"
            doc.indexation_error = None
            result.docs_updated += 1
        await db.commit()
        await db.refresh(doc)
        await enqueue_ingestion(str(doc.id), expected_source=doc.storage_path)
        result.review_candidates.append(candidate)
