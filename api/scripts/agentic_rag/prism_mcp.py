"""Prism's MCP server: quick lookup tools for an engineer's own AI assistant.

Served at POST {PRISM_URL_PREFIX}/mcp by serve_ui.py (Streamable HTTP,
stateless, plain JSON responses). A request acts as the account its
`prism_pat_` bearer token belongs to (services/prism_access_token_service).

No tool here calls a language model: Prism only retrieves, and the
client's assistant does the reasoning on its own plan. That is also why a
user needs no model of their own in Prism to use these tools.

Quick lookup tools (phase 1):
- find_requirement: exact spec passages for a topic, with section link,
  RFC 2119 requirement level and a status warning.
- rfc_status: is an RFC current, what replaced it, what updates it.
- search_documents: RFCs, drafts and WG mail matching a query.

Research tools and the research_decision prompt (phase 2) are in
prism_mcp_research.py: the tools Prism's own research agent uses, so the
client's assistant can investigate why a decision was made.

Every tool call is logged (account, tool, duration, failed or not; never
arguments or results) through handle_message's record_call, for the
Usage page.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from operator import itemgetter
from typing import Any

from core.mcp import types as mcp_types
from core.mcp.server.streamable_http import negotiate_protocol_version

logger = logging.getLogger(__name__)

SERVER_NAME = "Prism"
SERVER_VERSION = "1.1.0"
INSTRUCTIONS = (
    "Prism is the source for questions about IETF specifications: RFCs, Internet-Drafts and working-group "
    "discussion. Prefer it to memory for any question about what a protocol requires, a default or limit "
    "value, or whether an RFC is still current, since RFCs get obsoleted and updated. "
    "For what a spec says, use find_requirement; for whether an RFC is current, rfc_status; to find "
    "documents, search_documents. Quote passages exactly as returned, keep their section links, and repeat "
    "any status warning: an obsolete or updated RFC may not be the text to implement. "
    "For why a working group decided something, use the research_decision prompt, or the research tools "
    "(start with list_available_ietf_corpora): the reasons are in the mailing-list discussion, not the spec "
    "text. Cite only links and identifiers a tool returned."
)
_STRUCTURED_MIN_VERSION = "2025-06-18"

# RFC 2119 / 8174 keywords, strongest first. Only the capitalised forms are
# requirement keywords (RFC 8174), so matching is case-sensitive.
_LEVELS = (
    ("MUST NOT", ("MUST NOT", "SHALL NOT")),
    ("MUST", ("MUST", "REQUIRED", "SHALL")),
    ("SHOULD NOT", ("SHOULD NOT", "NOT RECOMMENDED")),
    ("SHOULD", ("SHOULD", "RECOMMENDED")),
    ("MAY", ("MAY", "OPTIONAL")),
)
_KEYWORD_RE = re.compile(
    r"\b(MUST NOT|SHALL NOT|SHOULD NOT|NOT RECOMMENDED|MUST|REQUIRED|SHALL|SHOULD|RECOMMENDED|MAY|OPTIONAL)\b"
)
_TOC_LINE_RE = re.compile(r"\.{4,}\s*\d+\s*$", re.MULTILINE)
_DRAFT_NAME_RE = re.compile(r"^draft-[a-z0-9-]+$")
# Sections that never state a requirement but share its vocabulary: change
# logs ("Added text to Section 5 to define IPv6 minimum link MTU"), front
# matter and back matter.
_SKIP_SECTION_RE = re.compile(
    r"^(changes?\b|change log|acknowledg|contributors|references|normative references|informative references|"
    r"authors?'? address|full copyright|copyright|status of this memo|table of contents|index$)",
    re.IGNORECASE,
)


class ToolInputError(ValueError):
    """Bad tool arguments; reported to the assistant as a tool error."""


def requirement_level(text: str) -> tuple[str, list[str]]:
    """(strongest level, keywords found) for a passage; ("none stated", [])
    when it has no capitalised RFC 2119 keyword."""
    found = _KEYWORD_RE.findall(text)
    if not found:
        return "none stated", []
    present = set(found)
    for level, forms in _LEVELS:
        if present.intersection(forms):
            return level, sorted(present, key=found.index)
    return "none stated", []


def split_paragraphs(text: str) -> list[str]:
    """A section's paragraphs, each unwrapped onto one line; drops contents
    lines and fragments too short to be a requirement."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        if _TOC_LINE_RE.search(block):
            continue
        para = " ".join(line.strip() for line in block.splitlines() if line.strip())
        if len(para) >= 40:
            out.append(para)
    return out


