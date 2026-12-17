"""Bounded planning of chat capabilities and natural document discovery.

The model may choose only typed application capabilities.  Access checks,
catalogue queries, versions and execution limits remain application-owned.
There is no semantic output validator, repair call or fallback plan.
"""

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError

import app.rag.config as rag_config
from app.rag.agent import RagTrace
from app.rag.prompt_cache import message_text_length, prompt_cache_kwargs, system_message
from app.rag.search import SearchResult
from app.rag.search_plan import (
    SourceRequirement,
    _planner_user_message,
    apply_compact_planner_payload,
    build_deterministic_search_plan,
)
from app.rag.temporal_parameters import user_period_parameters_available
from app.rag.usage_metrics import usage_details
from app.services.case_calculation import CalculationSpec, calculate, validate_fact_bindings
from app.services.chat_errors import SEARCH_TECHNICAL_ERRORS
from app.services.conversation_document_service import DocumentLegalSearch

logger = logging.getLogger(__name__)


class DocumentLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str | None
    uploaded_from: date | None
    uploaded_to: date | None
    uploader: Literal["current_user", "organisation"]
    order: Literal["newest", "oldest"]
    limit: int = Field(ge=1, le=5)


class OrchestratorAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=40, pattern=r"^[a-z][a-z0-9_]*$")
    action: Literal[
        "find_documents",
        "read_documents",
        "search_documents",
        "search_legal",
        "read_legal_sources",
    ]
    depends_on: list[str] = Field(max_length=5)
    lookup: DocumentLookup | None
    source: Literal["active", "find_result", "read_result"] | None
    source_action_id: str | None
    query: str | None
    legal_search: DocumentLegalSearch | None
    response: str | None
    document_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=10)

    @model_validator(mode="after")
    def arguments_match_action(self):
        if (
            self.action not in {"read_legal_sources", "search_documents"}
            and self.document_ids is not None
        ):
            raise ValueError("action_arguments_mismatch")
        if self.action == "find_documents":
            valid = self.lookup is not None and all(
                value is None
                for value in (
                    self.source,
                    self.source_action_id,
                    self.query,
                    self.legal_search,
                    self.response,
                )
            )
        elif self.action == "read_documents":
            valid = (
                self.source in {"active", "find_result"}
                and (self.source == "active") == (self.source_action_id is None)
                and all(
                    value is None
                    for value in (self.lookup, self.query, self.legal_search, self.response)
                )
            )
        elif self.action == "search_documents":
            valid = (
                self.source in {"active", "read_result"}
                and bool(self.query and self.query.strip())
                and all(value is None for value in (self.lookup, self.legal_search, self.response))
            )
        elif self.action == "search_legal":
            source_is_valid = (self.source is None and self.source_action_id is None) or (
                self.source == "read_result" and self.source_action_id is not None
            )
            valid = (
                self.legal_search is not None
                and source_is_valid
                and all(value is None for value in (self.lookup, self.response))
            )
        elif self.action == "read_legal_sources":
            valid = bool(self.document_ids) and all(
                value is None
                for value in (
                    self.lookup,
                    self.source,
                    self.source_action_id,
                    self.legal_search,
                    self.response,
                )
            )
        if not valid:
            raise ValueError("action_arguments_mismatch")
        return self


class NumericFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    number: str = Field(max_length=80)
    unit: str = Field(max_length=100)


class CaseEntryProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["add", "revise", "contest", "archive"]
    target_entry_id: uuid.UUID | None
    entry_type: Literal[
        "fact",
        "party_statement",
        "assumption",
        "legal_finding",
        "calculation",
        "deadline",
    ]
    key: str | None
    label: str = Field(min_length=1, max_length=500)
    value_text: str | None
    valid_from: str | None
    valid_to: str | None
    source_kind: Literal["user_message", "document", "existing_case"]
    source_excerpt: str | None = Field(max_length=1000)
    source_document_id: uuid.UUID | None
    source_extraction_id: uuid.UUID | None
    numeric_value: NumericFact | None = None

    @model_validator(mode="after")
    def operation_and_source_are_executable(self):
        if (self.operation == "add") != (self.target_entry_id is None):
            raise ValueError("case_entry_target_mismatch")
        if self.source_kind == "document":
            if self.source_document_id is None or self.source_extraction_id is None:
                raise ValueError("case_document_source_missing")
        elif self.source_document_id is not None or self.source_extraction_id is not None:
            raise ValueError("case_document_source_mismatch")
        return self


class CaseDelta(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    entries: list[CaseEntryProposal] = Field(max_length=30)


async def reload_after_rollback(db, *instances) -> None:
    """A rollback expires every loaded instance; async code cannot lazy-load them back."""
    from sqlalchemy import inspect as sa_inspect

    for instance in instances:
        state = sa_inspect(instance, raiseerr=False) if instance is not None else None
        if state is not None and state.session is not None and instance in db:
            await db.refresh(instance)


USER_CONTROLLED_SOURCE_KINDS = frozenset({"user", "user_correction"})


def is_user_controlled_entry(entry: dict) -> bool:
    return (
        entry.get("status") == "confirmed"
        or entry.get("source_kind") in USER_CONTROLLED_SOURCE_KINDS
    )


def enforce_case_entry_rules(
    delta: CaseDelta, case_file_context: dict | None
) -> tuple[CaseDelta, list[dict]]:
    """Make planner proposals executable instead of letting one of them abort the answer.

    - one entry is targeted at most once per delta;
    - in a named dossier, user-controlled entries are never replaced by the planner: the new
      statement is kept as a divergence to verify (same key, resolved by the user).
    """
    context = case_file_context or {}
    entries_by_id = {str(item["id"]): item for item in context.get("entries", []) if item.get("id")}
    shared = bool(context.get("dossier"))
    kept: list[CaseEntryProposal] = []
    adjustments: list[dict] = []
    targeted: set[str] = set()
    for proposal in delta.entries:
        if proposal.target_entry_id is not None:
            target_id = str(proposal.target_entry_id)
            if target_id in targeted:
                adjustments.append(
                    {"error": "duplicate_case_entry_target", "target_entry_id": target_id}
                )
                continue
            targeted.add(target_id)
            target = entries_by_id.get(target_id, {})
            if shared and is_user_controlled_entry(target):
                adjustments.append(
                    {
                        "error": "case_entry_requires_user_confirmation",
                        "target_entry_id": target_id,
                        "operation": proposal.operation,
                    }
                )
                if proposal.operation == "archive":
                    continue
                proposal = proposal.model_copy(
                    update={
                        "operation": "add",
                        "target_entry_id": None,
                        "key": target.get("key") or target_id,
                    }
                )
        kept.append(proposal)
    return delta.model_copy(update={"entries": kept}), adjustments


class CaseTaskProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1, max_length=40, pattern=r"^[a-z][a-z0-9_]*$")
    task_type: Literal[
        "legal_question",
        "calculation",
        "document_review",
        "drafting",
        "clarification",
    ]
    question: str = Field(min_length=1, max_length=2000)
    depends_on: list[str] = Field(max_length=10)
    relevant_entry_keys: list[str] = Field(max_length=30)
    required_document_ids: list[uuid.UUID] = Field(max_length=10)
    action_ids: list[str] = Field(default_factory=list, max_length=6)
    calculation: CalculationSpec | None = None
    replaces_task_id: uuid.UUID | None = None


class ConversationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    objective: str
    actions: list[OrchestratorAction] = Field(max_length=12)
    needs_continuation: bool
    case_delta: CaseDelta = Field(default_factory=lambda: CaseDelta(entries=[]))
    case_tasks: list[CaseTaskProposal] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def ordered_dependencies(self):
        seen: set[str] = set()
        for item in self.actions:
            if item.id in seen:
                raise ValueError("duplicate_action_id")
            seen.add(item.id)
        seen_task_ids: set[str] = set()
        for task in self.case_tasks:
            if task.id in seen_task_ids:
                raise ValueError("duplicate_case_task_id")
            if any(dependency not in seen_task_ids for dependency in task.depends_on):
                raise ValueError("invalid_case_task_dependencies")
            seen_task_ids.add(task.id)
        return self


@dataclass(frozen=True)
class PlannedConversation:
    plan: ConversationPlan | None
    legal_base: object
    trace: RagTrace
    raw: str | None
    fact_delta: CaseDelta | None = None
    requests: list[dict] | None = None


@dataclass
class PreparedConversation:
    results: list[SearchResult]
    reformulated: str
    trace: RagTrace
    documents: list[dict]
    references: list[dict]
    generate_without_sources: bool = False
    case_context: dict | None = None
    # Le préparateur a classé au moins une demande de ce tour en rédaction.
    drafting: bool = False


