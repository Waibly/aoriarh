"""Lossless source inventory and layout-preserving chunks for public CASS XML.

This module never generates text or classifies a decision from its prose.
Admission uses the publisher's jurisdiction, formation and Bulletin metadata.
The original XML must always be retained alongside the indexed representation.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date

import tiktoken
from lxml import etree

from app.rag.config import MAX_INDEXED_CHUNK_TOKENS

SOURCE_PREFIX = "common/dila/cass/"
INCA_SOURCE_PREFIX = "common/dila/inca/"
INCA_RECONCILED_PREFIX = INCA_SOURCE_PREFIX + "reconciled/"
SOURCE_PREFIXES = (SOURCE_PREFIX, INCA_SOURCE_PREFIX)
MAX_XML_BYTES = 16 * 1024 * 1024
_IDENTIFIER = re.compile(r"JURITEXT\d{12}\Z")
_TABLE_TAG = re.compile(r"</?table(?:\s[^>]*)?>", re.IGNORECASE)
_BLOCKS = {
    "texte",
    "bloc_textuel",
    "contenu",
    "sommaire",
    "sct",
    "ana",
    "citation_jp",
    "p",
    "div",
    "section",
    "article",
    "li",
    "ul",
    "ol",
    "blockquote",
    "pre",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
}
_TABLE_ELEMENTS = {
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "th",
    "td",
    "caption",
    "colgroup",
    "col",
    "p",
    "br",
    "span",
    "div",
    "b",
    "strong",
    "i",
    "em",
    "sup",
    "sub",
}
_TABLE_ATTRIBUTES = {"rowspan", "colspan", "scope", "headers", "id", "span"}


@dataclass(frozen=True)
class CassDecision:
    source_id: str
    decision_date: date
    numbers: tuple[str, ...]
    title: str
    solution: str
    text: str
    xml_sha256: str
    text_sha256: str
    visible_source_sha256: str
    table_count: int
    topics: tuple[str, ...]
    publication: str = "Publié au Bulletin"
    reference_reconciliation: dict | None = None


def reconciliation_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def reconcile_source_references(decision: CassDecision, evidence: dict | None) -> CassDecision:
    """Apply an explicit, versioned operator reconciliation; never edit source text.

    The raw source keeps all publisher-declared numbers. Effective identifiers
    must be a nonempty subset backed by the source and an official Court page.
    This is not an automated legal/content assessment.
    """
    if evidence is None:
        return decision
    numbers = evidence.get("verified_numbers")
    url = evidence.get("official_decision_url", "")
    if (
        evidence.get("schema") != "official-case-reference-reconciliation-v1"
        or evidence.get("source_identifier") != decision.source_id
        or evidence.get("source_xml_sha256") != decision.xml_sha256
        or evidence.get("decision_date") != str(decision.decision_date)
        or not re.fullmatch(r"https://www\.courdecassation\.fr/decision/[0-9a-f]{24}", url)
        or not isinstance(numbers, list)
        or not numbers
        or any(not isinstance(number, str) for number in numbers)
        or len(set(numbers)) != len(numbers)
        or not set(numbers) <= set(decision.numbers)
        or not decision.numbers
        or numbers[0] != decision.numbers[0]
        or not isinstance(evidence.get("verified_title"), str)
        or not 1 <= len(evidence["verified_title"]) <= 500
    ):
        raise ValueError("Invalid explicit source-reference reconciliation")
    return replace(
        decision,
        numbers=tuple(numbers),
        title=evidence["verified_title"],
        reference_reconciliation=evidence,
    )


def canonical_number(value: str) -> str | None:
    """Compare official case references without punctuation; never use placeholders."""
    key = "".join(character for character in value if character.isalnum()).lower()
    return key if any(character.isdigit() for character in key) else None


def number_aliases(value: str) -> set[str]:
    """Preserve joined legacy references while matching each seven-digit pourvoi.

    Some official records concatenate several modern-format case numbers. This
    only expands a numeric reference whose entire digit string partitions into
    seven-digit numbers; it never edits the stored source or an identifier.
    """
    result = {key} if (key := canonical_number(value)) else set()
    # Published references also contain ranges, "et autres" or "bis". Match
    # the explicit modern references without inventing the unspecified cases.
    for match in re.finditer(r"(?<!\d)(\d{2})\s*-\s*(\d{2})[\s.,]*(\d{3})(?!\d)", value):
        result.add("".join(match.groups()))
    if re.fullmatch(r"[\d\s.,;/\-]+", value):
        digits = "".join(character for character in value if character.isdigit())
        if len(digits) >= 14 and len(digits) % 7 == 0:
            result.update(digits[i : i + 7] for i in range(0, len(digits), 7))
    return result


def _tag(node) -> str:
    if not isinstance(node.tag, str):
        raise ValueError("dila_non_element_node")
    return etree.QName(node).localname.lower()


def render_decision_text(root) -> tuple[str, str, int]:
    """Keep every source text node in order, including all numeric-only lines.

    Tables retain explicit HTML rows/cells and merged-cell attributes. Only safe
    structural tags/attributes are serialized, never scripts or event handlers.
    The untouched XML is the authoritative artifact, not this representation.
    """
    source = root.find("TEXTE")
    if source is None:
        raise ValueError("dila_missing_text")
    parts: list[str] = []
    visited: list[str] = []
    table_count = 0

    def emit_text(value, *, in_table=False):
        if value is not None:
            visited.append(value)
            parts.append(html.escape(value, quote=False) if in_table else value)

    def walk(node, *, in_table=False):
        nonlocal table_count
        tag = _tag(node)
        if tag in {"script", "style", "iframe", "object"}:
            raise ValueError("dila_unsupported_active_content")
        if tag == "table":
            table_count += 1
            parts.append("\n\n")
            in_table = True
        if in_table and tag not in _TABLE_ELEMENTS:
            raise ValueError("dila_unsupported_table_element:" + tag)
        if in_table:
            attributes = "".join(
                f' {key}="{html.escape(value, quote=True)}"'
                for key, value in node.attrib.items()
                if key in _TABLE_ATTRIBUTES
            )
            parts.append(f"<{tag}{attributes}>")
        elif tag == "br":
            parts.append("\n")
        elif tag in _BLOCKS:
            parts.append("\n\n")
        emit_text(node.text, in_table=in_table)
        for child in node:
            walk(child, in_table=in_table)
            emit_text(child.tail, in_table=in_table)
        if in_table:
            if tag != "br":
                parts.append(f"</{tag}>")
        elif tag in _BLOCKS:
            parts.append("\n\n")
        if tag == "table":
            parts.append("\n\n")

    walk(source)
    expected = "".join(source.itertext())
    if "".join(visited) != expected:
        raise ValueError("dila_source_text_coverage_mismatch")
    rendered = "".join(parts).strip()
    if not rendered:
        raise ValueError("dila_empty_decision")
    return rendered, hashlib.sha256(expected.encode()).hexdigest(), table_count


def parse_cass_xml(raw: bytes) -> CassDecision:
    return _parse_social_xml(raw, published=True)


def parse_inca_xml(raw: bytes) -> CassDecision:
    return _parse_social_xml(raw, published=False)


def parse_social_xml(raw: bytes) -> CassDecision:
    """Read a social XML source; never infer its publication status from prose."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    if not raw or len(raw) > MAX_XML_BYTES:
        raise ValueError("dila_invalid_xml_size")
    root = etree.fromstring(raw, parser)
    node = root.find("META/META_SPEC/META_JURI_JUDI/PUBLI_BULL")
    status = node.get("publie") if node is not None else None
    if status not in {"oui", "non"}:
        raise ValueError("dila_unknown_publication")
    return _parse_social_xml(raw, published=status == "oui")


