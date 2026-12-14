"""Prism's research tools and research_decision prompt, over MCP (phase 2).

These are the tools Prism's own research agent (ask_decision_agent.ask)
uses, offered to an engineer's own AI assistant so it can run the same
investigation itself, on its own model. Names, descriptions and parameter
schemas come from ask_decision_agent._build_tools(), and each call runs the
same helper the agent's dispatch runs, so the MCP tools can't drift from
the agent's.

Two of the agent's tools are left out:
- verify_answer calls a language model on Prism's side. Over MCP the
  client's model checks its own draft, following the fact-check rules the
  research_decision prompt carries.
- add_local_source downloads and stores a new source, a write. Every MCP
  tool is read-only.

Access is checked on every call, because over MCP the client chooses the
arguments. On the web page the agent only learns dataset ids from a list
already filtered to what the viewer may see; here a client could send any
id. So:
- a dataset is searchable only if it is in the account's visible corpora
  (its own, or shared), and its query embedding costs nobody anything (a
  keyword-only dataset, or one embedded with a local Ollama model). A
  dataset embedded with a paid provider would spend its owner's credits on
  someone else's question, so it is refused.
- a local source is searchable only if the account can see it.
Everything else these tools read is public IETF data.
"""

from __future__ import annotations

import re
from typing import Any

from core.mcp import types as mcp_types

# The agent's 17 tools minus verify_answer and add_local_source.
RESEARCH_TOOL_NAMES = (
    "list_available_ietf_corpora",
    "search_ietf_evolution_dataset",
    "search_ietf_mailarchive_dataset",
    "fetch_ietf_draft_text",
    "fetch_ietf_rfc_text",
    "diff_ietf_draft_revisions",
    "cite_iddiff_url",
    "search_wg_minutes",
    "get_rfc_relations",
    "find_related_rfc_family",
    "get_iesg_ballot_comments",
    "search_rfc_corpus_bm25",
    "find_similar_rfcs_by_meaning",
    "search_local_drafts_rfc",
    "search_local_mailarchive",
)

# Query embeddings from these providers run on Prism's own machine.
_FREE_EMBEDDING_PROVIDER_RE = re.compile(r"(^|/)ollama$")
_RFC_IDENTIFIER_RE = re.compile(r"^(?:rfc)?\s*(\d+)$", re.IGNORECASE)


class ResearchAccessError(ValueError):
    """The account may not search what the arguments name."""


def research_tools() -> list[mcp_types.Tool]:
    from scripts.agentic_rag.ask_decision_agent import _build_tools

    by_name = {t.name: t for t in _build_tools()}
    missing = [n for n in RESEARCH_TOOL_NAMES if n not in by_name]
    if missing:
        raise RuntimeError(f"research tools missing from _build_tools(): {missing}")
    return [
        mcp_types.Tool(
            name=name,
            description=by_name[name].description,
            inputSchema=by_name[name].parameters,
            annotations=mcp_types.ToolAnnotations(readOnlyHint=True, openWorldHint=True),
        )
        for name in RESEARCH_TOOL_NAMES
    ]


def _embedding_is_free(dataset) -> bool:
    from core.rag.index_processor.constant.index_type import IndexTechniqueType

    if dataset.indexing_technique == IndexTechniqueType.ECONOMY:
        return True
    if not _FREE_EMBEDDING_PROVIDER_RE.search(dataset.embedding_model_provider or ""):
        return False
    retrieval_model = dataset.retrieval_model or {}
    if retrieval_model.get("reranking_enable"):
        provider = (retrieval_model.get("reranking_model") or {}).get("reranking_provider_name") or ""
        return bool(_FREE_EMBEDDING_PROVIDER_RE.search(provider))
    return True


def _visible_dataset(account_id: str, dataset_id: str, *, mail: bool):
    from extensions.ext_database import db
    from models.dataset import Dataset
    from scripts.agentic_rag.ask_decision_agent import _list_available_corpora

    _text, catalog = _list_available_corpora(account_id, include_local_source_lines=False)
    key = "mailarchive_dataset_id" if mail else "evolution_dataset_id"
    if dataset_id not in {entry.get(key) for entry in catalog}:
        raise ResearchAccessError(
            f"No dataset {dataset_id!r} that you can search. Call list_available_ietf_corpora for the ids you can use."
        )
    dataset = db.session.get(Dataset, dataset_id)
    if dataset is None:
        raise ResearchAccessError(f"No dataset found with id {dataset_id!r}.")
    if not _embedding_is_free(dataset):
        raise ResearchAccessError(
            f"Dataset {dataset_id!r} is embedded with a paid model, so searching it would spend its owner's "
            "credits. It can be searched on Prism's own research page, not over MCP."
        )
    return dataset


def _visible_local_source(account_id: str, name: str) -> None:
    from services.ietf_import_service import IetfImportService

    resolved = name.strip()
    rfc = _RFC_IDENTIFIER_RE.match(resolved)
    if rfc:
        resolved = IetfImportService.resolve_draft_name_for_rfc(rfc.group(1)) or resolved
    if resolved not in set(IetfImportService.list_local_source_names(account_id)):
        raise ResearchAccessError(
            f"{name!r} isn't a local source you can search. Call list_available_ietf_corpora to see yours."
        )