async def plan_conversation(
    agent,
    *,
    query,
    history,
    active_documents,
    documents,
    tool_results,
    continuation,
    model,
    org_context=None,
    org_idcc_list=None,
    cited_sources=None,
    case_file_context=None,
    previous_requests=None,
    source_history=None,
) -> PlannedConversation:
    """Return one raw, typed plan. Invalid output is exposed and never repaired."""
    base = build_deterministic_search_plan(
        query,
        has_history=bool(history),
        org_idcc_list=org_idcc_list,
        not_subject_to_ccn=bool(org_context and org_context.get("not_subject_to_ccn")),
    )
    base = replace(base, query_original=query)
    search_context = json.loads(
        _planner_user_message(
            base,
            history=None,
            org_context=org_context,
            cited_sources=cited_sources,
        )
    )
    trace = RagTrace(query_original=query)
    from app.services.conversation_requests import (
        REQUEST_PROMPT,
        compact_case_context,
        continuation_only_completes_calculations,
        legal_source_document_ids,
        request_schema,
    )

    schema = request_schema(
        base.query_budget,
        continuation=continuation,
        active_document_ids=[
            str(item["document_id"])
            for item in [*active_documents, *documents]
            if item.get("document_id")
        ],
        legal_source_ids=legal_source_document_ids(
            history if source_history is None else source_history,
            tool_results,
        ),
        period_parameters_available=user_period_parameters_available(
            query,
            history if isinstance(history, list) else source_history,
        ),
        pending_calculation_only=continuation
        and continuation_only_completes_calculations(previous_requests),
    )
    # The question is already supplied once; keep only search constraints here.
    search_context.pop("query", None)
    search_context.pop("query_original", None)
    search_context.pop("question", None)
    messages = [
        system_message(REQUEST_PROMPT, model),
        {
            "role": "user",
            "content": json.dumps(
                {
                    "current_date": date.today().isoformat(),
                    "request": query,
                    "history": history,
                    # Attachment continuity carries the original text history,
                    # but not its structured source references. Keep the latter
                    # available without parsing generated prose or duplicating it.
                    **(
                        {
                            "history_source_references": [
                                {"sources": item["sources"]}
                                for item in source_history
                                if isinstance(item, dict) and item.get("sources")
                            ]
                        }
                        if source_history is not None and not isinstance(history, list)
                        else {}
                    ),
                    "active_documents": active_documents,
                    "documents_read": documents,
                    "tool_results": tool_results,
                    "search_context": search_context,
                    "case_file": compact_case_context(case_file_context or {}),
                    "previous_requests": previous_requests or [],
                    "continuation": continuation,
                },
                ensure_ascii=False,
                default=str,
            ),
        },
    ]
    if sum(message_text_length(message) for message in messages) > 250_000:
        trace.error = "case_context_budget_exceeded"
        return PlannedConversation(None, base, trace, None)
    # Non-streamed planning has no progress signal. Allow five minutes of
    # silence, rather than cutting valid plans at 30/90 seconds or waiting forever.
    planner_started = time.perf_counter()
    response = await agent.llm.with_options(
        max_retries=0,
        timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=30.0),
    ).chat.completions.create(
        model=model,
        messages=messages,
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "conversation_plan", "strict": True, "schema": schema},
        },
        max_completion_tokens=8000,
        reasoning_effort=rag_config.CONVERSATION_PLANNER_REASONING_EFFORT,
        **prompt_cache_kwargs(model),
    )
    raw = response.choices[0].message.content or response.choices[0].message.refusal
    trace.router_raw_response = raw
    trace.perf_ms["planner_call"] = (time.perf_counter() - planner_started) * 1000
    trace.search_plan_usage = {
        "contract": "requests_v3",
        "prompt_chars": sum(message_text_length(message) for message in messages),
        "schema_chars": len(json.dumps(schema)),
        "output_chars": len(raw or ""),
        "finish_reason": getattr(response.choices[0], "finish_reason", None),
    }
    if response.usage:
        trace.search_plan_usage.update(
            {
                "tokens_input": response.usage.prompt_tokens,
                "tokens_output": response.usage.completion_tokens,
                **usage_details(response.usage),
            }
        )
        from app.services.cost_tracker import cost_tracker

        cost_tracker.log_bg(
            provider="openai",
            model=model,
            operation_type="conversation_orchestrator",
            tokens_input=response.usage.prompt_tokens,
            tokens_output=response.usage.completion_tokens,
            usage=response.usage,
            organisation_id=agent._org_id,
            user_id=agent._user_id,
            context_type="question",
            context_id=agent._conversation_id,
            is_replay=agent._is_replay,
        )
    fact_delta = None
    requests = None
    try:
        from app.services.conversation_requests import decode_requests

        plan, fact_delta, requests, errors = decode_requests(
            raw or "",
            previous=previous_requests or [],
            query=query,
            continuation=continuation,
            case_file=case_file_context,
            documents=[*active_documents, *documents],
        )
        trace.search_plan_validation["request_errors"] = errors
        if fact_delta is not None:
            fact_delta, adjustments = enforce_case_entry_rules(fact_delta, case_file_context)
            if adjustments:
                trace.search_plan_validation["case_delta_adjustments"] = adjustments
        if plan is None:
            trace.error = "search_planner_error"
            return PlannedConversation(None, base, trace, raw, fact_delta, requests)
        seen_action_ids = {
            str(result["action_id"]) for result in tool_results if result.get("action_id")
        }
        for action in plan.actions:
            if action.id in seen_action_ids:
                raise ValueError("duplicate_action_id")
            if any(dependency not in seen_action_ids for dependency in action.depends_on):
                raise ValueError("invalid_action_dependencies")
            if (
                action.source_action_id is not None
                and action.source_action_id not in seen_action_ids
            ):
                raise ValueError("invalid_source_action")
            seen_action_ids.add(action.id)
            if action.legal_search and len(action.legal_search.search_queries) > base.query_budget:
                raise ValueError("search_request_budget_exceeded")
        known_entry_ids = {
            str(item["id"])
            for item in (case_file_context or {}).get("entries", [])
            if item.get("id")
        }
        known_document_ids = {
            str(item.get("document_id"))
            for item in [*active_documents, *documents]
            if item.get("document_id")
        }
        for entry in plan.case_delta.entries:
            if (
                entry.target_entry_id is not None
                and str(entry.target_entry_id) not in known_entry_ids
            ):
                raise ValueError("unknown_case_entry_target")
            if entry.source_document_id is not None:
                known_document_versions = {
                    (
                        str(item.get("document_id")),
                        str(item.get("extraction_id")),
                    )
                    for item in [*active_documents, *documents]
                    if item.get("document_id") and item.get("extraction_id")
                }
                if (
                    str(entry.source_document_id),
                    str(entry.source_extraction_id),
                ) not in known_document_versions:
                    raise ValueError("unknown_case_document_source")
        for task in plan.case_tasks:
            if task.replaces_task_id is not None and str(task.replaces_task_id) not in {
                item["id"] for item in (case_file_context or {}).get("tasks", [])
            }:
                raise ValueError("unknown_case_task_replacement")
            if any(item not in seen_action_ids for item in task.action_ids):
                raise ValueError("unknown_case_task_action")
            if task.calculation is not None and task.task_type != "calculation":
                raise ValueError("calculation_task_type_mismatch")
            if any(str(item) not in known_document_ids for item in task.required_document_ids):
                raise ValueError("unknown_case_task_document")
        known_entry_keys = {
            str(item["key"])
            for item in (case_file_context or {}).get("entries", [])
            if item.get("key")
        } | {item.key for item in plan.case_delta.entries if item.key}
        for task in plan.case_tasks:
            if any(key not in known_entry_keys for key in task.relevant_entry_keys):
                raise ValueError("unknown_case_task_entry_key")
    except ValueError as exc:
        trace.error = "search_planner_error"
        trace.search_plan_validation["technical_error"] = str(exc)
        return PlannedConversation(None, base, trace, raw, fact_delta, requests)
    trace.search_plan = {"orchestration": [plan.model_dump(mode="json")]}
    trace.search_plan_usage.update(
        {"planning": "conversation_orchestrator", "execution": "bounded"}
    )
    return PlannedConversation(plan, base, trace, raw, fact_delta, requests)


def legal_plan(planned: PlannedConversation, action: OrchestratorAction):
    if action.legal_search is None:
        raise ValueError("missing_legal_search")
    base = planned.legal_base
    request = next((r for r in planned.requests or [] if r["id"] == action.id), None)
    if request is not None and request.get("use_organisation_convention") is False:
        base = replace(
            base,
            applicable_idccs=[],
            ccn=SourceRequirement.DISABLED,
            warnings=[*base.warnings, "organisation_convention_not_applicable_to_case"],
        )
    legal_actions = [
        item
        for item in (getattr(getattr(planned, "plan", None), "actions", None) or [])
        if item.action == "search_legal"
    ]
    if len(legal_actions) > 1 and action.query:
        # Each branch searches and ranks for its own need. The full multi-part
        # message would otherwise be a search variant and the reranking anchor
        # of every branch, pulling all of them toward its dominant topic.
        base = replace(base, query_original=action.query)
    return apply_compact_planner_payload(
        replace(
            base,
            planner_raw_response=planned.raw,
        ),
        action.legal_search.model_dump(mode="json"),
    )


def _document_results(documents: list[dict]) -> list[SearchResult]:
    return [
        SearchResult(
            text=document["text"],
            doc_name=document["source_name"],
            document_id=str(document["document_id"]),
            source_type="divers",
            norme_niveau=9,
            norme_poids=0.1,
            chunk_index=0,
            score=1.0,
            context_chunk_indices=document.get("selected_chunk_indices"),
        )
        for document in documents
    ]