def _parse_social_xml(raw: bytes, *, published: bool) -> CassDecision:
    if not raw or len(raw) > MAX_XML_BYTES:
        raise ValueError("dila_invalid_xml_size")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    root = etree.fromstring(raw, parser)
    if root.tag != "TEXTE_JURI_JUDI":
        raise ValueError("dila_invalid_root")
    if (
        root.findtext("META/META_SPEC/META_JURI/JURIDICTION") != "Cour de cassation"
        or root.findtext("META/META_SPEC/META_JURI_JUDI/FORMATION") != "CHAMBRE_SOCIALE"
    ):
        raise ValueError("dila_out_of_social_cassation_scope")
    bulletin = root.find("META/META_SPEC/META_JURI_JUDI/PUBLI_BULL")
    if bulletin is None or bulletin.get("publie") != ("oui" if published else "non"):
        raise ValueError("dila_not_published_in_bulletin" if published else "dila_not_unpublished")
    primary = root.find("TEXTE/BLOC_TEXTUEL/CONTENU")
    if primary is None or not "".join(primary.itertext()).strip():
        raise ValueError("dila_empty_decision_body")
    source_id = root.findtext("META/META_COMMUN/ID") or ""
    if not _IDENTIFIER.fullmatch(source_id):
        raise ValueError("dila_invalid_source_id")
    decision_date = date.fromisoformat(root.findtext("META/META_SPEC/META_JURI/DATE_DEC") or "")
    numbers = tuple(
        node.text
        for node in root.findall("META/META_SPEC/META_JURI_JUDI/NUMEROS_AFFAIRES/NUMERO_AFFAIRE")
        if node.text and canonical_number(node.text)
    )
    text, visible_digest, table_count = render_decision_text(root)
    return CassDecision(
        source_id=source_id,
        decision_date=decision_date,
        numbers=numbers,
        title=root.findtext("META/META_SPEC/META_JURI/TITRE") or source_id,
        solution=root.findtext("META/META_SPEC/META_JURI/SOLUTION") or "",
        text=text,
        xml_sha256=hashlib.sha256(raw).hexdigest(),
        text_sha256=hashlib.sha256(text.encode()).hexdigest(),
        visible_source_sha256=visible_digest,
        table_count=table_count,
        topics=tuple("".join(node.itertext()) for node in root.findall("TEXTE/SOMMAIRE/SCT")),
        publication="Publié au Bulletin" if published else "Inédit",
    )