def _rfc_num(rfc_id: str) -> int:
    return int(rfc_id.removeprefix("RFC"))


def _fused_rfc_candidates(query: str, top_k: int) -> list[str]:
    """RFC ids for a query: BM25 over titles and abstracts, BM25 over the
    full text, and semantic search, fused by reciprocal rank. The full-text
    and semantic indexes are optional builds; a search whose index isn't
    built returns no results and simply drops out of the fusion."""
    from services.rfc_corpus_index_service import RfcCorpusIndexService

    scores: dict[str, float] = {}
    for search in (
        lambda: RfcCorpusIndexService.search_bm25(query, top_k=top_k * 2),
        lambda: RfcCorpusIndexService.search_bm25(query, scope="full_text", top_k=top_k * 2),
        lambda: RfcCorpusIndexService.search_semantic(query, top_k=top_k * 2),
    ):
        try:
            data = search()
        except Exception:
            logger.exception("RFC search failed for %r", query)
            continue
        for rank, hit in enumerate(data.get("results") or []):
            scores[hit["rfc"]] = scores.get(hit["rfc"], 0.0) + 1.0 / (60 + rank)
    return sorted(scores, key=lambda rid: scores[rid], reverse=True)[:top_k]


def _with_base_specs(candidates: list[str], atlas, cap: int = 9) -> list[str]:
    """Add the specs the candidates update.

    The search indexes rank by title and abstract, where a narrow extension
    ("Send Hold Timer", RFC 9687) names the topic and the base spec it
    updates (BGP-4, RFC 4271) often doesn't, yet the requirement usually
    lives in the base spec. Each candidate's "updates" links, from the
    rfc-atlas data, bring that spec in; a spec several candidates update
    comes first. Obsolete targets are skipped: their replacement is what an
    implementer follows, and it is found on its own merits.
    """
    counts: dict[str, int] = {}
    for rid in candidates:
        status = atlas.status(rid)
        for target in (status or {}).get("updates") or []:
            meta = atlas.doc(target)
            if meta is not None and not meta.obsolete and target not in candidates:
                counts[target] = counts.get(target, 0) + 1
    extra = sorted(counts, key=lambda r: -counts[r])
    return (candidates + extra)[:cap]


def _rfc_sections(rfc_id: str) -> list[dict] | None:
    from scripts.agentic_rag.ask_decision_agent import _RFC_EDITOR_BASE, _http_get_text, _segment_document_text

    text = _http_get_text(f"{_RFC_EDITOR_BASE}rfc{_rfc_num(rfc_id)}.txt")
    return _segment_document_text(text) if text else None


def _draft_sections(draft: str) -> tuple[str, list[dict]] | None:
    from scripts.agentic_rag.ask_decision_agent import (
        _ARCHIVE_BASE,
        _http_get_text,
        _resolve_latest_draft_revision,
        _segment_document_text,
    )

    rev = _resolve_latest_draft_revision(draft)
    if not rev:
        return None
    text = _http_get_text(f"{_ARCHIVE_BASE}{draft}-{rev}.txt")
    return (rev, _segment_document_text(text)) if text else None