def call_research_tool(name: str, args: dict[str, Any], account) -> str:
    """Run one research tool for `account` and return the agent's own text
    observation. Raises ResearchAccessError when the arguments name
    something the account may not search."""
    from scripts.agentic_rag import ask_decision_agent as agent

    def arg(key: str, default: str = "") -> str:
        value = args.get(key)
        return value.strip() if isinstance(value, str) else default

    def int_arg(key: str, default: int, maximum: int) -> int:
        value = args.get(key)
        return max(1, min(int(value), maximum)) if isinstance(value, int) and not isinstance(value, bool) else default

    if name == "list_available_ietf_corpora":
        text, _catalog = agent._list_available_corpora(
            account.id, include_local_source_lines=True, summarize_local_sources=True
        )
        return text
    if name in ("search_ietf_evolution_dataset", "search_ietf_mailarchive_dataset"):
        mail = name == "search_ietf_mailarchive_dataset"
        dataset = _visible_dataset(account.id, arg("dataset_id"), mail=mail)
        query = arg("query")
        if not query:
            raise ResearchAccessError("query is required.")
        hits = agent._retrieve(dataset, query, top_k=15 if mail else 5)
        if mail:
            return agent._format_hits(hits)
        text, _citations = agent._format_evolution_hits(hits)
        return text
    if name == "fetch_ietf_draft_text":
        return agent._fetch_draft_text(arg("draft_name"), arg("revision"), arg("query") or None)
    if name == "fetch_ietf_rfc_text":
        return agent._fetch_rfc_text(arg("rfc_number"), arg("query") or None)
    if name == "diff_ietf_draft_revisions":
        return agent._diff_draft_revisions(
            arg("draft_name"), arg("from_revision"), arg("to_revision"), arg("query") or None
        )
    if name == "cite_iddiff_url":
        return agent._cite_iddiff_url(arg("draft_name"), arg("from_revision"), arg("to_revision"), arg("query") or None)
    if name == "search_wg_minutes":
        return agent._search_wg_minutes(arg("wg"), arg("query"))
    if name == "get_rfc_relations":
        return agent._get_rfc_relations(arg("rfc_number"))
    if name == "find_related_rfc_family":
        return agent._find_related_rfc_family(arg("rfc_number"))
    if name == "get_iesg_ballot_comments":
        return agent._get_iesg_ballot_comments(arg("draft_name"), arg("query") or None)
    if name == "search_rfc_corpus_bm25":
        scope = arg("scope") or "title_abstract"
        return agent._search_rfc_corpus_bm25(arg("query"), scope, int_arg("top_k", 10, 25))
    if name == "find_similar_rfcs_by_meaning":
        return agent._find_similar_rfcs_by_meaning(arg("query"), int_arg("top_k", 10, 25))
    if name in ("search_local_drafts_rfc", "search_local_mailarchive"):
        draft = arg("draft_name")
        _visible_local_source(account.id, draft)
        scope = "content" if name == "search_local_drafts_rfc" else "mail"
        text, _hits = agent._search_local_source(draft, arg("query"), int_arg("top_k", 5, 15), scope=scope)
        return text
    raise KeyError(name)


# -- research_decision prompt -------------------------------------------------

RESEARCH_PROMPT_NAME = "research_decision"

_MCP_PREAMBLE = """\
You are using Prism's research tools over MCP to answer a question about why an IETF \
specification decision was made. Follow Prism's research method below, with three \
differences, because you run the investigation yourself rather than inside Prism:

1. There is no `verify_answer` tool. Where the method says to call it, check your own \
draft instead, strictly, against the fact-check rules at the end of this message. Delete \
an unsupported claim rather than softening it.
2. Tool results are numbered per call, so a number like [1] can repeat across calls. Do \
not cite by those numbers. Cite each claim by its source instead: the Message-ID or mail \
URL of a message, the RFC or draft name with its section, the Live diff URL. Use only \
links and identifiers a tool gave you, exactly as given.
3. `add_local_source` is not available here. If the draft you need has no corpus or local \
source, say so, and suggest adding it on Prism's Sources page.

The question{draft_note}: {question}
"""


def research_prompt_spec() -> mcp_types.Prompt:
    return mcp_types.Prompt(
        name=RESEARCH_PROMPT_NAME,
        title="Research why a decision was made",
        description=(
            "Investigate why an IETF working group made a specification decision, with Prism's research method "
            "and fact-check rules, using Prism's research tools. Your assistant's own model does the reasoning."
        ),
        arguments=[
            mcp_types.PromptArgument(
                name="question",
                description="The decision to explain, e.g. 'Why did BGP make the hold time negotiable?'",
                required=True,
            ),
            mcp_types.PromptArgument(
                name="draft",
                description="Optional draft name or RFC number the question is about.",
                required=False,
            ),
        ],
    )


def research_prompt(arguments: dict[str, str] | None) -> mcp_types.GetPromptResult:
    arguments = arguments or {}
    question = (arguments.get("question") or "").strip()
    if not question:
        raise ValueError("The research_decision prompt needs a question.")
    draft = (arguments.get("draft") or "").strip()
    # The agent's own loaded copies of agent_skill.md and verify_skill.md,
    # so the prompt carries exactly what Prism's agent runs under.
    from scripts.agentic_rag.ask_decision_agent import _INSTRUCTION, _VERIFY_INSTRUCTION

    text = (
        _MCP_PREAMBLE.format(question=question, draft_note=f" (about {draft})" if draft else "")
        + "\n\n## Prism's research method\n\n"
        + _INSTRUCTION
        + "\n\n## Fact-check rules for your own draft\n\n"
        + _VERIFY_INSTRUCTION
    )
    return mcp_types.GetPromptResult(
        description=f"Research: {question}",
        messages=[mcp_types.PromptMessage(role="user", content=mcp_types.TextContent(type="text", text=text))],
    )