def topic_scope(topics: tuple[str, ...]) -> str:
    """Versioned admission from official documentary headings, never decision prose.

    Generic procedural headings and mixed/unknown headings require reconciliation.
    A housing heading does not exclude an employment case with an explicit labour
    heading (for example employer-provided accommodation).
    """
    families = (
        "CONTRAT DE TRAVAIL",
        "REPRESENTATION DES SALARIES",
        "CONVENTIONS COLLECTIVES",
        "STATUT COLLECTIF DU TRAVAIL",
        "PRUD HOMMES",
        "TRAVAIL",
        "ELECTIONS PROFESSIONNELLES",
        "SYNDICAT PROFESSIONNEL",
        "VOYAGEUR REPRESENTANT PLACIER",
        "REPRESENTANT DE COMMERCE",
        "CONFLIT COLLECTIF DU TRAVAIL",
        "CONFLITS COLLECTIFS DU TRAVAIL",
        "STATUTS PROFESSIONNELS PARTICULIERS",
        "COMITE D ENTREPRISE",
        "COMITES D ENTREPRISE",
        "COMITES D ENTREPRISES",
        "DELEGUES DU PERSONNEL",
        "DELEGUE DU PERSONNEL",
        "EMPLOI",
        "APPRENTISSAGE",
        "SALAIRE",
        "CHOMAGE",
        "FORMATION PROFESSIONNELLE",
        "COMITE SOCIAL ET ECONOMIQUE",
        "GREVE",
        "ASSURANCE ACCIDENT DU TRAVAIL",
        "CONGES PAYES",
        "CONSEIL DE PRUD HOMMES",
        "COMITE D ETABLISSEMENT",
        "COMITES D ETABLISSEMENT",
        "SYNDICATS PROFESSIONNELS",
        "CODE DU TRAVAIL",
        "MEDECINE DU TRAVAIL",
        "JOURNALISTE PROFESSIONNEL",
        "AGRICULTURE ACCIDENT DU TRAVAIL",
        "AGRICULTURE ACCIDENTS DU TRAVAIL",
    )
    hierarchies = []
    for topic in topics:
        segments = []
        # Retain the publisher's hierarchy: a leaf mentioning a profession or
        # work does not turn a housing or rural-lease case into employment law.
        for segment in re.split(r"\s+-\s+", topic):
            heading = "".join(
                character
                for character in unicodedata.normalize("NFKD", segment.upper())
                if not unicodedata.combining(character)
            )
            heading = " ".join(re.findall(r"[A-Z]+", heading))
            heading = re.sub(r"^(?:(?:O|ER|EME|DEG) )+", "", heading)
            segments.append(heading)
        if segments:
            hierarchies.append(segments)
    roots = [segments[0] for segments in hierarchies]
    strong_nested_families = (
        "CONTRAT DE TRAVAIL",
        "CONVENTIONS COLLECTIVES",
        "PRUD HOMMES",
        "REPRESENTATION DES SALARIES",
        "STATUT COLLECTIF DU TRAVAIL",
        "ELECTIONS PROFESSIONNELLES",
        "CONSEIL DE PRUD HOMMES",
        "COMITE SOCIAL ET ECONOMIQUE",
        "JOURNALISTE PROFESSIONNEL",
        "COMITE D ENTREPRISE",
        "COMITES D ENTREPRISE",
        "COMITES D ENTREPRISES",
        "COMITE D ETABLISSEMENT",
        "COMITES D ETABLISSEMENT",
        "DELEGUES DU PERSONNEL",
        "DELEGUE DU PERSONNEL",
        "SYNDICATS PROFESSIONNELS",
        "SYNDICAT PROFESSIONNEL",
        "CODE DU TRAVAIL",
        "CONGES PAYES",
        "MEDECINE DU TRAVAIL",
        "MEDECIN DU TRAVAIL",
        "STATUT DU PERSONNEL",
        "PERSONNEL",
        "GERANT SALARIE",
    )

    def belongs(heading, family):
        return heading == family or heading.startswith(family + " ")

    root_paths = roots + [" ".join(segments[:2]) for segments in hierarchies]
    if any(belongs(root, family) for root in root_paths for family in families) or any(
        belongs(heading, family)
        for segments in hierarchies
        for heading in segments[1:]
        for family in strong_nested_families
    ):
        return "admitted"
    if any(
        root.startswith(("BAIL ", "BAUX ", "JUGE DES LOYERS", "METAYAGE")) for root in roots
    ) or any(
        "NON SALARIE" in heading or "PROFESSIONS LIBERALES" in heading
        for segments in hierarchies
        for heading in segments
    ):
        return "review_outside_or_mixed_scope"
    if any(
        heading.startswith("SECURITE SOCIALE") for segments in hierarchies for heading in segments
    ):
        return "admitted"
    return "review_generic_or_missing_topic"