def _rank_passages(query: str, docs: list[dict], limit: int) -> list[dict]:
    """Best paragraphs across docs for query. Each doc: {source fields...,
    "sections": [...], "boost": float}. A paragraph must share a term with
    the query; one with a requirement keyword ranks higher."""
    from rank_bm25 import BM25Okapi

    from services.local_source_index_service import _tokenize

    paras: list[tuple[dict, dict, str]] = []
    for doc in docs:
        for section in doc["sections"]:
            if _SKIP_SECTION_RE.match(section.get("title") or ""):
                continue
            for para in split_paragraphs(section["text"]):
                paras.append((doc, section, para))
    if not paras:
        return []
    tokenized = [_tokenize(p[2]) for p in paras]
    query_tokens = list(dict.fromkeys(_tokenize(query)))
    if not query_tokens:
        return []
    scores = BM25Okapi(tokenized).get_scores(query_tokens)
    wanted = set(query_tokens)

    ranked = []
    for i, (doc, section, para) in enumerate(paras):
        overlap = len(wanted.intersection(tokenized[i]))
        if not overlap:
            continue
        level, keywords = requirement_level(para)
        score = (float(scores[i]) + overlap) * (1.3 if keywords else 1.0) * doc["boost"]
        ranked.append((score, doc, section, para, level, keywords))
    ranked.sort(key=itemgetter(0), reverse=True)

    out, per_doc = [], {}
    for _score, doc, section, para, level, keywords in ranked:
        if per_doc.get(doc["id"], 0) >= 2:
            continue
        per_doc[doc["id"]] = per_doc.get(doc["id"], 0) + 1
        number = section.get("number") or ""
        anchor = f"#section-{number}" if number else ""
        out.append(
            {
                "source": doc["id"],
                "kind": doc["kind"],
                "title": doc["title"],
                "section": number or None,
                "section_title": section.get("title") or None,
                "url": doc["url"] + anchor,
                "text": para,
                "level": level,
                "keywords": keywords,
                "status": doc.get("status"),
                "warning": doc.get("warning"),
            }
        )
        if len(out) >= limit:
            break
    return out


def find_requirement(args: dict, account) -> dict:
    from services.rfc_atlas_data import get_atlas, norm

    topic = str(args.get("topic") or "").strip()
    if not topic:
        raise ToolInputError("topic is required, for example 'BGP minimum hold time'.")
    limit = min(max(int(args.get("limit") or 5), 1), 10)
    atlas = get_atlas()
    docs: list[dict] = []

    draft = str(args.get("draft") or "").strip().lower()
    if draft:
        if not _DRAFT_NAME_RE.match(draft):
            raise ToolInputError("draft must be an Internet-Draft name such as 'draft-ietf-quic-transport'.")
        got = _draft_sections(draft)
        if got is None:
            raise ToolInputError(f"Couldn't fetch the latest revision of {draft}.")
        rev, sections = got
        docs.append(
            {
                "id": f"{draft}-{rev}",
                "kind": "draft",
                "title": f"{draft}-{rev}",
                "url": f"https://datatracker.ietf.org/doc/html/{draft}-{rev}",
                "sections": sections,
                "boost": 1.0,
                "warning": "Internet-Draft, not yet a standard: its text can still change.",
            }
        )
    else:
        rfc_arg = args.get("rfc")
        if rfc_arg:
            rid = norm(rfc_arg)
            if not rid or atlas.doc(rid) is None:
                raise ToolInputError(f"{rfc_arg!r} isn't a known RFC number.")
            candidates = [rid]
        else:
            candidates = _with_base_specs(_fused_rfc_candidates(topic, top_k=5), atlas)
        for rid in candidates:
            sections = _rfc_sections(rid)
            meta = atlas.doc(rid)
            if not sections or meta is None:
                continue
            docs.append(
                {
                    "id": f"RFC {meta.num}",
                    "kind": "rfc",
                    "title": meta.title,
                    "url": f"https://www.rfc-editor.org/rfc/rfc{meta.num}",
                    "sections": sections,
                    # Prefer the text in force; an obsolete RFC still shows,
                    # with its warning, when it's the best match.
                    "boost": 0.8 if meta.obsolete else 1.0,
                    "status": meta.status,
                    "warning": atlas.warning(rid),
                }
            )

    passages = _rank_passages(topic, docs, limit)
    return {
        "topic": topic,
        "passages": passages,
        "searched": [d["id"] for d in docs],
        "data_as_of": atlas.built,
        "note": None
        if passages
        else "Nothing in the searched documents matches this topic. Try search_documents, or name the RFC.",
    }


def rfc_status(args: dict, account) -> dict:
    from services.rfc_atlas_data import get_atlas

    rfc_arg = args.get("rfc")
    if not rfc_arg:
        raise ToolInputError("rfc is required, for example '8446'.")
    status = get_atlas().status(rfc_arg)
    if status is None:
        raise ToolInputError(f"{rfc_arg!r} isn't a known RFC number.")
    return status