def _candidate_payload(result: dict) -> dict:
    return {
        "document_id": str(result["document_id"]),
        "name": result["name"],
        "uploaded_at": result["uploaded_at"].isoformat(),
        "updated_at": result["updated_at"].isoformat(),
        "source_type": result["source_type"],
        "source_sha256": result["source_sha256"],
    }


async def prepare_conversation_context(
    agent,
    *,
    db,
    conversation,
    user,
    query,
    references,
    documents,
    document_continuity,
    history,
    legal_search,
    model,
    org_context=None,
    org_idcc_list=None,
    cited_sources=None,
    source_message_id: uuid.UUID | None = None,
    parallel_legal_search: bool = False,
    on_progress=None,
) -> PreparedConversation:
    """Plan and execute at most two bounded orchestration passes."""
    from app.rag.document_generation import scope_documentary_legal_results
    from app.services.case_file_service import CaseFileService
    from app.services.conversation_document_service import read_conversation_documents
    from app.services.conversation_library_service import ConversationLibraryService

    library = ConversationLibraryService(db)
    case_service = CaseFileService(db)
    preparation_started = time.perf_counter()
    case_perf: dict[str, float] = {}
    case_file = None
    case_file_context: dict = {
        "version": 1,
        "status": "unavailable",
        "entries": [],
        "tasks": [],
    }
    observation_event_ids: list[str] = []
    observation_technical_errors: list[str] = []
    # Set when dossier information could not be recorded while the answer still proceeds.
    case_not_saved = False
    # A rollback expires the caller's ORM instances; the caller refreshes them.
    session_rolled_back = False
    try:
        case_file, case_file_context = await case_service.observation_context(conversation)
        case_perf["case_context_load"] = (time.perf_counter() - preparation_started) * 1000
    except Exception:
        # The dossier must not cost the user the answer: continue without it and say so.
        await db.rollback()
        session_rolled_back = True
        await reload_after_rollback(db, conversation, user)
        case_file = None
        case_not_saved = True
        observation_technical_errors.append("case_file_context_error")
        logger.exception("Case-file observation context could not be loaded")
    current_documents = list(documents)
    current_references = list(references)
    continuity = document_continuity
    active_documents = [
        {
            "document_id": str(reference["document_id"]),
            "extraction_id": (
                str(reference["extraction_id"]) if reference.get("extraction_id") else None
            ),
            "name": reference.get("name"),
        }
        for reference in current_references
    ]
    tool_results: list[dict] = []
    orchestration_plans: list[dict] = []
    raw_plans: list[str | None] = []
    # These documents were already authorized and read before planning. Their
    # contents must reach generation even when no extra read action is requested.
    results: list[SearchResult] = _document_results(current_documents)
    reformulated = query
    generate_without_sources = False
    legal_executed = False
    legal_payload = None
    final_trace = RagTrace(query_original=query)
    executed_action_count = 0
    applicable_plan: ConversationPlan | None = None
    applicable_observation_event_id: uuid.UUID | None = None
    applicable_expected_version = case_file.version if case_file is not None else None
    application_result: dict | None = None
    branch_results: list[dict] = []
    legal_branch_traces: list[dict] = []
    legal_search_count = 0
    previous_requests: list[dict] = []
    request_errors: list[dict] = []
    planner_metrics: list[dict] = []

    def progress(label):
        if on_progress is not None:
            on_progress(label)

    for pass_index in range(2):
        try:
            progress(
                "Prise en compte de votre situation…"
                if pass_index == 0
                else "Prise en compte des éléments consultés…"
            )
            planned = await plan_conversation(
                agent,
                query=query,
                history=history if not continuity else continuity,
                active_documents=active_documents,
                documents=current_documents,
                tool_results=tool_results,
                continuation=pass_index == 1,
                model=model,
                org_context=org_context,
                org_idcc_list=org_idcc_list,
                cited_sources=cited_sources,
                case_file_context=case_file_context,
                previous_requests=previous_requests,
                source_history=history,
            )
        except Exception:
            if case_file is not None:
                try:
                    await case_service.record_planner_observation(
                        case_file=case_file,
                        raw_planner_output=None,
                        structured_delta=None,
                        technical_error="planner_transport_error",
                        organisation_context_snapshot=org_context,
                        source_message_id=source_message_id,
                    )
                except Exception:
                    await db.rollback()
                    logger.exception("Case-file planner transport error could not be persisted")
            raise
        final_trace = planned.trace
        planner_metrics.append(
            {
                **planned.trace.search_plan_usage,
                "duration_ms": planned.trace.perf_ms.get("planner_call"),
            }
        )
        request_errors.extend(planned.trace.search_plan_validation.get("request_errors", []))
        raw_plans.append(planned.raw)
        observation_payload = None
        observation_error = None
        observation_event = None
        # Captured at creation: a later rollback expires the ORM instance.
        saved_observation_event_id: uuid.UUID | None = None
        if planned.plan is not None:
            observation_payload = {
                "planner_pass": pass_index + 1,
                "case_delta": planned.plan.case_delta.model_dump(mode="json"),
                "case_tasks": [item.model_dump(mode="json") for item in planned.plan.case_tasks],
                "request_errors": planned.trace.search_plan_validation.get("request_errors", []),
            }
        else:
            observation_error = (
                "empty_planner_output" if not planned.raw else "invalid_planner_output"
            )
            if (
                planned.trace.search_plan_validation.get("technical_error")
                == "planner_json_contains_nul"
            ):
                observation_error = "planner_json_contains_nul"
            elif planned.trace.error == "case_context_budget_exceeded":
                observation_error = planned.trace.error
            observation_technical_errors.append(observation_error)
        if planned.fact_delta is not None:
            observation_payload = observation_payload or {}
            observation_payload["case_delta"] = planned.fact_delta.model_dump(mode="json")
        if case_file is not None:
            try:
                observation_started = time.perf_counter()
                observation_event = await case_service.record_planner_observation(
                    case_file=case_file,
                    raw_planner_output=planned.raw,
                    structured_delta=observation_payload,
                    technical_error=observation_error
                    or (
                        "request_contract_error"
                        if planned.trace.search_plan_validation.get("request_errors")
                        else None
                    ),
                    organisation_context_snapshot=org_context,
                    source_message_id=source_message_id,
                )
                saved_observation_event_id = observation_event.id
                observation_event_ids.append(str(saved_observation_event_id))
                case_perf["case_observation_save"] = (
                    case_perf.get("case_observation_save", 0)
                    + (time.perf_counter() - observation_started) * 1000
                )
            except Exception:
                # Without its audit record a delta is never applied, but the answer proceeds.
                await db.rollback()
                session_rolled_back = True
                await reload_after_rollback(db, case_file, conversation, user)
                case_not_saved = True
                observation_event = None
                observation_technical_errors.append("case_file_observation_persistence_error")
                logger.exception("Case-file planner observation could not be persisted")
        # Facts are their own transaction, independent of search execution. The
        # service checks source access, target ids and concurrent version changes.
        if (
            planned.fact_delta is not None
            and case_file is not None
            and source_message_id is not None
            and observation_event is not None
        ):
            from app.services.case_file_service import CaseFileApplyError

            observation_event_id = observation_event.id
            try:
                facts_started = time.perf_counter()
                fact_result = await case_service.apply_planner_delta(
                    case_file=case_file,
                    expected_version=applicable_expected_version,
                    case_delta=planned.fact_delta.model_dump(mode="json"),
                    case_tasks=[],
                    documents=current_documents,
                    source_message_id=source_message_id,
                    user_id=user.id,
                    observation_event_id=observation_event_id,
                )
                if fact_result["applied"]:
                    await db.flush()
                    await db.refresh(case_file)
                    applicable_expected_version = case_file.version
                    _, case_file_context = await case_service.observation_context(conversation)
                else:
                    # Keep concurrency checks without reloading every entry/task/link.
                    from sqlalchemy import select

                    from app.models.case_file import CaseFile

                    current_version = await db.scalar(
                        select(CaseFile.version).where(CaseFile.id == case_file.id)
                    )
                    if current_version != applicable_expected_version:
                        # Nothing of this turn is lost; answer from the dossier as it is now.
                        await db.refresh(case_file)
                        _, case_file_context = await case_service.observation_context(conversation)
                        applicable_expected_version = case_file.version
                application_result = fact_result
                case_perf["case_facts_apply"] = (
                    case_perf.get("case_facts_apply", 0)
                    + (time.perf_counter() - facts_started) * 1000
                )
            except Exception as exc:
                # The new facts are not recorded, but the answer is still produced from the
                # dossier as it is now (reloaded below), never from a stale snapshot.
                error_code = (
                    exc.code if isinstance(exc, CaseFileApplyError) else "delta_application_error"
                )
                if not isinstance(exc, CaseFileApplyError):
                    logger.exception("Case-file facts could not be applied")
                await db.rollback()
                session_rolled_back = True
                await reload_after_rollback(db, case_file, conversation, user)
                case_not_saved = True
                observation_technical_errors.append(error_code)
                try:
                    await case_service.record_delta_application_error(
                        case_file=case_file,
                        source_message_id=source_message_id,
                        observation_event_id=observation_event_id,
                        technical_error=error_code,
                    )
                    _, case_file_context = await case_service.observation_context(conversation)
                    applicable_expected_version = case_file_context["version"]
                except Exception:
                    await db.rollback()
                    await reload_after_rollback(db, conversation, user)
                    logger.exception("Case-file state could not be reloaded after a failed delta")
                    case_file = None
        if planned.plan is None:
            break
        previous_requests = planned.requests or []
        # Generation is an application step, including a no-tool reply.
        generate_without_sources = True
        applicable_plan = planned.plan
        applicable_observation_event_id = saved_observation_event_id
        orchestration_plans.append(planned.plan.model_dump(mode="json"))
        action_outputs: dict[str, dict] = {}
        discovery_read_reached = False

        prefetched = {}
        if parallel_legal_search:
            remaining = min(6 - executed_action_count, 3 - legal_search_count)
            independent = [
                action
                for action in planned.plan.actions
                if action.action == "search_legal" and not action.depends_on
            ][: max(remaining, 0)]
            if independent:
                progress("Recherche des références utiles…")
            outcomes = await asyncio.gather(
                *(
                    legal_search(action.query or query, search_plan=legal_plan(planned, action))
                    for action in independent
                ),
                return_exceptions=True,
            )
            prefetched = dict(zip((a.id for a in independent), outcomes, strict=True))

        for action in planned.plan.actions:
            if executed_action_count >= 6:
                tool_results.append(
                    {
                        "action_id": action.id,
                        "action": action.action,
                        "status": "action_budget_exceeded",
                    }
                )
                branch_results.append(
                    {
                        "action_id": action.id,
                        "question": action.query or query,
                        "status": "action_budget_exceeded",
                        "sources": [],
                    }
                )
                continue
            executed_action_count += 1
            if any(
                item["action_id"] in action.depends_on
                and item["status"] not in {"success", "unique"}
                for item in tool_results
            ) and action.action not in {"find_documents", "read_documents"}:
                tool_results.append(
                    {"action_id": action.id, "action": action.action, "status": "blocked"}
                )
                continue
            if (
                planned.plan.needs_continuation
                and discovery_read_reached
                and action.action not in {"find_documents", "read_documents"}
            ):
                output = {
                    "action_id": action.id,
                    "action": action.action,
                    "status": "deferred_to_continuation",
                }
                action_outputs[action.id] = output
                tool_results.append(output)
                continue
            if action.action == "read_legal_sources":
                from app.rag.legal_source_reader import read_legal_sources
                from app.rag.parent_expansion import RetrievalError

                progress("Lecture des sources juridiques citées…")
                output = {"action_id": action.id, "action": action.action, "sources": []}
                try:
                    read_results, coverage = await read_legal_sources(
                        db,
                        action.document_ids,
                        source_exclusions=planned.legal_base.excluded_source_types,
                        source_restriction=planned.legal_base.exclusive_source_types or None,
                    )
                    results.extend(read_results)
                    output.update(
                        status="success",
                        coverage=coverage,
                        sources=[
                            {
                                "document_id": item.document_id,
                                "chunk_index": item.chunk_index,
                                "text": item.text,
                                "name": item.doc_name,
                            }
                            for item in read_results
                        ],
                    )
                    legal_executed = True
                except RetrievalError as exc:
                    output.update(status="search_retrieval_error", error=str(exc))
                except Exception:
                    logger.exception("Explicit legal-source reading failed")
                    output.update(status="search_retrieval_error", error="legal_source_read_failed")
                action_outputs[action.id] = output
                tool_results.append(output)
                branch_results.append({**output, "question": action.query or query})
                continue

            if action.action == "find_documents":
                progress("Recherche des documents concernés…")
                lookup = action.lookup
                is_unqualified_extreme = (
                    lookup.name is None
                    and lookup.uploaded_from is None
                    and lookup.uploaded_to is None
                )
                catalogue_limit = lookup.limit if is_unqualified_extreme else max(lookup.limit, 5)
                authorized_conversation = await library.conversation(conversation.id, user)
                found = await library.search(
                    authorized_conversation,
                    name=lookup.name or "",
                    uploaded_from=lookup.uploaded_from,
                    uploaded_to=lookup.uploaded_to,
                    uploaded_by=user.id if lookup.uploader == "current_user" else None,
                    order=lookup.order,
                    offset=0,
                    limit=catalogue_limit,
                )
                candidates = [_candidate_payload(item) for item in found["items"]]
                output = {
                    "action_id": action.id,
                    "action": action.action,
                    "status": (
                        "not_found"
                        if not candidates
                        else "unique"
                        if len(candidates) == 1
                        else "ambiguous"
                    ),
                    "candidates": candidates,
                    "has_more": found["has_more"],
                }
                action_outputs[action.id] = output
                tool_results.append(output)
                continue

            if action.action == "read_documents":
                progress("Consultation des documents…")
                if action.source == "active":
                    selected_references = current_references
                else:
                    source = action_outputs.get(action.source_action_id or "")
                    candidates = source.get("candidates", []) if source else []
                    selected_references = []
                    if len(candidates) == 1:
                        candidate = candidates[0]
                        prepared = await library.prepare(
                            conversation,
                            user,
                            uuid.UUID(candidate["document_id"]),
                            candidate["source_sha256"],
                        )
                        selected_references = [
                            {
                                "document_id": str(prepared["document_id"]),
                                "extraction_id": str(prepared["extraction_id"]),
                                "name": prepared["name"],
                            }
                        ]
                if action.source == "active" and current_documents:
                    results.extend(_document_results(current_documents))
                    status = "success"
                elif selected_references:
                    current_documents, continuity = await read_conversation_documents(
                        db,
                        conversation,
                        user,
                        selected_references,
                        query=query,
                    )
                    current_references = selected_references
                    results.extend(_document_results(current_documents))
                    status = "success"
                else:
                    status = "unresolved"
                output = {
                    "action_id": action.id,
                    "action": action.action,
                    "status": status,
                    "documents": [
                        {
                            "document_id": str(item["document_id"]),
                            "name": item["source_name"],
                            "coverage": item["coverage"],
                            "reading_scope": item.get("transmitted_scope", "full_extracted_text"),
                        }
                        for item in current_documents
                    ]
                    if status == "success"
                    else [],
                }
                action_outputs[action.id] = output
                tool_results.append(output)
                if action.source == "find_result":
                    discovery_read_reached = True
                continue

            if action.action == "search_documents":
                progress("Recherche des informations nécessaires dans vos documents…")
                selected_references = current_references
                if action.document_ids is not None:
                    wanted = {str(i) for i in action.document_ids}
                    available = {str(r["document_id"]) for r in current_references}
                    if not wanted.issubset(available):
                        request_errors.append(
                            {
                                "scope": "document_consultation",
                                "id": action.id,
                                "error": "document_access_error",
                            }
                        )
                        output = {
                            "action_id": action.id,
                            "action": action.action,
                            "status": "document_access_error",
                            "documents": [],
                        }
                        action_outputs[action.id] = output
                        tool_results.append(output)
                        continue
                    selected_references = [
                        r for r in current_references if str(r["document_id"]) in wanted
                    ]
                output = {
                    "action_id": action.id,
                    "action": action.action,
                    "question": action.query,
                    "status": "unresolved",
                    "documents": [],
                }
                if selected_references:
                    try:
                        consulted, _ = await read_conversation_documents(
                            db,
                            conversation,
                            user,
                            selected_references,
                            query=action.query or query,
                        )
                        # Keep every original excerpt and every newly consulted excerpt.
                        # Other active documents and their references must remain available.
                        results.extend(_document_results(consulted))
                        output.update(
                            status="success"
                            if any(d.get("text") for d in consulted)
                            else "no_results",
                            documents=[
                                {
                                    "document_id": str(d["document_id"]),
                                    "name": d["source_name"],
                                    "reading_scope": d.get(
                                        "transmitted_scope", "full_extracted_text"
                                    ),
                                }
                                for d in consulted
                            ],
                        )
                        current_documents = [*current_documents, *consulted]
                    except SQLAlchemyError:
                        # A failed DB transaction cannot safely continue to generation.
                        raise
                    except Exception:
                        logger.exception("Targeted document consultation failed")
                        output["status"] = "document_read_error"
                        request_errors.append(
                            {
                                "scope": "document_consultation",
                                "id": action.id,
                                "error": "document_read_error",
                            }
                        )
                action_outputs[action.id] = output
                tool_results.append(output)
                continue

            if action.action == "search_legal":
                legal_search_count += 1
                if legal_search_count > 3:
                    failure = "legal_search_budget_exceeded"
                    branch_results.append(
                        {
                            "action_id": action.id,
                            "question": action.query or query,
                            "status": failure,
                            "sources": [],
                        }
                    )
                    tool_results.append(
                        {"action_id": action.id, "action": action.action, "status": failure}
                    )
                    continue
                try:
                    if action.id in prefetched:
                        outcome = prefetched[action.id]
                        if isinstance(outcome, BaseException):
                            raise outcome
                    else:
                        progress("Recherche des références utiles…")
                        outcome = await legal_search(
                            action.query or query, search_plan=legal_plan(planned, action)
                        )
                    legal_results, reformulated, legal_trace = outcome
                except Exception:
                    logger.exception("Legal search branch failed")
                    branch_results.append(
                        {
                            "action_id": action.id,
                            "question": action.query or query,
                            "status": "search_retrieval_error",
                            "sources": [],
                        }
                    )
                    tool_results.append(
                        {
                            "action_id": action.id,
                            "action": action.action,
                            "status": "search_retrieval_error",
                        }
                    )
                    continue
                if current_documents:
                    legal_results, excluded = scope_documentary_legal_results(
                        current_documents, legal_results
                    )
                    legal_trace.search_plan_validation["unattached_personal_documents"] = excluded
                known = {
                    (result.document_id, result.chunk_index, result.text) for result in results
                }
                results.extend(
                    result
                    for result in legal_results
                    if (result.document_id, result.chunk_index, result.text) not in known
                )
                branch_results.append(
                    {
                        "action_id": action.id,
                        "question": action.query or query,
                        "status": legal_trace.error
                        or ("success" if legal_results else "no_results"),
                        "chronology": legal_trace.search_plan_validation.get("chronology"),
                        "perf_ms": dict(legal_trace.perf_ms),
                        "usage": dict(legal_trace.search_plan_usage),
                        "sources": [
                            {
                                "document_id": item.document_id,
                                "chunk_index": item.chunk_index,
                                "text": item.text,
                                "name": item.doc_name,
                            }
                            for item in legal_results
                        ],
                    }
                )
                branch_error = legal_trace.error
                # Keep every branch's retrieval evidence: the returned trace is
                # the last branch, so earlier branches would otherwise vanish
                # from the quality page.
                legal_branch_traces.append(
                    {
                        "action_id": action.id,
                        "question": action.query or query,
                        "query_condensed": legal_trace.query_condensed,
                        "variants": legal_trace.variants,
                        "rerank_results": legal_trace.rerank_results[:30],
                        "parent_groups": legal_trace.parent_groups,
                        "perf_ms": dict(legal_trace.perf_ms),
                        "error": branch_error,
                    }
                )
                final_trace = legal_trace
                final_trace.error = None  # Failures belong to their branch, not the other tasks.
                legal_executed = True
                legal_payload = action.legal_search.model_dump(mode="json")
                output = {
                    "action_id": action.id,
                    "action": action.action,
                    "status": branch_error or ("success" if legal_results else "no_results"),
                    "chronology": legal_trace.search_plan_validation.get("chronology"),
                    "result_count": len(legal_results),
                    "sources": branch_results[-1]["sources"],
                }
                action_outputs[action.id] = output
                tool_results.append(output)
                continue

        if final_trace.error:
            break
        if planned.plan.needs_continuation:
            # No new content to reason about: let final generation explain the
            # missing/ambiguous lookup, rather than paying for a second planner.
            has_new_material = any(
                output.get("status") == "success"
                and (
                    output.get("action") == "read_documents"
                    and output.get("documents")
                    or output.get("action") == "search_legal"
                    and output.get("sources")
                )
                for output in action_outputs.values()
            )
            if not has_new_material:
                break
        if not planned.plan.needs_continuation:
            break
        if pass_index == 1:
            final_trace.error = "search_planner_error"
            break

    final_trace.router_raw_response = raw_plans[-1] if raw_plans else None
    if request_errors:
        final_trace.search_plan_validation["request_errors"] = request_errors
    plan_trace = dict(final_trace.search_plan or {})
    plan_trace["orchestration"] = orchestration_plans
    plan_trace["orchestration_raw_responses"] = raw_plans
    plan_trace["tool_results"] = tool_results
    if legal_branch_traces:
        final_trace.search_plan_validation["legal_branches"] = legal_branch_traces
    if current_documents:
        plan_trace["document_task"] = {
            "action": "documents_and_law" if legal_executed else "documents",
            "objective": orchestration_plans[-1]["objective"] if orchestration_plans else query,
            "legal_search": legal_payload,
        }
    final_trace.search_plan = plan_trace
    final_trace.search_plan_usage = {
        **final_trace.search_plan_usage,
        "planning": "conversation_orchestrator",
        "execution": "adaptive" if legal_executed else "document_actions",
        "orchestration": "bounded",
        "planner_calls": len(raw_plans),
        "planner_metrics": planner_metrics,
    }
    if (
        case_file is not None
        and source_message_id is not None
        and applicable_plan is not None
        and applicable_observation_event_id is not None
        and applicable_expected_version is not None
    ):
        from app.services.case_file_service import CaseFileApplyError

        try:
            application_result = await case_service.apply_planner_delta(
                case_file=case_file,
                expected_version=applicable_expected_version,
                case_delta={"entries": []},
                case_tasks=[item.model_dump(mode="json") for item in applicable_plan.case_tasks],
                documents=current_documents,
                source_message_id=source_message_id,
                user_id=user.id,
                observation_event_id=applicable_observation_event_id,
            )
        except Exception as exc:
            # Tasks are bookkeeping: the answer is still generated from the current dossier
            # (reloaded below); only the task records are missing.
            await db.rollback()
            session_rolled_back = True
            await reload_after_rollback(db, case_file, conversation, user)
            error_code = (
                exc.code if isinstance(exc, CaseFileApplyError) else "delta_application_error"
            )
            observation_technical_errors.append(error_code)
            case_not_saved = True
            if application_result is not None:
                # Facts saved earlier in this turn remain; only the tasks are missing.
                application_result = {
                    **application_result,
                    "tasks_created": 0,
                    "created_task_ids": [],
                }
            logger.exception("Case-file planner delta could not be applied")
            try:
                await case_service.record_delta_application_error(
                    case_file=case_file,
                    source_message_id=source_message_id,
                    observation_event_id=applicable_observation_event_id,
                    technical_error=error_code,
                )
            except Exception:
                await db.rollback()
                await reload_after_rollback(db, case_file, conversation, user)
                logger.exception("Case-file delta application error could not be persisted")
    final_trace.case_file_observation = {
        "mode": "applied" if source_message_id is not None else "observation",
        "case_file_id": str(case_file.id) if case_file is not None else None,
        "case_file_version": (
            application_result["version"]
            if application_result is not None
            else case_file.version
            if case_file is not None
            else None
        ),
        "event_ids": observation_event_ids,
        "technical_errors": observation_technical_errors,
        "application_result": application_result,
    }
    generation_case_context = None
    if (
        case_file is not None
        and source_message_id is not None
        and final_trace.error != "case_execution_conflict"
    ):
        _, snapshot = await case_service.observation_context(conversation)
        task_results = []
        available_sources = {str(item.document_id) for item in results}
        by_task = {}
        request_intents = {
            item["id"]: (item.get("search") or {}).get("answer_intent")
            for item in previous_requests
        }
        for task in applicable_plan.case_tasks if applicable_plan else []:
            output = {
                "id": task.id,
                "question": task.question,
                "type": task.task_type,
                "depends_on": task.depends_on,
                "action_ids": task.action_ids,
                "status": "ready_for_generation",
            }
            if request_intents.get(task.id) is not None:
                output["answer_intent"] = request_intents[task.id]
            branches = [item for item in tool_results if item["action_id"] in task.action_ids]
            actions_unavailable = len(branches) != len(task.action_ids) or any(
                item["status"] not in {"success", "unique"} for item in branches
            )
            if (
                any(
                    by_task[item]["status"] in {"blocked", "technical_error"}
                    for item in task.depends_on
                )
                or actions_unavailable
            ):
                output["status"] = "blocked"
            elif task.task_type == "calculation":
                output["status"] = "blocked"
                if task.calculation is not None:
                    progress("Traitement des éléments chiffrés…")
                    spec = task.calculation
                    output["specification"] = spec.model_dump(mode="json")
                    try:
                        if any(item not in available_sources for item in spec.source_document_ids):
                            raise ValueError("calculation_source_unavailable")
                        output["bound_entry_ids"] = validate_fact_bindings(
                            spec, snapshot["entries"]
                        )
                        output["result"] = calculate(spec)
                        output["status"] = "executed"
                    except (ValueError, ArithmeticError, SyntaxError) as exc:
                        output["status"] = "technical_error"
                        output["error"] = str(exc)
            elif (
                task.task_type in {"legal_question", "document_review"}
                and not task.action_ids
                and not task.depends_on
                # Authorised attachments read before planning already supply
                # a direct review; no extra read action is required.
                and (task.task_type != "document_review" or not current_documents)
            ):
                output["status"] = "blocked"
            by_task[task.id] = output
            task_results.append(output)
        from app.services.conversation_requests import compact_case_context

        generation_case_context = {
            "dossier": compact_case_context(snapshot),
            "branches": [
                {
                    **branch,
                    "sources": [
                        {key: value for key, value in source.items() if key != "text"}
                        for source in branch["sources"]
                    ],
                }
                for branch in branch_results
            ],
            "tasks": task_results,
            "technical_errors": observation_technical_errors,
            "request_errors": final_trace.search_plan_validation.get("request_errors", []),
            "consultations": [
                {key: value for key, value in result.items() if key != "sources"}
                for result in tool_results
            ],
        }
        if (
            application_result
            and application_result.get("applied")
            and task_results
            and len(application_result.get("created_task_ids") or []) == len(task_results)
        ):
            from app.services.case_file_service import CaseFileApplyError

            try:
                await case_service.record_task_execution(
                    case_file=case_file,
                    source_message_id=source_message_id,
                    task_ids=application_result["created_task_ids"],
                    task_results=task_results,
                    snapshot=snapshot,
                )
                application_result["version"] = case_file.version
                final_trace.case_file_observation["case_file_version"] = case_file.version
            except Exception as exc:
                await db.rollback()
                session_rolled_back = True
                await reload_after_rollback(db, case_file, conversation, user)
                error_code = (
                    exc.code if isinstance(exc, CaseFileApplyError) else "task_execution_error"
                )
                if not isinstance(exc, CaseFileApplyError):
                    logger.exception("Case-file task execution could not be recorded")
                observation_technical_errors.append(error_code)
                if any(item.get("status") == "executed" for item in task_results):
                    # Never answer with a calculation whose inputs changed concurrently.
                    final_trace.error = "case_execution_conflict"
                else:
                    case_not_saved = True
        final_trace.case_file_observation["execution"] = generation_case_context
    if final_trace.case_file_observation is not None:
        final_trace.case_file_observation["not_saved"] = case_not_saved
        final_trace.case_file_observation["session_rolled_back"] = session_rolled_back
    final_trace.perf_ms.update(case_perf)
    final_trace.perf_ms["conversation_preparation"] = (
        time.perf_counter() - preparation_started
    ) * 1000
    results = list({(r.document_id, r.chunk_index, r.text): r for r in results}.values())
    if not results and branch_results:
        technical_errors = {"search_context_error", "search_reranking_error"}
        # Preserve the existing independent/no-tool response contract for retrieval.
        # Failed ranking or assembly must reach the API's technical error handler.
        if not generate_without_sources:
            technical_errors.add("search_retrieval_error")
        final_trace.error = next(
            (b["status"] for b in branch_results if b["status"] in technical_errors),
            final_trace.error,
        )
        # Every search failed and no task can be answered without it: the user
        # gets the technical search failure, not a generated text about it.
        tasks = (generation_case_context or {}).get("tasks") or []
        if (
            final_trace.error is None
            and not current_documents
            and all(b["status"] in SEARCH_TECHNICAL_ERRORS for b in branch_results)
            and tasks
            and all(task.get("status") in {"blocked", "technical_error"} for task in tasks)
        ):
            final_trace.error = branch_results[0]["status"]
    return PreparedConversation(
        results=results,
        reformulated=reformulated,
        trace=final_trace,
        documents=current_documents,
        references=current_references,
        generate_without_sources=generate_without_sources,
        case_context=generation_case_context,
        drafting=applicable_plan is not None
        and any(task.task_type == "drafting" for task in applicable_plan.case_tasks),
    )