# Room left for the metadata header prepended to each indexed passage.
_DILA_TABLE_MAX_TOKENS = MAX_INDEXED_CHUNK_TOKENS - 1000


def source_chunks(
    text: str, *, max_tokens=1024, max_table_tokens=_DILA_TABLE_MAX_TOKENS
) -> list[str]:
    """Partition the whole source exactly; keep tables atomic, without truncation."""
    encoder = tiktoken.get_encoding("cl100k_base")
    table_spans = []
    depth = 0
    start = None
    for match in _TABLE_TAG.finditer(text):
        if match.group().startswith("</"):
            depth -= 1
            if depth < 0:
                raise ValueError("dila_unbalanced_table")
            if depth == 0:
                table_spans.append((start, match.end()))
        else:
            if depth == 0:
                start = match.start()
            depth += 1
    if depth:
        raise ValueError("dila_unbalanced_table")
    chunks = []

    def prose(value):
        while value:
            tokens = encoder.encode(value, disallowed_special=())
            if len(tokens) <= max_tokens:
                chunks.append(value)
                return
            window = encoder.decode_bytes(tokens[:max_tokens])
            while True:
                try:
                    prefix = window.decode("utf-8")
                    break
                except UnicodeDecodeError as exc:
                    window = window[: exc.start]
            if not prefix:
                raise ValueError("dila_chunk_size_too_small")
            boundary = max(prefix.rfind("\n"), prefix.rfind(" "))
            cut = boundary + 1 if boundary >= len(prefix) // 2 else len(prefix)
            chunks.append(value[:cut])
            value = value[cut:]

    offset = 0
    for begin, end in table_spans:
        prose(text[offset:begin])
        table = text[begin:end]
        if len(encoder.encode(table, disallowed_special=())) > max_table_tokens:
            raise ValueError("dila_table_exceeds_embedding_context")
        chunks.append(table)
        offset = end
    prose(text[offset:])
    if "".join(chunks) != text:
        raise ValueError("dila_chunk_coverage_mismatch")
    return chunks