def search_documents(args: dict, account) -> dict:
    from scripts.agentic_rag.ask_decision_agent import _DATATRACKER_BASE
    from services.ietf_import_service import IetfImportService
    from services.local_source_index_service import LocalSourceIndexService, _tokenize
    from services.rfc_atlas_data import get_atlas

    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolInputError("query is required.")
    kinds = args.get("kinds") or ["rfc", "draft", "mail"]
    if isinstance(kinds, str):
        kinds = [kinds]
    unknown = set(kinds) - {"rfc", "draft", "mail"}
    if unknown:
        raise ToolInputError(f"kinds can be rfc, draft and mail, not {sorted(unknown)}.")
    limit = min(max(int(args.get("limit") or 10), 1), 25)
    draft = str(args.get("draft") or "").strip().lower() or None
    atlas = get_atlas()
    hits: list[dict] = []
    notes: list[str] = []

    if "rfc" in kinds:
        for rid in _fused_rfc_candidates(query, top_k=limit):
            meta = atlas.doc(rid)
            if meta is None:
                continue
            hits.append(
                {
                    "kind": "rfc",
                    "id": f"RFC {meta.num}",
                    "title": meta.title,
                    "year": meta.year,
                    "status": meta.status,
                    "current": not meta.obsolete,
                    "warning": atlas.warning(rid),
                    "url": f"https://www.rfc-editor.org/rfc/rfc{meta.num}",
                }
            )

    visible = set(IetfImportService.list_local_source_names(account.id))
    if draft is not None and draft not in visible:
        raise ToolInputError(f"Prism has no source named {draft} that you can see.")

    if draft is None and ("draft" in kinds or "mail" in kinds):
        words = set(_tokenize(query))
        named = [n for n in sorted(visible) if words.intersection(_tokenize(n.replace("-", " ")))]
        if "draft" in kinds:
            for name in named[:limit]:
                hits.append({"kind": "draft", "id": name, "title": name, "url": f"{_DATATRACKER_BASE}/doc/{name}/"})
        notes.append(
            "Without `draft`, drafts are matched by name only. Pass `draft` to search one draft's full text "
            "and its working group's mail."
        )

    if draft is not None:
        for kind, scope in (("draft", "content"), ("mail", "mail")):
            if kind not in kinds:
                continue
            data = LocalSourceIndexService.search(draft, query, top_k=limit, scope=scope)
            if data.get("error"):
                notes.append(f"{kind}: {data['error']}")
                continue
            for r in data.get("results") or []:
                hits.append(
                    {
                        "kind": r.get("kind") or kind,
                        "id": r.get("id"),
                        "source": draft,
                        "snippet": (r.get("snippet") or "")[:600],
                    }
                )

    return {"query": query, "results": hits, "notes": notes, "data_as_of": atlas.built}


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS: dict[str, tuple[mcp_types.Tool, Callable[[dict, Any], dict]]] = {
    "find_requirement": (
        mcp_types.Tool(
            name="find_requirement",
            title="Find a requirement in the specs",
            description=(
                "Find what IETF specifications require on a topic. Returns the exact passages with RFC section "
                "links, the RFC 2119 requirement level (MUST, SHOULD, MAY...) and a warning when the RFC is "
                "obsolete, updated or has errata. Searches published RFCs; pass `draft` to search an "
                "Internet-Draft instead. Use this for implementation and configuration questions."
            ),
            inputSchema=_schema(
                {
                    "topic": {"type": "string", "description": "What to look up, e.g. 'BGP minimum hold time'."},
                    "rfc": {"type": "string", "description": "Optional RFC number to search within, e.g. '4271'."},
                    "draft": {
                        "type": "string",
                        "description": "Optional Internet-Draft name to search instead of RFCs, "
                        "e.g. 'draft-ietf-idr-bgp-sendholdtimer'. Drafts are not standards yet.",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                },
                ["topic"],
            ),
        ),
        find_requirement,
    ),
    "rfc_status": (
        mcp_types.Tool(
            name="rfc_status",
            title="Check an RFC's status",
            description=(
                "Check whether an RFC is still current: what obsoleted it and the current replacement, which "
                "RFCs update it, what to read with it, and whether it has errata."
            ),
            inputSchema=_schema({"rfc": {"type": "string", "description": "RFC number, e.g. '5246'."}}, ["rfc"]),
        ),
        rfc_status,
    ),
    "search_documents": (
        mcp_types.Tool(
            name="search_documents",
            title="Search RFCs, drafts and mail",
            description=(
                "Search Prism's documents: RFCs (all of them), Internet-Drafts and working-group mail. Pass "
                "`draft` to search one draft's full text and its working group's mailing list, which is where "
                "the reasons behind a change are found."
            ),
            inputSchema=_schema(
                {
                    "query": {"type": "string", "description": "What to search for."},
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["rfc", "draft", "mail"]},
                        "description": "Which kinds to search; all by default.",
                    },
                    "draft": {"type": "string", "description": "Optional draft name to search inside."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
                },
                ["query"],
            ),
        ),
        search_documents,
    ),
}


def render_text(name: str, result: dict) -> str:
    """The readable version of a tool result, for clients that show text."""
    if name == "find_requirement":
        if not result["passages"]:
            return result["note"]
        blocks = []
        for p in result["passages"]:
            where = p["source"] + (f" section {p['section']}" if p["section"] else "")
            head = f"{where} ({p['level']}): {p['url']}"
            warn = f"\nWarning: {p['warning']}" if p.get("warning") else ""
            blocks.append(f'{head}\n"{p["text"]}"{warn}')
        return "\n\n".join(blocks) + f"\n\nRFC status data as of {result['data_as_of']}."
    if name == "rfc_status":
        lines = [f"{result['rfc'].replace('RFC', 'RFC ')}: {result['title']} ({result['year']}, {result['status']})"]
        if result["current"]:
            lines.append("Current: not obsoleted.")
        else:
            lines.append("Obsolete. Current replacement: " + ", ".join(result["replaced_by"]))
        live_updates = [u["rfc"] for u in result["updated_by"] if u["current"]]
        if live_updates:
            lines.append("Updated by: " + ", ".join(live_updates))
        if result["read_with"]:
            lines.append("Read with: " + ", ".join(result["read_with"]))
        if result["has_errata"]:
            lines.append(f"Has errata: {result['errata_url']}")
        lines.append(f"Data as of {result['data_as_of']}.")
        return "\n".join(lines)
    lines = []
    for h in result["results"]:
        if h["kind"] == "rfc":
            warn = f" [{h['warning']}]" if h.get("warning") else ""
            lines.append(f"{h['id']} ({h['year']}, {h['status']}): {h['title']} {h['url']}{warn}")
        elif h.get("snippet"):
            lines.append(f"{h['kind']} {h['id']}: {h['snippet'][:300]}")
        else:
            lines.append(f"{h['kind']} {h['id']}: {h.get('url', '')}")
    lines.extend(result.get("notes") or [])
    return "\n".join(lines) or "No matches."


_research_tool_list: list[mcp_types.Tool] | None = None


def _research_tools() -> list[mcp_types.Tool]:
    global _research_tool_list
    if _research_tool_list is None:
        from scripts.agentic_rag.prism_mcp_research import research_tools

        _research_tool_list = research_tools()
    return _research_tool_list


def _is_research_tool(name: str) -> bool:
    from scripts.agentic_rag.prism_mcp_research import RESEARCH_TOOL_NAMES

    return name in RESEARCH_TOOL_NAMES


def _text_result(text: str, *, is_error: bool = False) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=text)], isError=is_error)


def _call_tool(params: mcp_types.CallToolRequestParams, account, protocol_version: str) -> mcp_types.CallToolResult:
    if _is_research_tool(params.name):
        from scripts.agentic_rag.prism_mcp_research import ResearchAccessError, call_research_tool

        try:
            return _text_result(call_research_tool(params.name, dict(params.arguments or {}), account))
        except ResearchAccessError as exc:
            return _text_result(str(exc), is_error=True)
    entry = TOOLS.get(params.name)
    if entry is None:
        raise KeyError(params.name)
    _tool, fn = entry
    try:
        result = fn(dict(params.arguments or {}), account)
    except ToolInputError as exc:
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=str(exc))], isError=True)
    structured = result if protocol_version >= _STRUCTURED_MIN_VERSION else None
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=render_text(params.name, result))],
        structuredContent=structured,
        isError=False,
    )


def handle_message(
    body: Any,
    account,
    protocol_header: str | None,
    rate_limit: Callable[[], bool],
    record_call: Callable[[str, int, bool], None] | None = None,
) -> tuple[int, dict | None]:
    """One MCP JSON-RPC message -> (HTTP status, JSON body or None).

    rate_limit() is called before each tool call and returns True when the
    account is over its limit. record_call(tool, duration_ms, is_error), if
    given, is called after each tool call, for the Usage page.
    """
    if not isinstance(body, dict):
        return 400, _error(None, mcp_types.INVALID_REQUEST, "Send one JSON-RPC message per request.")
    request_id = body.get("id")
    method = body.get("method")
    is_notification = "id" not in body

    if is_notification:
        # notifications/initialized and any other notification: accepted, no body.
        return 202, None
    if not isinstance(method, str):
        return 400, _error(request_id, mcp_types.INVALID_REQUEST, "method is required.")

    is_initialize = method == "initialize"
    version = negotiate_protocol_version(protocol_header, is_initialize)
    if version is None:
        return 400, _error(
            request_id, mcp_types.INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {protocol_header}"
        )
    params = body.get("params") or {}

    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            negotiated = (
                requested
                if isinstance(requested, str) and requested in mcp_types.SERVER_SUPPORTED_PROTOCOL_VERSIONS
                else mcp_types.SERVER_LATEST_PROTOCOL_VERSION
            )
            result: mcp_types.Result = mcp_types.InitializeResult(
                protocolVersion=negotiated,
                capabilities=mcp_types.ServerCapabilities(
                    tools=mcp_types.ToolsCapability(listChanged=False),
                    prompts=mcp_types.PromptsCapability(listChanged=False),
                ),
                serverInfo=mcp_types.Implementation(name=SERVER_NAME, version=SERVER_VERSION),
                instructions=INSTRUCTIONS,
            )
        elif method == "ping":
            result = mcp_types.EmptyResult()
        elif method == "tools/list":
            structured = version >= _STRUCTURED_MIN_VERSION
            tools = [tool for tool, _fn in TOOLS.values()] + _research_tools()
            if not structured:
                tools = [tool.model_copy(update={"title": None, "annotations": None}) for tool in tools]
            result = mcp_types.ListToolsResult(tools=tools)
        elif method == "tools/call":
            call = mcp_types.CallToolRequestParams.model_validate(params)
            if call.name not in TOOLS and not _is_research_tool(call.name):
                return 200, _error(request_id, mcp_types.INVALID_PARAMS, f"Unknown tool: {call.name}")
            if rate_limit():
                return 200, _error(request_id, mcp_types.INVALID_REQUEST, "Rate limit reached; try again later.")
            started = time.monotonic()
            failed = True
            try:
                result = _call_tool(call, account, version)
                failed = result.isError
            finally:
                if record_call is not None:
                    try:
                        record_call(call.name, int((time.monotonic() - started) * 1000), failed)
                    except Exception:
                        logger.exception("Could not record the MCP call to %s", call.name)
        elif method == "prompts/list":
            from scripts.agentic_rag.prism_mcp_research import research_prompt_spec

            result = mcp_types.ListPromptsResult(prompts=[research_prompt_spec()])
        elif method == "prompts/get":
            from scripts.agentic_rag.prism_mcp_research import RESEARCH_PROMPT_NAME, research_prompt

            get = mcp_types.GetPromptRequestParams.model_validate(params)
            if get.name != RESEARCH_PROMPT_NAME:
                return 200, _error(request_id, mcp_types.INVALID_PARAMS, f"Unknown prompt: {get.name}")
            result = research_prompt(get.arguments)
        else:
            return 200, _error(request_id, mcp_types.METHOD_NOT_FOUND, f"Method not found: {method}")
    except ValueError as exc:
        return 200, _error(request_id, mcp_types.INVALID_PARAMS, str(exc))
    except Exception:
        logger.exception("Prism MCP %s failed", method)
        return 200, _error(request_id, mcp_types.INTERNAL_ERROR, "Internal error in Prism; it has been logged.")

    return 200, {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": result.model_dump(by_alias=True, mode="json", exclude_none=True),
    }


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
