"""Seeded-agent variant of the Decision Rationale agent.

sync_decision_agent.py builds a standalone Agent-chat app (mode: agent-chat,
strategy: function_call) that decides for itself, per turn, whether to call
the mailarchive dataset tool. Two full 7-case battery runs against that app
(before and after hardening the prompt with an explicit "you MUST search
mailarchive" rule) both showed a 2-of-7 skip rate -- and one of those skips
produced a fully fabricated named source with an exact timestamp, with zero
supporting tool call to trace it to.

The root cause isn't a weak prompt: core/agent/fc_agent_runner.py calls
model_instance.invoke_llm(...) with no tool_choice parameter at all (grepped
the whole api/core tree -- there is no tool_choice/forced-tool concept
anywhere in this codebase), so every iteration is "auto" and whether the
mailarchive tool gets called is entirely the model's own judgment call.

A first version of this script fixed that by dropping the agent loop
entirely: retrieve both datasets deterministically, then one plain LLM call
over the fixed results. That guaranteed the search but also gave up the
thing agentic RAG is actually supposed to buy -- the model could no longer
rewrite the query and search again if the first pass came back thin, or ask
a clarifying question.

A second version force-seeded BOTH searches up front, using the raw
question text as the query for each. That regressed the evolution/decision
lookup: that dataset is keyword/BM25-indexed (economy indexing technique),
and both battery runs show the model reliably formulates a tight key-phrase
query for it on its own (e.g. "Safety of LEDBAT" rather than the full
question) -- feeding it the raw natural-language question instead diluted
the keyword match and picked the wrong decision entirely in testing (a
"Safety of LEDBAT" question resolved to an unrelated TARGET/GAIN
parameter-removal diff). Evolution search was never actually the reliability
problem in the battery runs -- it was always called, correctly -- so
force-seeding it was solving a problem that didn't exist while introducing a
new one.

A third version only intervened exactly where the real problem was: the
agent runs its normal function-calling loop, untouched, from turn one, with
both datasets as live tools and the model free to phrase and rephrase each
query itself. The one change was a safety net -- if the model is ever about
to produce a final answer without having called the mailarchive tool even
once, that's intercepted and a mailarchive search is forced in Python before
the loop is allowed to finish.

This version adds two more tools rather than more prompt text, closing a gap
that no amount of prompting can close on its own: the model's only way to
check its own claims was re-reading the same retrieved excerpts it already
had, in the same call that generated the claims -- which is architecturally
weaker than a genuinely separate check (this is exactly why
sync_decision_bot.py's fixed pipeline has a dedicated, separate fact-check
LLM call rather than relying on the explain step to self-police).

- `fetch_ietf_draft_text` / `fetch_ietf_rfc_text`: the model can fetch a
  specific draft revision or the final RFC directly from the primary source
  (ietf.org/rfc-editor.org) and search it for a phrase, instead of trusting
  only whatever the evolution dataset happened to precompute. This is the
  same manual verification step used out-of-band, by hand, to catch (and
  then correct) a real reasoning mistake earlier in this project: an
  INIT_CWND claim was initially flagged as fabricated because it wasn't in
  the evolution dataset's retrieved chunk, until fetching the actual rev-09
  draft text directly confirmed the claim was correct and the dataset's
  chunk was simply incomplete for that query. The agent gets that same
  ability now, as a tool call rather than a manual side-channel.
- `verify_answer`: a separate, fresh LLM call (its own system prompt, no
  chat history, low temperature) that audits a draft answer against every
  piece of evidence actually retrieved so far -- the fixed pipeline's
  fact-check step, exposed as something the agent can invoke on itself
  rather than either a forced Python step or a same-call self-check. As
  with mailarchive, self-direction alone isn't trusted to be reliable: a
  safety net forces exactly one verify_answer call before any final answer
  is accepted, mirroring the mailarchive safety net below. If the model
  already called it voluntarily, nothing is overridden.

A fifth tool, `diff_ietf_draft_revisions`, adds a second, genuinely
independent opinion on what changed between two revisions: it shells out to
the real `iddiff` tool (ietf-tools/iddiff on PyPI, added as a project
dependency in api/pyproject.toml) rather than reusing
ietf_import_service.py's own _diff_version_pair logic that built the
evolution dataset in the first place -- a dataset-side gap and a bug in the
diff tool that produced it would be the same bug seen twice; a different
tool's independent diff is a real second signal, not a second look through
the same lens.

Also added: a plain Python-level retry around every invoke_llm() call
(_invoke_llm_with_retry), mirroring sync_decision_bot.py's own
retry_config fix for the exact same transient-429 failure mode -- that fix
is a Dify workflow-node setting, which doesn't exist for a script that
calls invoke_llm() directly, so this reimplements the same 2-retries/8s
policy by hand.

Everything above was still bound to one hard-coded evolution/mailarchive
dataset pair, passed in via CLI flags before the agent ever ran -- fine for
one draft (LEDBAT), but not a system that could handle any IETF draft
without a human hard-wiring dataset ids for it first. This version makes
dataset selection something the agent discovers, not something we pre-wire:

- `list_available_ietf_corpora`: enumerates every evolution dataset in this
  Dify instance by content signature -- every chunk generate_draft_evolution
  produces starts with a self-describing `ietf-evolution draft:<name>`
  header, so which draft a dataset belongs to is recoverable directly from
  its data, regardless of how the dataset's display name was later edited by
  hand (confirmed necessary: the live datasets table has evolution datasets
  named inconsistently, e.g. "draft-ietf-ledbat-..." vs
  "draft-ietf-ledbat-congestion-evolution-paragraph"). For each discovered
  draft, the tool resolves its owning working group live via IETF
  Datatracker (draft -> group -> group's list_email/acronym) and looks that
  acronym up in a small hand-maintained _MAILARCHIVE_REGISTRY dict. That
  registry step is unavoidable for now: unlike the evolution side, mailarchive
  datasets carry no equivalent self-describing header in their content (spot
  checked directly against the live data) and this instance's actual
  mailarchive datasets have messy, human-picked names ("ledbat-ml",
  "ledbat-ml-new", "ledbat-new-new") with no structured link back to a WG at
  all -- there is nothing in the data to auto-discover there, so a small
  registry (edited by hand whenever a new WG's mailarchive dataset is built)
  is the honest, minimal fix rather than inventing a fake auto-discovery
  mechanism the data doesn't actually support.
- `search_ietf_evolution_dataset` / `search_ietf_mailarchive_dataset` replace
  the old per-dataset-id-named tools (`dataset_<uuid>`) with two fixed-name
  tools that take an explicit `dataset_id` argument, so the same tool works
  for whichever dataset the agent discovered rather than being permanently
  bound to one dataset chosen before the conversation even started.
- `evolution_dataset_id` / `mailarchive_dataset_id` are now optional hints to
  `ask()` rather than required. Passed explicitly (as every existing battery
  test script does), behavior is unchanged. Omitted, the agent must discover
  first -- and a new safety-net floor forces exactly one
  list_available_ietf_corpora call if the model tries to answer without ever
  having called it or been given a hint, mirroring the mailarchive/verify
  safety nets already in place. The mailarchive floor itself now forces a
  search using whichever dataset_id was discovered or hinted, and simply
  doesn't force a guess when that's genuinely unresolvable (no corpus found,
  or more than one draft matched with no way to know which one is meant) --
  forcing an arbitrary dataset id would be worse than not forcing at all.

Verified end-to-end with a second draft (draft-ietf-sidr-bgpsec-protocol /
RFC 8205, WG sidr) added purely to prove this generalizes -- zero dataset
hints, correct discovery, correct answer, citations checked against the
raw retrieval.

Two more additions make this practical for how people actually ask
questions, not just how the discovery mechanism happens to work internally:

- list_available_ietf_corpora's catalog now also resolves and shows each
  draft's published RFC number (via the datatracker doc-page redirect --
  the draft-keyed API record's own rfc/rfc_number fields are always null,
  confirmed directly, even for long-published drafts). People naturally
  say "why does RFC 8205 ..." rather than naming the draft file, and
  without this the agent had no way to connect the two.
- A --draft CLI flag (name, RFC number, or WG acronym) resolves eagerly
  against that same catalog before the agent loop starts, converting to
  the same dataset-id hints --evolution-dataset/--dataset already
  support -- a human-typeable alternative to raw UUIDs nobody would
  actually know, with the same efficiency win of skipping discovery
  entirely when given. An unresolvable or ambiguous hint fails loudly
  with the list of known drafts rather than silently guessing one.

Every answer now also carries a live, clickable citation -- a link on
IETF's own hosted diff viewer (author-tools.ietf.org/iddiff) for the
actual revision pair the answer is about, confirmed to support anchoring
straight to the exact changed hunk (every hunk on a rendered page gets its
own <tr id="diffNNNN">, in document order -- verified directly against a
real page). Every evolution-dataset hit already carries this URL for free
(cite_iddiff_url exists separately for the pricier, hunk-precise version
on demand). Getting it to reliably show up in the final answer text needed
the same lesson as the mailarchive-search and verify_answer safety nets:
prompt instruction alone wasn't enough -- a real run cited the right
revision pair inline while a *different* run of the same question cited
nothing at all. _finalize_answer appends one in Python, deterministically,
skipping only when the model already included a citation itself (checked
by URL substring, not an exact phrase, since confirmed the model paraphrases
the lead-in text around the link) -- and when appending, matches whichever
seen evolution hit's revision pair is actually mentioned in the answer
text, not just the top-ranked hit of the last search (confirmed necessary:
a real run's answer discussed a rev08->rev09 change while the top hit for
that query was a different, less relevant rev04->rev05 pair).

No Dify core files are touched, and neither the existing sync_decision_bot*.py
chatflow nor sync_decision_agent.py's Agent app are modified -- this is a new,
separate script.

Run inside the api container:

    docker exec -w /app/api docker-api-1 python scripts/agentic_rag/ask_decision_agent.py \
        --dataset <mailarchive-dataset-id> --evolution-dataset <evolution-dataset-id> \
        --query "Why was INIT_CWND set to 4?"
"""

# ruff: noqa: T201 — stdout output is the point of a CLI tool

import argparse
import json
import operator
import re
import sys
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, "/app/api")

from app_factory import create_app

# sync_decision_bot.py hit this exact failure mode (OpenRouter 429 under free-tier
# load) and fixed it with a workflow-node retry_config -- a Dify graph-node setting
# that doesn't exist here, since this script calls invoke_llm() directly in Python.
# _LLM_RETRIES/_LLM_RETRY_SECONDS mirror that fix's numbers (2 retries, 8s) for the
# same reason: smooth a transient spike, not paper over a persistent failure.
_LLM_RETRIES = 2
_LLM_RETRY_SECONDS = 8


_LEADING_THINK_BLOCK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)


def _strip_reasoning_tags(text: str) -> str:
    """Strip a leading <think>...</think> block some models (confirmed:
    GLM-5.3 via an OpenAI-API-compatible endpoint) inline directly into
    message.content instead of returning it in a separate reasoning field
    the way Claude's/Gemini's own thinking blocks are kept out of the
    visible answer. Left unstripped, this dumps the model's raw internal
    monologue in front of every answer a real Prism user sees. Anchored at
    the start and looped (not a single global replace) so back-to-back
    leading blocks are all removed without risking a match on literal
    "<think>" text the model might legitimately quote later in a real
    answer -- confirmed live: the RFC 1752/1715 IPv6 address-size answer
    ran through this exact path.
    """
    while True:
        new_text = _LEADING_THINK_BLOCK_RE.sub("", text, count=1)
        if new_text == text:
            return text
        text = new_text


_OLLAMA_PROVIDER = "langgenius/ollama/ollama"
# Only Ollama's own plugin has a hardcoded, non-configurable 300s read
# timeout on the generation call itself (confirmed live: a slow local model
# left to run until its context window filled blew well past that and
# failed every real query with no usable error). Capping max_tokens there
# is the fix for THAT specific problem -- it is not a general "keep every
# model's answers short" policy, and applying it unconditionally to every
# provider was a real bug, confirmed live for a completely different one
# (an OpenAI-API-compatible gateway with no such timeout at all): a
# reasoning model's own <think> block spent the whole 1500-token budget on
# a large accumulated context, closed the tag exactly as the cap hit, and
# left zero characters for the actual answer -- a real "nothing shows up"
# production failure for a provider this cap was never meant to touch.


def _invoke_llm_with_retry(model_instance, usage_sink: list | None = None, **kwargs):
    from core.plugin.impl.exc import PluginInvokeError
    from graphon.model_runtime.errors.invoke import InvokeError

    if model_instance.provider == _OLLAMA_PROVIDER:
        model_parameters = dict(kwargs.get("model_parameters") or {})
        model_parameters.setdefault("max_tokens", 1500)
        kwargs["model_parameters"] = model_parameters

    for attempt in range(_LLM_RETRIES + 1):
        try:
            result = model_instance.invoke_llm(**kwargs)
            if usage_sink is not None:
                usage_sink.append(result.usage)
            if isinstance(result.message.content, str) and "<think>" in result.message.content:
                result.message.content = _strip_reasoning_tags(result.message.content)
            return result
        except (PluginInvokeError, InvokeError) as exc:
            if attempt == _LLM_RETRIES:
                raise
            # Some models (e.g. gpt-6.1-sol via an openai_api_compatible
            # endpoint) reason internally by default and reject function
            # tools combined with that default outright -- confirmed live:
            # "Function tools with reasoning_effort are not supported for
            # gpt-6.1-sol in /v1/chat/completions ... set reasoning_effort
            # to 'none'." That's deterministic, not transient -- retrying
            # with the same parameters just repeats it (confirmed live:
            # three identical 400s, ~8s apart), so this is the one
            # retry-loop error worth actually fixing before the next
            # attempt rather than just waiting out. Reacting to the error
            # text instead of proactively sending reasoning_effort for
            # every call that exposes the parameter rule -- confirmed live
            # that rule is exposed for GLM/Mistral too (an admin-set
            # "Thinking Mode Support" toggle, not a real capability
            # signal), so sending it unconditionally would risk an
            # unrecognized-parameter rejection on backends that don't
            # actually need or expect it.
            exc_text = str(exc)
            if "reasoning_effort" in exc_text and "not supported" in exc_text:
                model_parameters = dict(kwargs.get("model_parameters") or {})
                model_parameters["reasoning_effort"] = "none"
                kwargs["model_parameters"] = model_parameters
            elif "reasoning_effort" in exc_text and "does not support" in exc_text and "Supported values are" in exc_text:
                # "none" itself isn't universally accepted either --
                # confirmed live, gpt-6.1-sol's own error on THAT attempt:
                # "'reasoning_effort' does not support 'none' with this
                # model. Supported values are: 'low', 'medium', 'high',
                # and 'xhigh'." The error always lists this specific
                # model's real valid options, so pick the lowest one
                # offered instead of guessing a second hardcoded value.
                options = re.findall(r"'(\w+)'", exc_text.rsplit("Supported values are", 1)[-1])
                if options:
                    model_parameters = dict(kwargs.get("model_parameters") or {})
                    model_parameters["reasoning_effort"] = options[0]
                    kwargs["model_parameters"] = model_parameters
            time.sleep(_LLM_RETRY_SECONDS)


def _summarize_usage(usage_log: list) -> dict:
    """Collapses every LLMUsage seen across one ask() call (the main loop's
    iterations plus any verify_answer call) into one dict a caller can store
    on a single Message row -- Message has no concept of "one turn, several
    LLM calls", so this is the honest total for that turn.
    """
    total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "total_price": Decimal(0), "latency": 0.0}
    currency = "USD"
    for usage in usage_log:
        total["prompt_tokens"] += usage.prompt_tokens
        total["completion_tokens"] += usage.completion_tokens
        total["total_tokens"] += usage.total_tokens
        total["total_price"] += usage.total_price
        total["latency"] += usage.latency
        currency = usage.currency
    total["currency"] = currency
    return total


def _load_skill(filename: str) -> str:
    """Load an agent instruction file from this directory.

    Kept as a real file (not a Python string constant) for the same reason
    Claude Code's own Skills are files, not code: prompt wording is content,
    not logic -- reading, diffing, and editing it shouldn't require touching
    Python string-escaping, and a single file can be loaded by both this
    script and serve_ui.py's UI without a second copy to drift out of sync.
    """
    return (Path(__file__).parent / filename).read_text(encoding="utf-8").strip()


_INSTRUCTION = _load_skill("agent_skill.md")
_VERIFY_INSTRUCTION = _load_skill("verify_skill.md")

# Three forced safety-net rounds (discovery, mailarchive, verify_answer) plus
# room for the model's own self-directed searches/fetches/re-verification.
_MAX_ITERATIONS = 10

# How many of the final iterations are reserved for the forced safety nets
# (see _dispatch_tool_call's own three "Safety net #..." blocks) -- a plain
# research question that keeps calling tools every single round never
# naturally reaches the "model stopped calling tools" branch those checks
# live in, so without this the nets were budgeted in name only: confirmed
# live, a question that drove 181 citations across 8 distinct tools never
# once paused, hit the final forced-answer round directly, and verify_answer
# never ran at all. Once the loop enters its last _SAFETY_NET_RESERVE
# rounds with any net still unsatisfied, tools are withheld that round too
# (same as the true final round, just without claiming to be it) so the
# model is pushed into the same branch early enough for the real checks
# below to actually run, with one round of slack for a failed verify_answer
# to retry past a transient error (confirmed live: two gpt.uio.no timeouts
# in a row on one question) rather than being accepted as done forever.
_SAFETY_NET_RESERVE = 4

# Single source of truth for "no model was picked" -- ask() and
# decision_thread() each used to hardcode this pair as their own default
# parameter values, which could silently drift out of sync on a future
# edit to just one of them.
#
# Deliberately empty, not a literal provider/model -- per explicit user
# direction: whichever model is configured as the tenant's own Dify
# Settings -> Model Provider -> System Model default should always be
# what every caller with no explicit override actually runs, without
# needing a code change here every time that setting changes (this
# already happened once: langgenius/anthropic/anthropic, picked when
# Anthropic credits were available, stopped being usable when they
# expired). ModelManager.get_model_instance() already implements exactly
# this fallback on its own -- passing an empty/falsy provider makes it
# call get_default_model_instance(), which reads the tenant's actual
# TenantDefaultModel row -- so leaving these empty is sufficient; no
# separate lookup needs writing here.
_DEFAULT_MODEL_PROVIDER = ""
_DEFAULT_MODEL_NAME = ""

# The single Research entry point: one genuinely thorough pass that decides
# its own scope, replacing the old Deep Dive/Panorama split -- ask() takes
# both as optional overrides (see its docstring), so a direct ask() call
# (eval/battery scripts, the old Ask/Investigate baseline) that omits them
# is completely unaffected.
_RESEARCH_MAX_ITERATIONS = 20
_RESEARCH_ADDENDUM = (
    "Go deeper than usual on this question: don't settle for the first search "
    "result. If evidence looks thin, ambiguous, or contradictory, try at "
    "least one differently-phrased search before concluding there's nothing "
    "more. When it would materially strengthen the answer, fetch the actual "
    "draft or RFC text to confirm exact wording rather than trusting the "
    "evolution dataset's diff alone, and use diff_ietf_draft_revisions as an "
    "independent second opinion on a change that matters. Prioritize "
    "thoroughness over speed -- more tool calls are fine if they add real "
    "evidence, not just repetition."
)

# Which of these two gets appended to _RESEARCH_ADDENDUM is decided by ask()
# itself, from whether a --draft hint was actually given (see its own
# assembly of system_instruction) -- never both at once, since they give
# directly contradictory guidance on the same question (go wide vs stay put).
_WIDE_SCOPE_ADDENDUM = (
    "No specific draft was selected for this question, so decide for yourself whether it's "
    "scoped to one draft or RFC's own history, or whether it's actually about the WIDER RFC "
    "landscape -- and proceed accordingly; don't assume it's narrow just because it names one "
    "draft. When it needs the wider landscape, proactively use get_rfc_relations, "
    "find_related_rfc_family, and search_rfc_corpus_bm25 to find other RFCs connected to the one "
    "in question -- structurally (obsoletes/updates), by citation (find_related_rfc_family), and "
    "by topic (search_rfc_corpus_bm25, which takes an RFC number directly as its query and "
    "searches using that RFC's own title+abstract). find_related_rfc_family requires an exact "
    "keyword match and can come back empty even when a real family exists (a confirmed, known "
    "limitation -- not evidence that nothing exists), so if it's empty, try search_rfc_corpus_bm25 "
    "with the same RFC number before concluding there's no broader family. When the question is "
    "about evolution across several RFCs, explain what each one specifically added, corrected, or "
    "superseded -- cite the actual RFC numbers you found via these tools, don't rely on your own "
    "prior knowledge of them without checking Datatracker first. If the user is asking you to "
    "gather, pull, crawl, or build up local material on a topic (not just explain it), use "
    "add_local_source on the RFCs you found that genuinely look central to the question -- not "
    "every RFC discovery/search tool returns, since each add_local_source call is a real, "
    "moderately expensive fetch, not a free lookup. After pulling one, search_local_drafts_rfc and "
    "search_local_mailarchive can query it immediately in this same conversation, so you can "
    "actually read what you just pulled before finishing your answer, not just report that you "
    "pulled it -- and since rationale lives in the mail, not the spec text, search_local_mailarchive "
    "is the one that actually answers a WHY question. search_local_mailarchive's coverage is "
    "scoped per WORKING GROUP, not per draft: once you pull one draft, searching it also searches "
    "its WG's entire mail archive, not just that one draft's own thread. So if the central RFCs "
    "you found span more than one WG (each add_local_source/list_available_ietf_corpora result "
    "names the WG), pull and search at least one representative draft from EACH distinct WG before "
    "concluding the discussion was narrow -- stopping at the first WG that returns a hit, when the "
    "question is genuinely cross-WG, understates the breadth a wide-scope question actually needs."
)

_NARROW_SCOPE_ADDENDUM = (
    "A specific draft was already selected for this question before you were asked -- that "
    "selection IS the scope, not a hint to go verify or second-guess against the wider landscape. "
    "Stay within that one draft (and its published RFC, if any) and its own working group's mail "
    "archive and meeting minutes for this entire answer. Do NOT call get_rfc_relations, "
    "find_related_rfc_family, search_rfc_corpus_bm25, or find_similar_rfcs_by_meaning, and do NOT "
    "add_local_source/search_local_drafts_rfc/search_local_mailarchive/fetch_ietf_draft_text/"
    "fetch_ietf_rfc_text any draft or RFC other than the one selected -- those are for the "
    "cross-RFC-landscape case, which an explicit draft selection rules out here. "
    "search_wg_minutes and get_iesg_ballot_comments remain fully in scope: they're this draft's own "
    "WG/review history, not the wider landscape, so reach for them the same as always if mail "
    "search comes up thin. A short or fragment-like question (a bare keyword or phrase, not a full "
    "sentence) on top of an explicit draft selection is an especially strong signal the user wants "
    "exactly this narrow, fast answer -- not an exhaustive survey of the whole archive."
)

_ARCHIVE_BASE = "https://www.ietf.org/archive/id/"
_RFC_EDITOR_BASE = "https://www.rfc-editor.org/rfc/"
_DATATRACKER_BASE = "https://datatracker.ietf.org"

# No structured metadata links a mailarchive dataset back to a WG or draft --
# unlike the evolution side's self-describing `ietf-evolution draft:X` header,
# mailarchive dataset content is just raw thread/message text (confirmed by
# inspecting the live data), and this instance's actual mailarchive datasets
# have inconsistent, hand-picked names with no derivable link at all. This is
# a small, hand-maintained bridge until/unless that changes -- add an entry
# whenever a new WG's mailarchive dataset is built.
_MAILARCHIVE_REGISTRY: dict[str, str] = {
    # Both entries point at BM25/economy datasets. A rigorous comparison
    # (raw retrieval rank at top_k=50, plus full end-to-end answer quality)
    # showed the semantic/parent-child convention -- originally thought to
    # be the better choice, per LEDBAT's own earlier build -- actually
    # measurably underperforms BM25 for this content on BOTH drafts: the
    # lc_semantic sub-chunker over-fragments heavily-quoted, threaded mail
    # text into tiny decontextualized pieces (some a single word), and those
    # fragments crowd out substantive hits in semantic search results. The
    # semantic datasets are kept, unused, as records rather than deleted:
    # ledbat-new-new (bbcde280-4130-4dee-bbcb-73664cc43b58) and
    # draft-ietf-sidr-bgpsec-protocol-mailarchive-semantic
    # (929b0b5f-262f-46fd-88c7-940a96374373).
    "ledbat": "cd7ef874-417e-45a6-a917-461e4cdf20c3",
    "sidr": "369c22a1-c5c5-41be-8be7-97daa311f8a2",
}


def _discover_evolution_corpora(viewer_account_id: str | None = None) -> list[dict]:
    """Auto-discover evolution datasets by content signature, not by name.

    Every chunk generate_draft_evolution produces starts with a self-describing
    `ietf-evolution draft:<name>` header -- that's a reliable signature
    regardless of how the dataset's display name was later edited by hand
    (the live datasets table has exactly this problem: "draft-ietf-ledbat-..."
    vs "draft-ietf-ledbat-congestion-evolution-paragraph" for the same draft).

    viewer_account_id filters which datasets are even visible: a dataset's
    own creator sees it regardless of permission, everyone else only sees it
    once its Dify Studio permission is anything other than the ONLY_ME
    default -- reusing Dify's own dataset-sharing control (set in Studio,
    not by Prism) as the "shared" signal, rather than inventing a second one.
    Omitting viewer_account_id (an internal/no-viewer-context caller) sees
    only already-shared datasets, same fail-closed default as
    IetfImportService.list_local_source_names.
    """
    from extensions.ext_database import db
    from models.dataset import Dataset, DatasetPermissionEnum, DocumentSegment

    header_re = re.compile(r"^ietf-evolution draft:(\S+)")
    results: list[dict] = []
    for dataset in db.session.query(Dataset).all():
        is_owner = bool(viewer_account_id) and dataset.created_by == viewer_account_id
        shared = dataset.permission != DatasetPermissionEnum.ONLY_ME
        if not (is_owner or shared):
            continue
        segment = (
            db.session.query(DocumentSegment)
            .filter_by(dataset_id=dataset.id)
            .order_by(DocumentSegment.position)
            .first()
        )
        if not segment or not segment.content:
            continue
        match = header_re.match(segment.content)
        if not match:
            continue
        results.append(
            {
                "dataset_id": dataset.id,
                "dataset_name": dataset.name,
                "draft_name": match.group(1),
                "created_at": dataset.created_at,
                "owner_account_id": dataset.created_by,
                "shared": shared,
            }
        )
    return results


def _resolve_wg_for_draft(draft_name: str) -> str | None:
    """Live lookup of a draft's owning WG acronym via IETF Datatracker
    (draft -> group -> acronym) -- Redis-cached (see
    ietf_import_service.cached_datatracker_resolution).

    Confirmed live that leaving this (and _resolve_rfc_number_for_draft)
    uncached made _list_available_corpora's registered-corpora loop re-hit
    Datatracker for every draft on every single /api/research call --
    harmless at a handful of drafts, but at the ~300 local sources one
    deployment accumulated, a single research question took 10+ minutes
    with no error and nothing saved, because the client gave up waiting
    long before the sweep finished.
    """
    import httpx

    from services.ietf_import_service import cached_datatracker_resolution

    def _fetch() -> str | None:
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                doc_resp = client.get(
                    f"{_DATATRACKER_BASE}/api/v1/doc/document/{draft_name}/", params={"format": "json"}
                )
                if doc_resp.status_code != 200:
                    return None
                group_url = doc_resp.json().get("group")
                if not group_url:
                    return None
                group_resp = client.get(f"{_DATATRACKER_BASE}{group_url}", params={"format": "json"})
                if group_resp.status_code != 200:
                    return None
                return group_resp.json().get("acronym")
        except httpx.HTTPError:
            return None

    return cached_datatracker_resolution(f"ietf_wg_acronym_for_draft:{draft_name}", _fetch)


def _resolve_rfc_number_for_draft(draft_name: str) -> str | None:
    """Live lookup of the RFC number a draft was published as, if any --
    Redis-cached (see ietf_import_service.cached_datatracker_resolution)
    under the same key namespace as IetfImportService.resolve_rfc_number_for_draft,
    since both compute the identical value from the identical lookup.

    Datatracker's draft-keyed document record always has rfc/rfc_number set
    to null (checked directly -- confirmed even for long-published drafts),
    so the only lookup that actually works is the plain doc page's redirect:
    https://datatracker.ietf.org/doc/<draft_name>/ 302s to
    https://datatracker.ietf.org/doc/rfcNNNN/ once a draft is published,
    and just stays on the draft's own page otherwise. Returns None if
    unpublished or on any lookup failure.
    """
    import httpx

    from services.ietf_import_service import cached_datatracker_resolution

    def _fetch() -> str | None:
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                resp = client.get(f"{_DATATRACKER_BASE}/doc/{draft_name}/")
                if resp.status_code != 200:
                    return None
                match = re.search(r"/doc/rfc(\d+)/", str(resp.url))
                return match.group(1) if match else None
        except httpx.HTTPError:
            return None

    return cached_datatracker_resolution(f"ietf_rfc_number_for_draft:{draft_name}", _fetch)


def _list_available_corpora(
    viewer_account_id: str | None = None,
    *,
    include_local_source_lines: bool = True,
    summarize_local_sources: bool = False,
) -> tuple[str, list[dict]]:
    """Return (formatted catalog for the tool observation, structured catalog).

    include_local_source_lines=False skips the local-only-sources text block
    below entirely -- confirmed live, it alone made the real caller of this
    (/api/corpora, which only ever reads the structured `catalog` return
    value and discards the formatted text) take 87s+ on a deployment with
    ~300 local sources, resolving each one's WG via live Datatracker calls
    purely to build a text block that caller never uses. ask()'s own tool
    calls (which DO need that text) leave this at its default.

    summarize_local_sources=True keeps the section (so the model still learns
    local sources exist at all) but replaces the full per-draft enumeration
    with a single count + guidance line, skipping every per-draft Datatracker
    WG resolution -- confirmed live that with 8,375 accumulated local sources
    (up from ~300 when include_local_source_lines was added), the full
    listing alone took 8+ minutes and produced a ~280,000-token tool result
    that outright overflowed a 262k-context model's prompt on the very next
    LLM call, and would still dominate/degrade context on a larger-context
    model even without erroring outright. Only meaningful when
    include_local_source_lines is True; ask()'s no-draft-hint tool call path
    (the "panorama question" case -- confirmed live this is exactly when the
    full listing used to fire) passes this instead of the old unconditional
    enumeration, since the model demonstrably still finds the right local
    source by guessing its draft/WG name directly rather than reading it off
    this catalog.

    The structured form is `[{draft_name, rfc_number, wg, evolution_dataset_id,
    mailarchive_dataset_id}]` -- used by ask() to auto-seed the mailarchive
    safety net's candidate dataset id when there's exactly one unambiguous
    draft (today's reality; deliberately not guessed at when there's more
    than one), and to resolve a user-given --draft hint (name, RFC number, or
    WG acronym) to the right entry.

    Includes each draft's published RFC number (when it has one) specifically
    so a question phrased as "why does RFC 8205 ..." resolves correctly --
    people reasonably refer to a published spec by its RFC number, not its
    draft name, and the draft name alone (the only thing the content-signature
    discovery in _discover_evolution_corpora can see) doesn't carry that.

    viewer_account_id is passed straight through to _discover_evolution_corpora
    and to the local-sources listing below it -- see _discover_evolution_corpora's
    own docstring for the visibility rule (own datasets + anything shared).
    """
    corpora = _discover_evolution_corpora(viewer_account_id)
    by_draft: dict[str, list[dict]] = {}
    for entry in corpora:
        by_draft.setdefault(entry["draft_name"], []).append(entry)

    catalog: list[dict] = []
    lines: list[str] = []

    if not by_draft:
        lines.append("No evolution corpora found in this Dify instance.")
    else:
        # wg/rfc_number resolution is two uncached live Datatracker round
        # trips per draft (see _resolve_wg_for_draft/_resolve_rfc_number_for_draft's
        # own docstrings) -- run concurrently across all registered drafts
        # instead of serially, same reasoning/pattern as serve_ui.py's
        # _enrich(): confirmed live that this serial loop alone, across the
        # full set of registered dataset corpora accumulated over a long
        # session, was enough by itself to make every /api/corpora and
        # /api/corpora/freshness call (this is called at the top of both,
        # unconditionally, before freshness's own pagination even applies)
        # take several minutes.
        sorted_names = sorted(by_draft)

        def _resolve_one(draft_name: str) -> tuple[str, str | None, str | None]:
            return draft_name, _resolve_wg_for_draft(draft_name), _resolve_rfc_number_for_draft(draft_name)

        resolved: dict[str, tuple[str | None, str | None]] = {}
        with ThreadPoolExecutor(max_workers=min(24, max(1, len(sorted_names)))) as pool:
            for draft_name, wg, rfc_number in pool.map(_resolve_one, sorted_names):
                resolved[draft_name] = (wg, rfc_number)

        for draft_name in sorted_names:
            entries = sorted(by_draft[draft_name], key=operator.itemgetter("created_at"), reverse=True)
            newest = entries[0]
            wg, rfc_number = resolved[draft_name]
            mailarchive_dataset_id = _MAILARCHIVE_REGISTRY.get(wg) if wg else None
            catalog.append(
                {
                    "draft_name": draft_name,
                    "rfc_number": rfc_number,
                    "wg": wg,
                    "evolution_dataset_id": newest["dataset_id"],
                    "mailarchive_dataset_id": mailarchive_dataset_id,
                    "owner_account_id": newest["owner_account_id"],
                    "shared": newest["shared"],
                }
            )
            rfc_suffix = f", published as RFC {rfc_number}" if rfc_number else " (not yet published as an RFC)"
            lines.append(
                f"Draft: {draft_name}{rfc_suffix}" + (f" (WG: {wg})" if wg else " (WG: could not be resolved)")
            )
            for entry in entries:
                marker = " <- most recent, recommended" if entry is newest else ""
                lines.append(f"  evolution dataset_id={entry['dataset_id']} name={entry['dataset_name']!r}{marker}")
            if mailarchive_dataset_id:
                lines.append(f"  mailarchive dataset_id={mailarchive_dataset_id}")
            else:
                lines.append("  mailarchive dataset: none registered for this WG -- discussion search unavailable")

    # Local sources (Sources tab "Add a new draft as a source") are never a
    # real Dify dataset -- see services.ietf_import_service.register_local_source
    # -- so they don't belong in `catalog` (which drives real dataset_id
    # hints/resolution elsewhere in ask()). Mentioned here purely as extra
    # context so the model knows search_local_drafts_rfc/search_local_mailarchive
    # are worth trying for them, since there's no other discovery path that
    # would tell it these exist at all.
    if include_local_source_lines:
        registered_names = set(by_draft.keys())
        local_lines = _list_indexed_local_sources(
            exclude=registered_names, viewer_account_id=viewer_account_id, summary_only=summarize_local_sources
        )
        if local_lines:
            lines.append("")
            lines.append(
                "Local-only sources (added via the Sources tab, indexed locally via BM25 -- "
                "search with search_local_drafts_rfc (spec text) and/or search_local_mailarchive "
                "(rationale/discussion), NOT search_ietf_evolution_dataset/"
                "search_ietf_mailarchive_dataset, since these have no real Dify dataset):"
            )
            lines.extend(local_lines)

    return "\n".join(lines), catalog


def _list_indexed_local_sources(
    exclude: set[str], viewer_account_id: str | None = None, *, summary_only: bool = False
) -> list[str]:
    """One line per locally-tracked source that actually has a built local
    index -- an unindexed local source (downloaded but "Build index" never
    clicked) has nothing for search_local_drafts_rfc/search_local_mailarchive
    to search, so it's left out rather than advertising a call that would
    just fail.

    viewer_account_id restricts this to sources visible to that account
    (their own pulls plus anything shared) -- see
    IetfImportService.list_local_source_names.

    summary_only=True skips the per-draft WG resolution and per-draft line
    below entirely and returns just a one-line count + guidance instead --
    list_local_source_names itself is a cheap DB query either way; it's the
    per-draft resolve_wg_for_draft loop beneath it that doesn't scale (see
    _list_available_corpora's summarize_local_sources docstring for the
    8,375-sources measurement this is responding to).
    """
    from services.ietf_import_service import IetfImportService
    from services.local_source_index_service import LocalSourceIndexService

    draft_names = [d for d in IetfImportService.list_local_source_names(viewer_account_id) if d not in exclude]
    if not draft_names:
        return []
    if summary_only:
        return [
            f"  ({len(draft_names)} locally-indexed draft sources available -- too many to list "
            "individually. Call search_local_drafts_rfc / search_local_mailarchive directly with a "
            "draft name you already know, or call this tool again with a draft hint to see one entry's "
            "detail; these tools work even for a source not named here.)"
        ]

    # Same reasoning as the registered-corpora loop above: resolve_wg_for_draft
    # is two uncached live Datatracker round trips per draft -- with the
    # ~300 local sources this deployment has accumulated, running that
    # serially here (on every single /api/corpora[/freshness] call) was the
    # other half of the multi-minute hang. get_index_status itself is pure
    # local filesystem/Redis, cheap, left sequential.
    def _resolve_wg(draft_name: str) -> tuple[str, str | None]:
        return draft_name, IetfImportService.resolve_wg_for_draft(draft_name)

    wg_by_draft: dict[str, str | None] = {}
    if draft_names:
        with ThreadPoolExecutor(max_workers=min(24, len(draft_names))) as pool:
            for draft_name, wg in pool.map(_resolve_wg, draft_names):
                wg_by_draft[draft_name] = wg

    lines = []
    for draft_name in draft_names:
        wg = wg_by_draft[draft_name]
        status = LocalSourceIndexService.get_index_status(draft_name, wg)
        if not status.get("built"):
            continue
        by_kind = status.get("by_kind", {})
        kind_summary = ", ".join(f"{n} {k}" for k, n in by_kind.items())
        lines.append(f"  {draft_name}: {status.get('total_documents', 0)} documents indexed ({kind_summary})")
    return lines


def _resolve_draft_hint(hint: str, catalog: list[dict]) -> dict | None:
    """Match a human-given --draft hint (draft name, RFC number, or WG
    acronym, in any casing) against a corpora catalog entry. Returns None if
    it matches nothing or more than one entry -- callers should treat both as
    "couldn't resolve" rather than guessing.
    """
    needle = hint.strip().lower()
    needle_rfc = re.sub(r"^rfc\s*", "", needle)

    matches = [
        entry
        for entry in catalog
        if needle == entry["draft_name"].lower()
        or (entry.get("wg") and needle == entry["wg"].lower())
        or (entry.get("rfc_number") and needle_rfc == entry["rfc_number"])
    ]
    return matches[0] if len(matches) == 1 else None


_EVOLUTION_ENTRY_RE = re.compile(
    r"^ietf-evolution draft:(\S+) from:(\S+) to:(\S+) section:(\S+) change:(added|removed|modified)(?: \| (.*))?"
)
# generate_draft_evolution (ietf_import_service.py) emits exactly one of
# these three fixed phrasings depending on change type -- a closed set, not
# a heuristic, so matching them directly is reliable rather than guessing at
# arbitrary before/after prose.
_BODY_MODIFIED_RE = re.compile(r"Before \(rev \S+\):\n(.*?)\n\nAfter \(rev \S+\):\n(.*)", re.DOTALL)
_BODY_ADDED_RE = re.compile(r"New section added in rev \S+:\n(.*)", re.DOTALL)
_BODY_REMOVED_RE = re.compile(r"Section removed after rev \S+:\n(.*)", re.DOTALL)
_THREAD_SUBJECT_RE = re.compile(r"^Thread: (.+?) \(")
# build_thread_records (services/email_threading.py) embeds each message's
# archive URL in its own marker line so citations survive child splitting.
# That url is a real https://mailarchive.ietf.org/... permalink only for
# mail from ~2014 onward (Archived-At header); older mail falls back to a
# synthetic "mid:<message-id>" identity (services/ietf_import_service.py),
# which is not a fetchable link -- callers must check the scheme.
_MESSAGE_MARKER_RE = re.compile(r"^--- Message \d+ \| (.+?) \| (.+?) \| (\S+) ---$", re.MULTILINE)


def _extract_message_links(text: str) -> list[dict]:
    """Pull {from, date, url} per message marker out of a mailarchive
    segment's text, keeping only entries with a real http(s) permalink --
    pre-2014 mail has no Archived-At header and only carries a non-fetchable
    "mid:..." identity, so it's dropped here rather than shown as a dead link.
    """
    links = []
    for match in _MESSAGE_MARKER_RE.finditer(text):
        from_field, date_field, url = match.group(1), match.group(2), match.group(3)
        if url.startswith("http://") or url.startswith("https://"):
            links.append({"from": from_field, "date": date_field, "url": url})
    return links


def _resolve_discussion_links(mailarchive_dataset, candidate: dict) -> list[dict]:
    """Find the real archive link(s) for a winning discussion candidate.

    The candidate's own text usually already contains build_thread_records()'s
    marker line for the message it's from -- but Economy/BM25 indexing can
    split one thread-part document into several keyword segments, and a BM25
    hit can land on a segment further into a message's body, past its marker
    line (spot-checked directly against live data: this genuinely happens).
    When that leaves _extract_message_links empty, walk backward through the
    same document's earlier segments (by position) for the nearest preceding
    marker instead of surfacing no link at all.
    """
    links = _extract_message_links(candidate["text"])
    if links or not candidate.get("document_id"):
        return links

    from extensions.ext_database import db
    from models.dataset import DocumentSegment

    siblings = (
        db.session.query(DocumentSegment)
        .filter(
            DocumentSegment.dataset_id == mailarchive_dataset.id,
            DocumentSegment.document_id == candidate["document_id"],
        )
        .order_by(DocumentSegment.position)
        .all()
    )
    cutoff = next((i for i, seg in enumerate(siblings) if seg.index_node_id == candidate.get("doc_id")), None)
    if cutoff is None:
        return []
    for seg in reversed(siblings[: cutoff + 1]):
        found = _extract_message_links(seg.content)
        if found:
            return found[-1:]
    return []


def _resolve_discussion_links_local(candidate: dict) -> list[dict]:
    """Local-source equivalent of _resolve_discussion_links -- no
    DocumentSegment-sibling fallback, since a local source's BM25 index has
    no such table at all. _extract_message_links already works on any text
    carrying build_thread_records()'s marker line regardless of where that
    text came from (confirmed: local mail archives are threaded by the same
    shared pipeline real-dataset mailarchives are), so the common case is
    unaffected; only the rare mid-message BM25-split edge case that fallback
    existed for is left unresolved here rather than chasing it into a
    second, local-only sibling-walk that duplicates the real one.
    """
    return _extract_message_links(candidate["text"])


def _find_local_discussion_candidates(draft_name: str, query_text: str, top_k: int = 5) -> list[dict]:
    """Local-source equivalent of _find_discussion_candidates -- same
    pre-filtering logic (administrative-notice drop, cap at 3), sourced from
    LocalSourceIndexService's own BM25 mail index instead of a real Dify
    mailarchive dataset's retrieval. document_id/doc_id stay None (there's
    no DocumentSegment table backing a local index to trace them to), which
    is fine: _resolve_discussion_links_local never reads them.
    """
    from services.ietf_import_service import IetfImportService
    from services.local_source_index_service import LocalSourceIndexService

    if not query_text.strip():
        return []
    query = " ".join(query_text.split()[:30])
    result = LocalSourceIndexService.search(draft_name, query, top_k=top_k, scope="mail")
    kept = []
    for hit in result.get("results") or []:
        text = hit.get("snippet", "")
        subject_match = _THREAD_SUBJECT_RE.match(text)
        subject = subject_match.group(1) if subject_match else ""
        if subject and IetfImportService._is_administrative_notice(subject):
            continue
        kept.append({"text": text, "document_id": None, "doc_id": None})
        if len(kept) >= 3:
            break
    return kept


def _find_discussion_candidates(mailarchive_dataset, query_text: str, top_k: int = 5) -> list[dict]:
    """Gather candidate mailarchive messages for one specific change's own
    wording -- NOT a relevance verdict. Tried treating "any non-administrative
    BM25 hit" as the verdict directly (dropping Secretariat/datatracker bot
    noise via the same _is_administrative_notice heuristic
    services/ietf_import_service.py uses at ingestion time); on a real
    89-edge thread that flagged 100% of edges as "having discussion" --
    zero signal, because a WG mailing list is topically homogeneous enough
    that "shares vocabulary with the change" and "actually explains this
    specific change" aren't separable by keyword retrieval alone. The
    administrative filter still earns its keep here as a cheap pre-filter
    to shrink what the judgment call in _judge_lane_discussion has to read,
    just not as the accept/reject decision itself.

    Each returned dict is {"text", "document_id", "doc_id"} rather than a
    bare string -- document_id/doc_id (the segment's index_node_id) are kept
    so a winning candidate's real archive URL can be traced back to its
    source segment later, even when the candidate text itself doesn't carry
    a message marker line (see _resolve_discussion_links).
    """
    from services.ietf_import_service import IetfImportService

    if not mailarchive_dataset or not query_text.strip():
        return []
    # Lesson from this project's own retrieval testing: a short, distinctive
    # snippet beats a whole paragraph as a BM25 query.
    query = " ".join(query_text.split()[:30])
    hits = _retrieve_documents(mailarchive_dataset, query, top_k=top_k)
    kept = []
    for hit in hits:
        text = hit.page_content
        subject_match = _THREAD_SUBJECT_RE.match(text)
        subject = subject_match.group(1) if subject_match else ""
        if subject and IetfImportService._is_administrative_notice(subject):
            continue
        kept.append(
            {
                "text": text,
                "document_id": hit.metadata.get("document_id") if hit.metadata else None,
                "doc_id": hit.metadata.get("doc_id") if hit.metadata else None,
            }
        )
        if len(kept) >= 3:
            break
    return kept


_PASSAGE_QUESTIONS_INSTRUCTION = (
    "You are a technically curious reader of IETF Internet-Drafts and RFCs. You are "
    "given one specific passage someone just selected, plus which section it's in "
    "and which document. Write short, substantive questions a knowledgeable reader "
    "might actually want answered about THIS passage's own technical content, "
    "design rationale, trade-offs, or protocol implications -- not about its "
    "revision history, authorship, or the drafting process (a draft being revised "
    "repeatedly over time is normal and never itself interesting). Ground every "
    "question in something the passage actually says, not a generic question that "
    "would fit any protocol document.\n\n"
    "Respond with exactly 4 questions, one per line, no numbering, no bullet "
    "points, no preamble or commentary -- just the 4 questions."
)


def _suggest_passage_questions(
    selected_text: str,
    section_id: str,
    section_title: str,
    draft_name: str,
    rfc_number: str | None,
    model_instance,
) -> list[str]:
    """One short LLM call: 4 content-grounded candidate follow-up questions
    about the EXACT passage a Document viewer click selected, for Findings'
    empty-state (see renderSuggestedQuestions in serve_ui_spectrum_template.html)
    to offer when a paragraph trace lands there with no main Ask() turn yet.

    Deliberately NOT the lineage walk's own revision-number/discussion-found
    facts (from_rev/to_rev/has_discussion) -- confirmed this read as
    uninteresting by design, not just poorly worded: a draft getting revised
    repeatedly is the normal IETF process, not a question worth asking. This
    reads the passage's own technical content instead, the same way a human
    reader actually curious about it would.

    Returns [] (never raises) on any failure -- a missing suggestion list is
    a quiet no-op for the caller, same conservative-by-design rule
    _judge_lane_discussion follows for discussion-matching.
    """
    from graphon.model_runtime.entities import SystemPromptMessage, UserPromptMessage

    user_prompt = (
        f"Document: {draft_name}{f' (published as RFC {rfc_number})' if rfc_number else ''}\n"
        f"Section {section_id} ({section_title or 'untitled'})\n\n"
        f"Selected passage:\n{selected_text[:1500]}"
    )
    try:
        result = _invoke_llm_with_retry(
            model_instance,
            prompt_messages=[
                SystemPromptMessage(content=_PASSAGE_QUESTIONS_INSTRUCTION),
                UserPromptMessage(content=user_prompt),
            ],
            model_parameters={"temperature": 0.4},
            tools=[],
            stop=[],
            stream=False,
        )
    except Exception:
        return []

    content = result.message.content
    content = content if isinstance(content, str) else str(content)
    questions = [re.sub(r"^[\s\-*\d.)]+", "", line).strip() for line in content.splitlines()]
    return [q for q in questions if q][:4]


_LANE_DISCUSSION_INSTRUCTION = (
    "You are auditing whether specific email discussions genuinely explain specific "
    "design-decision changes in an IETF draft. You are given one section's decision "
    "text across several consecutive revisions, and for each transition between two "
    "revisions, a numbered list of candidate mailing-list messages found via keyword "
    "search -- not yet verified as actually relevant.\n\n"
    "For each transition, decide whether ANY candidate specifically explains why the "
    "text changed the way it did for THAT transition -- not just a message about the "
    "same general topic or protocol. Multiple unrelated decisions get discussed in "
    "the same time period on a WG mailing list; a candidate only counts if it "
    "specifically connects to this exact change. It is common and expected for a "
    "transition to have no genuinely relevant candidate -- say so plainly rather "
    "than picking the closest topical match out of reluctance to say none.\n\n"
    "Respond with exactly one line per transition, in the same order given, in this "
    "exact format and nothing else:\n"
    "TRANSITION <n>: RELEVANT <candidate number>\n"
    "or\n"
    "TRANSITION <n>: NONE"
)


def _judge_lane_discussion(
    lane: dict,
    resolve_links_fn,
    model_instance,
    on_event=None,
) -> None:
    """Mutate lane['edges'] in place, setting has_discussion/discussion per
    edge via a SINGLE LLM call over the whole lane's transitions together --
    not one call per edge. Giving the model every transition's before/after
    text and candidates at once (rather than one edge in isolation) lets it
    correctly attribute which candidate belongs to which transition, and
    keeps the cost to one call per lane regardless of how many edges it has
    (a 13-lane thread costs ~13 calls, not one per edge).

    No-ops (leaves has_discussion=False, discussion=None) if no edge has any
    candidates, or if the model's response doesn't parse -- conservative by
    design, matching this project's existing rule that an unsupported claim
    should be dropped, not guessed into looking supported.

    resolve_links_fn(candidate) -> list[dict]: how to turn a winning
    candidate into real clickable archive link(s) -- a real mailarchive
    dataset needs a DocumentSegment-sibling-walk fallback
    (_resolve_discussion_links); a local source's own search snippet never
    needs that fallback (see _resolve_discussion_links_local), so this is a
    callback rather than a hardcoded dataset lookup.
    """
    from graphon.model_runtime.entities import SystemPromptMessage, UserPromptMessage

    for edge in lane["edges"]:
        edge["has_discussion"] = False
        edge["discussion"] = None
        edge["discussion_links"] = []

    if not any(edge.get("_candidates") for edge in lane["edges"]):
        return

    prompt_lines = [f"Section {lane['section']} ({lane['title'] or 'untitled'})", ""]
    for i, edge in enumerate(lane["edges"], start=1):
        prompt_lines.append(f"=== TRANSITION {i}: rev {edge['from_rev']} -> rev {edge['to_rev']} ===")
        candidates = edge.get("_candidates") or []
        if not candidates:
            prompt_lines.append("(no candidate messages found)")
        for j, cand in enumerate(candidates, start=1):
            prompt_lines.append(f"--- candidate {j} ---\n{cand['text'][:600]}")
        prompt_lines.append("")

    if on_event:
        title_suffix = f" ({lane['title']})" if lane["title"] else ""
        on_event({"stage": "thinking", "message": f"Thinking about §{lane['section']}{title_suffix}…"})
    try:
        result = _invoke_llm_with_retry(
            model_instance,
            prompt_messages=[
                SystemPromptMessage(content=_LANE_DISCUSSION_INSTRUCTION),
                UserPromptMessage(content="\n".join(prompt_lines)),
            ],
            # top_p omitted: some model providers (e.g. Anthropic's newer
            # Claude models) reject a request that sets both temperature
            # and top_p, and top_p=1 was a no-op default anyway. max_tokens
            # is NOT set here -- see _invoke_llm_with_retry's own comment on
            # _OLLAMA_PROVIDER for why that has to be scoped to Ollama only,
            # not every provider's call.
            model_parameters={"temperature": 0.1},
            tools=[],
            stop=[],
            stream=False,
        )
    except Exception:
        return

    content = result.message.content
    content = content if isinstance(content, str) else str(content)

    verdict_re = re.compile(r"TRANSITION\s+(\d+):\s*(RELEVANT\s+(\d+)|NONE)", re.IGNORECASE)
    for match in verdict_re.finditer(content):
        idx = int(match.group(1)) - 1
        if not (0 <= idx < len(lane["edges"])):
            continue
        if match.group(3):
            candidates = lane["edges"][idx].get("_candidates") or []
            cand_idx = int(match.group(3)) - 1
            if 0 <= cand_idx < len(candidates):
                winner = candidates[cand_idx]
                lane["edges"][idx]["has_discussion"] = True
                lane["edges"][idx]["discussion"] = winner["text"]
                lane["edges"][idx]["discussion_links"] = resolve_links_fn(winner)


def _parse_evolution_body(body: str) -> tuple[str | None, str | None]:
    """Extract (before_text, after_text) from an evolution segment's body --
    the part after its self-describing header line. Either side can be None
    (an "added" entry has no before-state; a "removed" one has no after).
    """
    match = _BODY_MODIFIED_RE.search(body)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    match = _BODY_ADDED_RE.search(body)
    if match:
        return None, match.group(1).strip()
    match = _BODY_REMOVED_RE.search(body)
    if match:
        return match.group(1).strip(), None
    return None, None


def _normalize_needles(query: str | list[str]) -> tuple[list[str], str]:
    """Returns (needles, display_query). needles is always a list, used
    for AND-matching (a segment must contain every needle) -- a single
    string degenerates to today's exact-phrase behavior (one needle),
    unchanged for every existing caller (the manual Track phrase box still
    sends one free-text phrase). A list requests the newer "all of these
    keywords" matching, used by the automatic post-answer tracking (see
    api_decision_thread's own "keywords" param) -- the real motivating
    case: "Why is the backoff with ECN similar to loss?" extracts two
    keywords (ECN, backoff) neither of which alone pins down the specific
    decision as precisely as both together. display_query is what callers
    show/store in the result's own "query" field and in progress messages.
    """
    if isinstance(query, str):
        needles = [query.strip().lower()] if query.strip() else []
        display = query.strip()
    else:
        cleaned = [q.strip() for q in query if q.strip()]
        needles = [q.lower() for q in cleaned]
        display = " + ".join(cleaned)
    return needles, display


def _drafts_with_matches(query: str | list[str], catalog: list[dict]) -> list[str]:
    """Which draft names have at least one evolution-dataset segment whose
    header+body contains every needle in *query* (case-insensitive) -- used
    to auto-resolve "no specific draft given" deterministically, via the
    same content search decision_thread() itself uses, rather than
    guessing or requiring an LLM call just to pick a draft.
    """
    from extensions.ext_database import db
    from models.dataset import DocumentSegment

    needles, _ = _normalize_needles(query)
    matches = []
    for entry in catalog:
        segments = db.session.query(DocumentSegment).filter_by(dataset_id=entry["evolution_dataset_id"]).all()
        if any(s.content and all(n in s.content.lower() for n in needles) for s in segments):
            matches.append(entry["draft_name"])
    return matches


def _rev_key(rev: str) -> int:
    return int(rev) if rev.isdigit() else 10**9


def _section_sort_key(section: str) -> tuple:
    # (0, int) for numeric parts, (1, str) for non-numeric ones ("M1"-style
    # appendix sections) -- keeps every tuple position the same shape so
    # mixed numeric/non-numeric sections never raise comparing an int to a
    # str.
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.findall(r"\d+|\D+", section))


def _build_evolution_lane(section_matches: list[dict], draft_name: str, find_candidates) -> dict:
    """One section's cross-revision timeline: a list of text snapshots
    (nodes, one per revision where the matched text existed) connected by
    edges (one per consecutive node pair, each carrying a live diff URL and,
    once _judge_lane_discussion runs, a discussion verdict).

    find_candidates(text) -> list[dict]: how to gather candidate discussion
    messages for one node's text -- a real dataset's _find_discussion_candidates
    or a local source's _find_local_discussion_candidates, kept as a callback
    so this function (originally decision_thread()'s own closure) doesn't
    care which kind of draft it's building a lane for.
    """
    nodes: dict[str, str] = {}
    edges: list[dict] = []
    seen_hops: set[tuple[str, str]] = set()
    title = ""
    for m in section_matches:
        hop = (m["from_rev"], m["to_rev"])
        if hop in seen_hops:
            continue
        seen_hops.add(hop)
        title = title or m["title"]
        if m["before"] and m["from_rev"] not in nodes:
            nodes[m["from_rev"]] = m["before"]
        if m["after"]:
            nodes[m["to_rev"]] = m["after"]
        edges.append(
            {
                "from_rev": m["from_rev"],
                "to_rev": m["to_rev"],
                "type": m["type"],
                "diff_url": _iddiff_page_url(draft_name, m["from_rev"], m["to_rev"]),
            }
        )

    ordered_revs = sorted(nodes.keys(), key=_rev_key)
    node_list = [{"rev": rev, "text": nodes[rev]} for rev in ordered_revs]

    # Rebuild edges aligned 1:1 with consecutive node pairs -- a matched hop
    # can skip revisions the query didn't match at all (e.g. rephrased away
    # and back), leaving no recorded edge directly between two adjacent
    # nodes. Falling back to a freshly built diff URL for that exact pair
    # means the caller never has to special-case a missing connector.
    edge_by_hop = {(e["from_rev"], e["to_rev"]): e for e in edges}
    display_edges = []
    for from_rev, to_rev in zip(ordered_revs, ordered_revs[1:], strict=False):
        edge = edge_by_hop.get((from_rev, to_rev)) or {
            "from_rev": from_rev,
            "to_rev": to_rev,
            "type": "modified",
            "diff_url": _iddiff_page_url(draft_name, from_rev, to_rev),
        }
        display_edges.append(edge)

    for i, edge in enumerate(display_edges):
        edge["_candidates"] = find_candidates(node_list[i + 1]["text"])

    return {"section": section_matches[0]["section"], "title": title, "nodes": node_list, "edges": display_edges}


def _model_instance_for(viewer_account_id: str | None, internal_tenant_id: str, model_provider: str, model_name: str):
    """The model a Prism call runs on.

    With a viewer_account_id -- every call that starts from the web page --
    it is that account's OWN model and key (get_own_model_instance), or
    OwnModelRequiredError. internal_tenant_id is then ignored entirely:
    a dataset's or the data workspace's credentials are never used on
    someone's behalf.

    Without one, the caller is an operator script run inside the API
    container (eval batteries, CLI), so internal_tenant_id's own model is
    used -- the operator's own key, by someone who already has server access.
    """
    if viewer_account_id:
        from services.agentic_rag_session_service import get_own_model_instance

        return get_own_model_instance(viewer_account_id, model_provider, model_name)

    from core.model_manager import ModelManager
    from graphon.model_runtime.entities.model_entities import ModelType

    return ModelManager.for_tenant(tenant_id=internal_tenant_id).get_model_instance(
        tenant_id=internal_tenant_id, provider=model_provider, model_type=ModelType.LLM, model=model_name
    )


def _resolve_fallback_tenant_id(viewer_account_id: str | None) -> str:
    """Tenant to use when no dataset-derived tenant_id is known (local-source-
    only queries, which is almost all real usage). Prefers the viewing
    account's own tenant; falls back to Tenant.first() only when there's no
    viewer context at all (internal/CLI callers) or the account somehow has
    no tenant join row.

    Was a bare, unordered Tenant.first() unconditionally -- harmless while
    exactly one tenant existed, but silently wrong the moment self-registration
    creates a second one: a different-tenant account's query would use
    whichever tenant's row the query planner happened to return first,
    possibly the wrong tenant's model credentials entirely.
    """
    from extensions.ext_database import db
    from models.account import TenantAccountJoin
    from services.agentic_rag_session_service import get_data_tenant_id

    if viewer_account_id:
        joins = db.session.query(TenantAccountJoin).filter(TenantAccountJoin.account_id == viewer_account_id).all()
        current = next((j for j in joins if j.current), None)
        if current:
            return current.tenant_id
        if joins:
            return joins[0].tenant_id
    return get_data_tenant_id()


def _filter_sections_by_hint(sorted_sections: list[str], section_hint: str | None, emit) -> list[str]:
    """Narrows an already-keyword-matched set of sections down to just the
    one the caller already knows the real decision lives in -- the
    Document viewer already told us which section a clicked paragraph/
    line belongs to, so there's no need to also LLM-judge every OTHER
    section the keyword happens to touch too. Confirmed live this is the
    actual cost: a two-word keyword combination ("ECT", "ECN") touched 62
    sections in one real draft, each needing its own lane-judging LLM
    call -- scoping to the one section the user actually selected text in
    turns that into effectively one.

    Falls back to the full, unscoped set (not an empty result) if the
    hint doesn't match any keyword-touched section at all -- confirmed
    live this is a real, not hypothetical, case (the exact wording a
    user selected doesn't necessarily recur verbatim in that same
    section's own older revisions), and silently showing nothing with no
    explanation would be worse than just ignoring an unhelpful hint.
    """
    if not section_hint:
        return sorted_sections
    hint = section_hint.strip()
    matched = [s for s in sorted_sections if s == hint]
    if matched:
        emit("matched", f"Scoped to §{hint} (the section you selected text in)")
        return matched
    emit(
        "matched",
        f"§{hint} (the section you selected text in) has no match for this phrase in its own "
        f"history -- showing every matching section instead",
    )
    return sorted_sections


def resolve_plain_draft_name(hint: str) -> str:
    """hint -> a real draft name, for callers (trace_paragraph_lineage's
    own route) that only ever fetch revisions live and so don't care
    whether the draft is registered as a Dify dataset or local-only --
    unlike decision_thread()'s own hint resolution, which also needs to
    find an evolution_dataset_id for the registered case. The Document
    viewer's doc_id is already the real draft name for an Internet-Draft
    (no translation needed) or "RFC NNNN" for a published one (needs the
    same live reverse lookup ask()'s own --draft hint resolution uses).
    Raises ValueError if an "RFC NNNN"-shaped hint can't be resolved.
    """
    import re

    from services.ietf_import_service import IetfImportService

    stripped = hint.strip()
    if re.match(r"^rfc\s*\d+$", stripped, re.IGNORECASE):
        resolved = IetfImportService.resolve_draft_name_for_rfc(re.sub(r"\s+", "", stripped))
        if not resolved:
            raise ValueError(f"Couldn't resolve {hint!r} to a draft name via Datatracker.")
        return resolved
    return stripped


def trace_paragraph_lineage(
    draft_name: str,
    section_id: str,
    selected_text: str,
    model_provider: str = _DEFAULT_MODEL_PROVIDER,
    model_name: str = _DEFAULT_MODEL_NAME,
    on_event=None,
    viewer_account_id: str | None = None,
) -> dict:
    """Trace one SPECIFIC paragraph's own lineage backward through every
    revision -- a second way to run Decision history, alongside (not
    replacing) decision_thread()'s keyword search. The Document viewer's
    "Track this decision" already knows exactly which section a clicked
    paragraph/line lives in and the exact text selected; this uses that
    directly instead of extracting a keyword and searching for it, which
    can be too common (confirmed live: "ECT"+"ECN" alone matched 62
    unrelated sections of RFC 3168) or too rare (a keyword pulled from
    the selection might not recur verbatim once wording drifts).

    Walks backward one revision pair at a time, using the same
    paragraph-level SequenceMatcher IetfImportService._prose_diff_blocks
    already uses to build the evolution dataset in the first place (not
    a new or different diffing approach -- the same one, just driven by
    "where does THIS paragraph's opcode land" instead of "list every
    change"). At each step: "equal" means the same text existed in the
    older revision too, so keep walking back with no new node; "replace"
    is a real change point (recorded), and the older wording becomes the
    new anchor to keep walking back with; "insert" (no older counterpart
    for this paragraph at all) means this is as far back as it goes.

    Returns the same {draft_name, rfc_number, query, lanes} shape
    decision_thread()/_local_decision_thread() do, so the frontend's
    existing rendering needs no changes -- `lanes` is always a single
    entry here, since one specific paragraph is inherently already
    scoped to one section's own history.
    """
    import difflib

    from services.ietf_import_service import IetfImportService

    def _emit(stage: str, message: str) -> None:
        if on_event:
            on_event({"stage": stage, "message": message})

    _emit("resolving", f"Tracing the selected text through {draft_name}'s §{section_id} history…")
    sorted_revs, version_texts = IetfImportService._fetch_all_revisions(draft_name)
    parsed = {rev: IetfImportService._parse_sections(version_texts[rev]) for rev in sorted_revs}

    needle = " ".join(selected_text.split())
    latest_rev = sorted_revs[-1]
    latest_title, latest_body = parsed[latest_rev].get(section_id, (None, None))
    if latest_body is None:
        raise ValueError(f"§{section_id} doesn't exist in {draft_name}'s latest revision ({latest_rev}).")
    latest_paras = IetfImportService._split_paragraphs(latest_body)

    def _needle_coverage(a: str, b: str) -> float:
        if not a:
            return 0.0
        matched = sum(block.size for block in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
        return matched / len(a)

    # Fuzzy, not exact-substring: the whole premise of this feature is that
    # wording drifts (that's what the backward walk below traces), so the
    # selected text landing here verbatim is the exception, not the rule --
    # confirmed live the Document viewer can be showing the PUBLISHED RFC's
    # own wording (lightly copy-edited during AUTH48) while this anchor step
    # starts from the latest known DRAFT revision's wording, which differs
    # even when nothing substantive changed. 0.6 needle-coverage (most of
    # the selection's characters findable, in order, in one paragraph) is
    # loose enough to tolerate that drift while still confident it's the
    # right paragraph, not a coincidentally similar one elsewhere.
    anchor_idx, best_score = None, 0.0
    for i, p in enumerate(latest_paras):
        score = _needle_coverage(needle, " ".join(p.split()))
        if score > best_score:
            anchor_idx, best_score = i, score
    if best_score < 0.6:
        anchor_idx = None
    if anchor_idx is None:
        raise ValueError(
            f"Couldn't find the selected text in {draft_name}'s current §{section_id} -- "
            f"the document may have changed since this page loaded."
        )

    anchor_text = latest_paras[anchor_idx]
    section_title = (latest_title or section_id).strip()
    raw_matches: list[dict] = []

    for i in range(len(sorted_revs) - 1, 0, -1):
        old_rev, new_rev = sorted_revs[i - 1], sorted_revs[i]
        _emit("searching", f"Checking rev {old_rev} → {new_rev}…")
        old_title, old_body = parsed[old_rev].get(section_id, (None, None))
        if old_body is None:
            # Section itself didn't exist yet in old_rev -- as far back
            # as this paragraph (and its section) goes.
            raw_matches.append(
                {"from_rev": old_rev, "to_rev": new_rev, "section": section_id, "type": "added",
                 "title": section_title, "before": "", "after": anchor_text}
            )
            break
        _, new_body = parsed[new_rev].get(section_id, (None, ""))
        old_paras = IetfImportService._split_paragraphs(old_body)
        new_paras = IetfImportService._split_paragraphs(new_body or "")
        # Compare on whitespace-normalized text, not the raw paragraphs --
        # confirmed live that a page break landing at a different spot
        # within the SAME paragraph across two revisions (one revision's
        # own pagination vs. the other's) turns one line-wrap newline into
        # _strip_page_breaks's join space, which SequenceMatcher then sees
        # as a real "replace" even though the prose is byte-for-byte
        # identical once whitespace is collapsed. old_paras/new_paras keep
        # their original formatting for display; only the comparison basis
        # is normalized, and since normalization is 1:1 per paragraph (never
        # merges or splits list entries) the opcodes' indices still index
        # correctly into the original lists.
        old_norm = [" ".join(p.split()) for p in old_paras]
        new_norm = [" ".join(p.split()) for p in new_paras]
        matcher = difflib.SequenceMatcher(None, old_norm, new_norm, autojunk=False)

        placed = False
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if not (j1 <= anchor_idx < j2):
                continue
            placed = True
            if tag == "equal":
                anchor_idx = i1 + (anchor_idx - j1)
                anchor_text = old_paras[anchor_idx]
            elif tag == "insert":
                raw_matches.append(
                    {"from_rev": old_rev, "to_rev": new_rev, "section": section_id, "type": "added",
                     "title": section_title, "before": "", "after": anchor_text}
                )
                anchor_idx = None
            else:  # "replace" or "delete" -- a real prior version (maybe several candidates) exists
                old_block = old_paras[i1:i2]
                if old_block:
                    best = max(
                        range(len(old_block)),
                        key=lambda k: difflib.SequenceMatcher(None, old_block[k], anchor_text).ratio(),
                    )
                    before_text, anchor_idx = old_block[best], i1 + best
                else:
                    before_text, anchor_idx = "", None
                raw_matches.append(
                    {"from_rev": old_rev, "to_rev": new_rev, "section": section_id,
                     "type": "modified" if before_text else "added",
                     "title": section_title, "before": before_text, "after": anchor_text}
                )
                if before_text:
                    anchor_text = before_text
            break
        if not placed or anchor_idx is None:
            break

    raw_matches.reverse()  # walked backward; present oldest-to-newest

    if not raw_matches:
        # Walked all the way back to the earliest revision without ever
        # finding a "replace"/"insert" opcode -- the text genuinely never
        # changed. _build_evolution_lane assumes at least one real change
        # record (confirmed live: crashes on an empty list), and there's
        # nothing to LLM-judge discussion for either when there's no edge
        # at all, so this returns a plain single, edge-less node directly
        # instead of forcing the normal change-lane machinery onto a
        # "nothing changed" result.
        _emit("matched", "This text has been unchanged since the earliest available revision")
        lane = {
            "section": section_id,
            "title": section_title,
            "nodes": [{"rev": sorted_revs[0], "text": anchor_text}],
            "edges": [],
        }
    else:
        _emit("matched", f"Traced {len(raw_matches)} real change(s) to this paragraph across its history")
        # _find_local_discussion_candidates searches a draft's own WG mail
        # index directly by draft_name regardless of whether that draft
        # also has a registered Dify evolution dataset (that distinction
        # only matters for where the draft's OWN text comes from, not for
        # finding mailing-list discussion of a given passage) -- no need
        # to branch on registered-vs-local here the way the keyword-
        # search path does.
        lane = _build_evolution_lane(
            raw_matches, draft_name, lambda t: _find_local_discussion_candidates(draft_name, t)
        )
        model_instance = _model_instance_for(
            viewer_account_id, _resolve_fallback_tenant_id(viewer_account_id), model_provider, model_name
        )
        _judge_lane_discussion(lane, _resolve_discussion_links_local, model_instance, on_event=on_event)
        for edge in lane["edges"]:
            edge.pop("_candidates", None)
            edge.setdefault("has_discussion", False)
            edge.setdefault("discussion", None)
            edge.setdefault("discussion_links", [])

    rfc_number = IetfImportService.resolve_rfc_number_for_draft(draft_name)
    _emit("thinking", "Thinking of a few questions this passage itself raises…")
    suggested_questions = _suggest_passage_questions(
        selected_text,
        section_id,
        section_title,
        draft_name,
        rfc_number,
        _model_instance_for(
            viewer_account_id, _resolve_fallback_tenant_id(viewer_account_id), model_provider, model_name
        ),
    )

    return {
        "draft_name": draft_name,
        "rfc_number": rfc_number,
        "query": selected_text[:120],
        "suggested_questions": suggested_questions,
        "lanes": [lane],
    }


def _local_decision_thread(
    draft_name: str,
    query: str | list[str],
    model_provider: str = _DEFAULT_MODEL_PROVIDER,
    model_name: str = _DEFAULT_MODEL_NAME,
    on_event=None,
    viewer_account_id: str | None = None,
    section_hint: str | None = None,
) -> dict:
    """Local-source equivalent of decision_thread() -- same per-revision,
    per-section timeline, same return shape ({draft_name, rfc_number, query,
    lanes}), computed live instead of read from a real Dify dataset's
    precomputed DocumentSegment rows (which a local source never has --
    decision_thread()'s own docstring covers why it can't just read those).

    Reuses ietf_import_service.py's own section-diffing pipeline --
    _fetch_all_revisions, _parse_sections, _section_line_spans,
    _diff_version_pair -- directly: the exact same code a real dataset
    import runs once at import time and persists, just run here live
    on demand instead. Confirmed cheap enough to do that way: a typical
    draft has a handful to ~20 revisions, nothing like the ~300-local-source
    cost _list_available_corpora's own include_local_source_lines flag
    exists to avoid -- this is a per-DRAFT cost, not a per-DEPLOYMENT one.
    """
    from services.ietf_import_service import IetfImportService

    def _emit(stage: str, message: str) -> None:
        if on_event:
            on_event({"stage": stage, "message": message})

    needles, display_query = _normalize_needles(query)

    _emit("resolving", f"{draft_name} is a local-only source -- computing its revision diffs live…")
    sorted_revs, version_texts = IetfImportService._fetch_all_revisions(draft_name)
    parsed = {rev: IetfImportService._parse_sections(version_texts[rev]) for rev in sorted_revs}
    spans = {rev: IetfImportService._section_line_spans(version_texts[rev]) for rev in sorted_revs}

    _emit("searching", f"Diffing {len(sorted_revs)} revisions for {display_query!r}…")
    all_changes: list[dict] = []
    for from_rev, to_rev in zip(sorted_revs, sorted_revs[1:]):
        all_changes.extend(
            IetfImportService._diff_version_pair(
                parsed[from_rev],
                parsed[to_rev],
                from_rev,
                to_rev,
                draft_name,
                old_spans=spans[from_rev],
                new_spans=spans[to_rev],
            )
        )

    # Same header+body string shape generate_draft_evolution writes into a
    # real DocumentSegment's content, so the exact same parsing regexes
    # decision_thread() uses on that content work unchanged here.
    raw_matches = []
    for change in all_changes:
        content = change.get("content", "")
        if not content or not all(n in content.lower() for n in needles):
            continue
        match = _EVOLUTION_ENTRY_RE.match(content)
        if not match:
            continue
        _draft, from_rev, to_rev, section, change_type, title = match.groups()
        before_text, after_text = _parse_evolution_body(content[match.end() :])
        raw_matches.append(
            {
                "from_rev": from_rev,
                "to_rev": to_rev,
                "section": section,
                "type": change_type,
                "title": (title or "").strip(),
                "before": before_text,
                "after": after_text,
            }
        )
    raw_matches.sort(key=lambda m: _rev_key(m["from_rev"]))

    by_section: dict[str, list[dict]] = {}
    for m in raw_matches:
        by_section.setdefault(m["section"], []).append(m)
    sorted_sections = sorted(by_section, key=_section_sort_key)
    _emit("matched", f"Found {len(raw_matches)} matching change(s) across {len(sorted_sections)} section(s)")
    sorted_sections = _filter_sections_by_hint(sorted_sections, section_hint, _emit)

    lanes = []
    for section in sorted_sections:
        _emit("building", f"Building §{section} timeline…")
        lanes.append(
            _build_evolution_lane(
                by_section[section], draft_name, lambda t: _find_local_discussion_candidates(draft_name, t)
            )
        )

    model_instance = _model_instance_for(
        viewer_account_id, _resolve_fallback_tenant_id(viewer_account_id), model_provider, model_name
    )
    for lane in lanes:
        _judge_lane_discussion(lane, _resolve_discussion_links_local, model_instance, on_event=on_event)
    for lane in lanes:
        for edge in lane["edges"]:
            edge.pop("_candidates", None)
            edge.setdefault("has_discussion", False)
            edge.setdefault("discussion", None)
            edge.setdefault("discussion_links", [])

    return {
        "draft_name": draft_name,
        "rfc_number": IetfImportService.resolve_rfc_number_for_draft(draft_name),
        "query": display_query,
        "lanes": lanes,
    }


def decision_thread(
    draft_hint: str | None,
    query: str | list[str],
    model_provider: str = _DEFAULT_MODEL_PROVIDER,
    model_name: str = _DEFAULT_MODEL_NAME,
    on_event=None,
    viewer_account_id: str | None = None,
    section_hint: str | None = None,
) -> dict:
    """Trace one specific decision's actual text across every revision where
    it changed, compressing over every revision where it didn't -- unlike
    a full-corpus change graph, this is a per-version, paragraph-level view
    of a single parameter/decision's history (e.g. "how did INIT_CWND's
    value change over time", not "what changed in every section").

    section_hint, when given, narrows the keyword-matched sections down to
    just this one before any lane gets LLM-judged -- see
    _filter_sections_by_hint's own docstring for why (a broad keyword can
    legitimately touch dozens of sections; the Document viewer already
    knows which one the user actually selected text in).

    Matches every evolution-dataset segment whose header+body contains
    *query* (case-insensitive substring), across the WHOLE draft history --
    not just one from/to hop -- then chains each match's before/after text
    into per-revision nodes. Paragraph-split duplicates of the same logical
    change (same from_rev/to_rev pair -- see _split_modified_paragraphs in
    ietf_import_service.py) are collapsed to the first match, same spirit as
    evolution_timeline()'s per-edge dedup.

    *query* may also be a list of keywords instead of one phrase (see
    _normalize_needles) -- a segment then has to contain EVERY keyword
    (AND, not OR) to match. This is what the automatic post-answer
    tracking uses: a question like "Why is the backoff with ECN similar
    to loss?" extracts two keywords (ECN, backoff), and requiring both
    together pins down the specific decision far more precisely than
    either term alone would.

    draft_hint may be empty/None -- unlike ask(), which can lean on the
    model's own reasoning to disambiguate an unspecified draft from the
    question's wording, decision_thread() has no LLM step for draft
    selection, so "which draft" is resolved deterministically instead: every
    known draft is content-searched for the query, and the hint auto-
    resolves only when exactly one draft has any match. Raises ValueError
    if a given hint doesn't resolve to exactly one known draft, if no draft
    matches when none was given, or if more than one does (silently picking
    one would risk showing the wrong draft's history, which is worse than
    asking to be specific).

    on_event: optional callback invoked with {"stage": ..., "message": ...}
    at each major step -- for a caller (serve_ui.py's SSE route) that wants
    to stream live progress rather than block silently until the whole,
    potentially multi-lane, multi-LLM-call result is ready. None (the
    default) skips this entirely.
    """
    from extensions.ext_database import db
    from models.dataset import Dataset, DocumentSegment

    needles, display_query = _normalize_needles(query)

    def _emit(stage: str, message: str) -> None:
        if on_event:
            on_event({"stage": stage, "message": message})

    # _list_available_corpora() only covers drafts registered as a real Dify
    # dataset (an evolution_dataset_id to query DocumentSegment rows from) --
    # a locally-downloaded-only source (see IetfImportService.
    # register_local_source, and the Sources page's own "Local library" vs
    # "Dify dataset" distinction) has no such table, so it can never resolve
    # here no matter how the hint is spelled. Both ValueErrors below say so
    # explicitly rather than just naming the query/hint, since "no known
    # draft" reads as a bug report otherwise -- confirmed live this is
    # genuinely confusing without the reason spelled out.
    # include_local_source_lines=False: this function's own docstring above
    # says local sources can never resolve here anyway (no evolution_dataset_id
    # to query), and only `catalog` is read below -- same discarded-text waste
    # as every other _list_available_corpora call site in this file.
    _, catalog = _list_available_corpora(viewer_account_id, include_local_source_lines=False)
    if draft_hint and draft_hint.strip():
        _emit("resolving", f"Resolving draft {draft_hint!r}…")
        resolved = _resolve_draft_hint(draft_hint, catalog)
        if not resolved:
            # Confirmed live: the Draft picker's own (correct) local-source
            # entries hit this exact ValueError the instant anyone actually
            # picked one and clicked Track phrase, for every single local
            # source in the deployment -- the real fix is a working local
            # path, not a better error message. See _local_decision_thread's
            # own docstring for why it's a real alternative, not a stub.
            from services.ietf_import_service import IetfImportService

            local_names = IetfImportService.list_local_source_names(viewer_account_id)
            needle = draft_hint.strip().lower()
            local_match = next((name for name in local_names if name.lower() == needle), None)
            # A bare "RFC 3168"-style hint never equals a draft name
            # directly (local sources are tracked by draft name) --
            # confirmed live this hit the exact same bug ask()'s own
            # --draft hint resolution had: the Document viewer's "Track
            # this decision" sends the doc_id it already has, which for
            # an RFC is "RFC NNNN", not its draft name, even though the
            # underlying local source (and its shared flag) is tracked
            # under the draft name and genuinely exists. Same fix: try
            # resolving it as an RFC number via the live reverse lookup
            # before giving up on it.
            if local_match is None and re.match(r"^rfc\s*\d+$", needle):
                resolved_name = IetfImportService.resolve_draft_name_for_rfc(re.sub(r"\s+", "", needle))
                if resolved_name:
                    local_match = next((name for name in local_names if name.lower() == resolved_name.lower()), None)
            if local_match:
                return _local_decision_thread(
                    local_match,
                    query,
                    model_provider=model_provider,
                    model_name=model_name,
                    on_event=on_event,
                    viewer_account_id=viewer_account_id,
                    section_hint=section_hint,
                )
            known = ", ".join(entry["draft_name"] for entry in catalog) or "(none registered)"
            raise ValueError(
                f"{draft_hint!r} did not match exactly one draft registered as a Dify dataset, and no local "
                f"source has that exact name either. Registered drafts: {known}"
            )
    else:
        _emit("resolving", f"No draft given -- searching every known draft for {display_query!r}…")
        matching_drafts = _drafts_with_matches(query, catalog)
        if not matching_drafts:
            known = ", ".join(entry["draft_name"] for entry in catalog) or "(none registered)"
            raise ValueError(
                f"No draft registered as a Dify dataset has any revision mentioning {display_query!r}. "
                f"Track a Decision only searches drafts imported that way, not locally-downloaded-only "
                f"sources -- see the Sources page for which is which. Registered drafts: {known}"
            )
        if len(matching_drafts) > 1:
            raise ValueError(
                f"{display_query!r} matches more than one draft ({', '.join(matching_drafts)}) -- "
                f"pick one specific draft."
            )
        resolved = next(entry for entry in catalog if entry["draft_name"] == matching_drafts[0])
        _emit("resolving", f"Auto-resolved to {resolved['draft_name']} (only draft mentioning {display_query!r})")

    draft_name = resolved["draft_name"]
    _emit("searching", f"Searching evolution dataset for {display_query!r}…")
    segments = (
        db.session.query(DocumentSegment)
        .filter_by(dataset_id=resolved["evolution_dataset_id"])
        .order_by(DocumentSegment.position)
        .all()
    )
    mailarchive_dataset = None
    if resolved.get("mailarchive_dataset_id"):
        mailarchive_dataset = db.session.query(Dataset).filter_by(id=resolved["mailarchive_dataset_id"]).first()

    raw_matches = []
    for segment in segments:
        if not segment.content or not all(n in segment.content.lower() for n in needles):
            continue
        match = _EVOLUTION_ENTRY_RE.match(segment.content)
        if not match:
            continue
        _draft, from_rev, to_rev, section, change_type, title = match.groups()
        before_text, after_text = _parse_evolution_body(segment.content[match.end() :])
        raw_matches.append(
            {
                "from_rev": from_rev,
                "to_rev": to_rev,
                "section": section,
                "type": change_type,
                "title": (title or "").strip(),
                "before": before_text,
                "after": after_text,
            }
        )
    raw_matches.sort(key=lambda m: _rev_key(m["from_rev"]))

    # A bare keyword can genuinely span unrelated places -- a value-setting
    # sentence, a pseudocode listing, a requirements discussion -- each in a
    # different section. Merging all of it into one flat sequence would jump
    # between unrelated stories, so each section becomes its own
    # independently-tracked lane instead. Not renumbering-aware (a section
    # that changes number mid-history splits into two lanes) -- this
    # codebase has no tool to resolve true cross-revision section identity
    # either (_compute_section_lineage in ietf_import_service.py only
    # aggregates by exact section-id string too), so this isn't introducing
    # a new inconsistency.
    by_section: dict[str, list[dict]] = {}
    for m in raw_matches:
        by_section.setdefault(m["section"], []).append(m)
    sorted_sections = sorted(by_section, key=_section_sort_key)
    _emit(
        "matched",
        f"Found {len(raw_matches)} matching change(s) across {len(sorted_sections)} section(s)",
    )
    sorted_sections = _filter_sections_by_hint(sorted_sections, section_hint, _emit)
    lanes = []
    for section in sorted_sections:
        _emit("building", f"Building §{section} timeline…")
        lanes.append(
            _build_evolution_lane(
                by_section[section], draft_name, lambda t: _find_discussion_candidates(mailarchive_dataset, t)
            )
        )

    if mailarchive_dataset:
        model_instance = _model_instance_for(
            viewer_account_id, mailarchive_dataset.tenant_id, model_provider, model_name
        )
        for lane in lanes:
            _judge_lane_discussion(
                lane,
                lambda winner: _resolve_discussion_links(mailarchive_dataset, winner),
                model_instance,
                on_event=on_event,
            )
    for lane in lanes:
        for edge in lane["edges"]:
            edge.pop("_candidates", None)
            edge.setdefault("has_discussion", False)
            edge.setdefault("discussion", None)
            edge.setdefault("discussion_links", [])

    return {
        "draft_name": draft_name,
        "rfc_number": resolved.get("rfc_number"),
        "query": display_query,
        "lanes": lanes,
    }


def _retrieve(dataset, query: str, top_k: int) -> list[str]:
    return [doc.page_content for doc in _retrieve_documents(dataset, query, top_k)]


def _retrieve_documents(dataset, query: str, top_k: int) -> list:
    """Same dispatch _retrieve does, but keeps each hit's full Document
    (page_content + metadata) instead of discarding metadata -- callers that
    need to trace a hit back to its source segment/document (e.g. resolving
    a discussion candidate's real archive URL) need doc.metadata["document_id"]
    and ["doc_id"], which the flattened string list can't carry.
    """
    from core.rag.datasource.retrieval_service import RetrievalService
    from core.rag.index_processor.constant.index_type import IndexTechniqueType
    from core.rag.retrieval.retrieval_methods import RetrievalMethod

    if dataset.indexing_technique == IndexTechniqueType.ECONOMY:
        return RetrievalService.retrieve(
            retrieval_method=RetrievalMethod.KEYWORD_SEARCH,
            dataset_id=dataset.id,
            query=query,
            top_k=top_k,
        )
    retrieval_model = dataset.retrieval_model or {}
    return RetrievalService.retrieve(
        retrieval_method=retrieval_model.get("search_method", RetrievalMethod.SEMANTIC_SEARCH.value),
        dataset_id=dataset.id,
        query=query,
        top_k=top_k,
        score_threshold=(
            retrieval_model.get("score_threshold", 0.0) if retrieval_model.get("score_threshold_enabled") else 0.0
        ),
        reranking_model=(
            retrieval_model.get("reranking_model") if retrieval_model.get("reranking_enable") else None
        ),
        reranking_mode=retrieval_model.get("reranking_mode") or "reranking_model",
        weights=retrieval_model.get("weights"),
    )


def _format_hits(hits: list[str], start: int = 1) -> str:
    """start lets a caller keep citation numbers globally unique across
    multiple search calls in the same ask() run (pass len(evidence-so-far)
    + 1) -- defaults to 1 so every existing caller/test is unaffected.
    """
    if not hits:
        return "(no results)"
    return "\n\n".join(f"[{i}] {hit}" for i, hit in enumerate(hits, start=start))


_EVOLUTION_HEADER_RE = re.compile(r"^ietf-evolution draft:(\S+) from:(\S+) to:(\S+)")
_IDDIFF_TOOL_BASE = "https://author-tools.ietf.org/iddiff"


def _iddiff_page_url(draft_name: str, from_rev: str, to_rev: str) -> str:
    """Build a live-diff URL on IETF's own hosted iddiff-as-a-service tool
    (author-tools.ietf.org) -- a real, clickable citation a human reader can
    follow to see the canonical diff themselves, rather than trusting our own
    rendering of it. url1/url2 both being real, adjacent draft revisions
    (guaranteed by how _diff_version_pair iterates) means this URL is always
    valid, no network call needed to build it.
    """
    from urllib.parse import urlencode

    params = {
        "url1": f"{draft_name}-{from_rev}",
        "url2": f"{draft_name}-{to_rev}",
        "difftype": "--html",
    }
    return f"{_IDDIFF_TOOL_BASE}?{urlencode(params)}"


def _format_evolution_hits(hits: list[str], start: int = 1) -> tuple[str, list[tuple[str, str, str, str]]]:
    """Like _format_hits, but appends a cheap, always-available "Live diff"
    citation URL to each hit -- parsed straight from the hit's own
    self-describing header (draft:X from:A to:B), zero extra network calls.
    Give the agent something to cite immediately; cite_iddiff_url (a
    separate, explicit tool) is for when it wants the pricier, more precise
    version that jumps to the exact changed hunk on that page.

    Also returns the raw (header, from_rev, to_rev, url) tuples for every
    hit, in rank order -- ask()'s _finalize_answer uses these to find the
    citation that actually matches what the final answer discusses, rather
    than blindly citing rank [1] (confirmed necessary: a real run cited the
    correct revision pair inline in its own text while the top-ranked
    evolution hit for that query was a *different*, less relevant pair).

    start: see _format_hits -- same global-numbering purpose.
    """
    if not hits:
        return "(no results)", []
    blocks = []
    citations: list[tuple[str, str, str, str]] = []
    for i, hit in enumerate(hits, start=start):
        match = _EVOLUTION_HEADER_RE.match(hit)
        if match:
            draft_name, from_rev, to_rev = match.groups()
            url = _iddiff_page_url(draft_name, from_rev, to_rev)
            header = hit.splitlines()[0]
            citations.append((header, from_rev, to_rev, url))
            blocks.append(f"[{i}] {hit}\nLive diff: {url}")
        else:
            blocks.append(f"[{i}] {hit}")
    return "\n\n".join(blocks), citations


# _strip_page_breaks lives in services.ietf_import_service now (imported
# below) -- it needs to run at _fetch_all_revisions's own fetch layer too
# (trace_paragraph_lineage's paragraph-index diffing silently broke on a
# leaked running-header line otherwise), not just here, so there's one
# implementation both callers share instead of two copies drifting apart.
#
# RFC/draft plaintext is still formatted for the print-paginated era: every
# ~58 lines, the real text is interrupted by a footer line ending "[Page
# N]" (sometimes with an author/category prefix, sometimes bare, sometimes
# a roman numeral for front matter -- confirmed live against RFC 791/793),
# optionally a form-feed character, and then a running header before the
# body continues -- confirmed live this splits a sentence/paragraph in
# half with that boilerplate sitting in between, rendered as if it were
# real content (Document viewer paragraph/line picker made this directly
# visible for the first time, but it was already in every fetch_rfc/
# fetch_draft observation the agent reads too, and in
# IetfImportService._fetch_all_revisions's own fetch layer, which is why
# _strip_page_breaks now lives there and is imported below rather than
# defined twice).


def _http_get_text(url: str) -> str | None:
    """Fetch a URL's text, Redis-cached by URL (see
    ietf_import_service.cached_datatracker_resolution).

    Every caller of this (fetch_rfc, fetch_draft, the two-revision diff
    fetchers, the iddiff anchor lookup) fetches content that's permanently
    immutable once published: an RFC's text, one specific draft revision's
    text, or the rendered diff between two specific fixed revisions --
    confirmed live that leaving this uncached meant a multi-turn research
    run re-downloaded the exact same RFC/draft text from scratch on every
    single turn that looked at a different paragraph of it (the tool's
    `query` param changes per turn to filter a different section, but the
    underlying document fetch was always identical), needlessly slow and
    wasteful for a document that will never change.

    Print-pagination boilerplate (_strip_page_breaks) is removed here, once,
    before caching -- every caller benefits and pays the cleanup cost at
    most once per URL rather than on every read.
    """
    import httpx

    from services.ietf_import_service import _strip_page_breaks, cached_datatracker_resolution

    def _fetch() -> str | None:
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                resp = client.get(url)
                if resp.status_code != 200:
                    return None
                return _strip_page_breaks(resp.text)
        except httpx.HTTPError:
            return None

    return cached_datatracker_resolution(f"ietf_doc_fetch:{url}", _fetch)


def _filter_primary_source_text(text: str, query: str | None, source_label: str, max_chars: int = 6000) -> str:
    """Return either the whole document (capped) or just paragraphs matching *query*."""
    if not query:
        if len(text) > max_chars:
            return (
                f"[{source_label}, showing first {max_chars} of {len(text)} chars -- "
                f"pass a `query` to search for a specific phrase instead]\n\n{text[:max_chars]}"
            )
        return f"[{source_label}, full text]\n\n{text}"

    paragraphs = re.split(r"\n\s*\n", text)
    words = [w for w in re.findall(r"\w+", query.lower()) if w]
    matches = [p.strip() for p in paragraphs if all(w in p.lower() for w in words)]
    if not matches:
        return f"[{source_label}] No paragraph containing all of {query!r}'s words was found in this document."
    joined = "\n\n---\n\n".join(matches)
    if len(joined) > max_chars:
        joined = joined[:max_chars] + "\n\n[truncated]"
    return f"[{source_label}, {len(matches)} paragraph(s) matching {query!r}]\n\n{joined}"


def _fetch_draft_text(draft_name: str, revision: str, query: str | None) -> str:
    revision = revision.strip().zfill(2)
    url = f"{_ARCHIVE_BASE}{draft_name}-{revision}.txt"
    text = _http_get_text(url)
    if text is None:
        return f"Could not fetch {url} -- check the draft name and revision number (e.g. '09')."
    return _filter_primary_source_text(text, query, source_label=f"{draft_name}-{revision}")


def _fetch_rfc_text(rfc_number: str, query: str | None) -> str:
    number = re.sub(r"[^0-9]", "", rfc_number)
    if not number:
        return f"'{rfc_number}' doesn't look like an RFC number."
    url = f"{_RFC_EDITOR_BASE}rfc{number}.txt"
    text = _http_get_text(url)
    if text is None:
        return f"Could not fetch {url} -- check the RFC number."
    return _filter_primary_source_text(text, query, source_label=f"RFC{number}")


def _resolve_latest_draft_revision(draft_name: str) -> str | None:
    """Live lookup of a draft's current revision number ("09") via the same
    Datatracker doc-record endpoint _resolve_wg_for_draft already uses --
    its `rev` field is always the latest, unlike the evolution dataset
    (which only has whichever revisions happened to get indexed). Returns
    None on any lookup failure."""
    import httpx

    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            resp = client.get(f"{_DATATRACKER_BASE}/api/v1/doc/document/{draft_name}/", params={"format": "json"})
            if resp.status_code != 200:
                return None
            return resp.json().get("rev")
    except httpx.HTTPError:
        return None


# Matches a flush-left "5.1.  Connection ID" style heading line -- IETF
# plaintext convention indents body text (3 spaces) but never section
# headings, so requiring no leading whitespace plus the numbered-dot
# prefix is enough to tell a heading from a normal line without a real
# document-structure parser. Two+ spaces before the title (also
# convention) avoids matching a body sentence that happens to start with
# "5.1 was...".
# Headings sit at column 0: "4.2.  OPEN Message Format" (two spaces, modern
# RFCs), or with one space when the number has a dot, as older RFCs write
# them ("3.2.1. Format", RFC 1035; "1.1 Purpose", RFC 2616). A bare number
# with one space is not taken: "28 Aug 1980" (RFC 768) is a date, not section 28.
_SECTION_HEADING_RE = re.compile(
    r"^(\d+(?:\.\d+)*\.?)[ \t]{2,}([A-Z][^\n]{0,78})[ \t]*$|^(\d+\.(?:\d+\.?)*)[ \t]([A-Z][^\n]{0,78})[ \t]*$",
    re.MULTILINE,
)


def _segment_document_text(text: str) -> list[dict]:
    """Split raw RFC/draft plaintext into {number, title, text} sections on
    its own numbered headings. Falls back to one whole-document section (no
    number/title) if nothing matches -- an unusual format, not an error --
    rather than returning nothing for a real document.

    Full section text, uncapped -- the Document viewer used to cap each
    section at 4000 chars server-side (dropping the rest entirely, with no
    way to see it), but the whole document is already fetched in one piece
    (and, since _http_get_text's own Redis cache, free to re-send); display-
    length truncation with a click-to-expand "..." belongs client-side
    against this same already-fetched text, not as a hard server-side cut.
    """
    matches = list(_SECTION_HEADING_RE.finditer(text))
    if not matches:
        return [{"number": "", "title": "Full text", "text": text}]

    sections: list[dict] = []
    for i, m in enumerate(matches):
        body_start = m.end()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[body_start:body_end].strip()
        if not body:
            continue
        sections.append(
            {
                "number": (m.group(1) or m.group(3)).rstrip("."),
                "title": (m.group(2) or m.group(4)).strip(),
                "text": body,
            }
        )
    if sections:
        return sections
    return [{"number": "", "title": "Full text", "text": text}]


def resolve_document_text(hint: str) -> dict | None:
    """The Documents page's one real lookup: given an RFC number, a draft
    name, or a WG/topic hint, resolve it to a real document (reusing the
    same catalog + _resolve_draft_hint every other draft-hint resolution
    in this file already uses) and return its full text, segmented into
    navigable sections. Returns None if the hint can't be resolved to
    anything, or the resolved document's text can't be fetched.
    """
    bare_rfc = re.sub(r"^rfc\s*", "", hint.strip(), flags=re.IGNORECASE)
    if bare_rfc.isdigit():
        text = _http_get_text(f"{_RFC_EDITOR_BASE}rfc{bare_rfc}.txt")
        if text is None:
            return None
        return {
            "doc_id": f"RFC {bare_rfc}",
            "title": f"RFC {bare_rfc}",
            "sections": _segment_document_text(text),
        }

    # include_local_source_lines=False: only `catalog` is read below -- same
    # discarded-text waste as every other _list_available_corpora call site.
    _, catalog = _list_available_corpora(include_local_source_lines=False)
    entry = _resolve_draft_hint(hint, catalog)
    if entry is None:
        return None
    draft_name = entry["draft_name"]
    revision = _resolve_latest_draft_revision(draft_name)
    if revision is None:
        return None
    text = _http_get_text(f"{_ARCHIVE_BASE}{draft_name}-{revision}.txt")
    if text is None:
        return None
    return {
        "doc_id": draft_name,
        "title": f"{draft_name} (rev {revision})" + (f", RFC {entry['rfc_number']}" if entry.get("rfc_number") else ""),
        "sections": _segment_document_text(text),
    }


# Where the Sources tab's "Add sources" downloads land (services/ietf_import_service.py
# download_wg_resource_to_local) -- searched here as plain local files, not a Dify
# dataset, since these are occasional cross-checks, not a corpus worth indexing.
_RESOURCES_DIR = Path("/app/api/storage/ietf-downloads/resources")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _search_wg_minutes(wg: str, query: str, max_results: int = 5) -> str:
    """Search this WG's already-downloaded meeting minutes for a phrase --
    local file search only, never a live fetch or a new download. Downloads
    are strictly user-triggered (the Sources tab's own "Download" button,
    never this agent -- see that tab's design), so a WG with nothing
    downloaded yet is told so plainly rather than the tool fetching
    anything itself.
    """
    files = sorted(_RESOURCES_DIR.glob(f"minutes-*-{wg}.*")) if _RESOURCES_DIR.exists() else []
    if not files:
        return (
            f"No minutes downloaded locally for WG '{wg}' yet -- the mail archive alone may not have this "
            "discussion. Suggest the user download minutes from the Sources tab if they want it checked."
        )

    terms = [t.lower() for t in query.split() if t]
    matches: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if path.suffix == ".html":
            text = _HTML_TAG_RE.sub(" ", text)
        lowered = text.lower()
        if terms and not all(term in lowered for term in terms):
            continue
        idx = lowered.find(terms[0]) if terms else 0
        start, end = max(0, idx - 200), min(len(text), idx + 400)
        snippet = " ".join(text[start:end].split())
        matches.append(f"{path.stem}: ...{snippet}...")
        if len(matches) >= max_results:
            break

    if not matches:
        return f"Searched {len(files)} downloaded minutes for WG '{wg}' -- no match for {query!r}."
    return "\n\n".join(matches)


def _get_rfc_relations(rfc_number: str) -> str:
    """Format IetfImportService.get_rfc_relations() for the model -- which
    RFCs this one obsoletes/is obsoleted by and updates/is updated by, so a
    decision that looks unexplained in this RFC's own history can be
    checked against the family it actually belongs to (e.g. a later RFC
    fixing or superseding a specific part of an earlier one).
    """
    from services.ietf_import_service import IetfImportService

    data = IetfImportService.get_rfc_relations(rfc_number)
    if data.get("error"):
        return f"Could not look up relations for {rfc_number}: {data['error']}"

    lines = [f"Relations for {data['rfc']}:"]
    if data["obsoletes"]:
        lines.append(f"  Obsoletes: {', '.join(data['obsoletes'])}")
    if data["obsoleted_by"]:
        lines.append(f"  Obsoleted by: {', '.join(data['obsoleted_by'])}")
    if data["updates"]:
        lines.append(f"  Updates: {', '.join(data['updates'])}")
    if data["updated_by"]:
        lines.append(f"  Updated by: {', '.join(data['updated_by'])}")
    if len(lines) == 1:
        lines.append("  No obsoletes/updates relations found -- this RFC stands alone in that graph.")
    return "\n".join(lines)


def _find_related_rfc_family(rfc_number: str) -> str:
    """Format IetfImportService.find_related_rfc_family() for the model --
    the topically-related RFCs found via citation + keyword overlap, for
    topics (DNSSEC is the motivating example) that are explained across a
    cluster of RFCs with no obsoletes/updates relation tying them together
    at all. A heuristic, not a guarantee -- an empty family means the
    heuristic didn't find one, not that no related RFCs exist.
    """
    from services.ietf_import_service import IetfImportService

    data = IetfImportService.find_related_rfc_family(rfc_number)
    if data.get("error"):
        return f"Could not look up the RFC family for {rfc_number}: {data['error']}"

    if not data["family"]:
        keyword_note = f" (topic keyword tried: {data['topic_keyword']!r})" if data.get("topic_keyword") else ""
        return (
            f"No related-RFC family found for {data['rfc']}{keyword_note} -- "
            "this heuristic found nothing, not proof nothing exists."
        )

    lines = [f"RFCs related to {data['rfc']} (topic keyword: {data['topic_keyword']!r}):"]
    for entry in data["family"]:
        arrow = "cites" if entry.get("direction") == "cites" else "cited by"
        level = entry["std_level"].upper() if entry["std_level"] else "?"
        lines.append(f"  [{arrow}] {entry['rfc']} ({level}): {entry['title']}")
    return "\n".join(lines)


def _search_rfc_corpus_bm25(query: str, scope: str, top_k: int) -> str:
    """Format RfcCorpusIndexService.search_bm25() for the model -- a
    whole-corpus lexical search, unlike find_related_rfc_family which only
    considers RFCs already linked to one specific RFC by citation. Useful
    both for "find an RFC by topic" when there's no starting RFC yet, and
    as a cross-check when the citation-based family heuristic comes up
    empty (e.g. an RFC whose own keyword is a narrow acronym that related
    RFCs' titles don't repeat -- BM25 over the full title+abstract text
    can still surface them on shared vocabulary elsewhere in the text).
    """
    from services.rfc_corpus_index_service import RfcCorpusIndexService

    data = RfcCorpusIndexService.search_bm25(query, scope=scope, top_k=top_k)
    if data.get("error"):
        return f"BM25 search failed: {data['error']}"
    if not data["results"]:
        return f"No RFCs matched {query!r} via BM25 (scope={scope})."
    lines = [f"Top BM25 matches for {query!r} (scope={scope}):"]
    for r in data["results"]:
        lines.append(f"  {r['rfc']} (score {r['score']}): {r['title']}")
    return "\n".join(lines)


def _find_similar_rfcs_by_meaning(query: str, top_k: int) -> str:
    """Format RfcCorpusIndexService.search_semantic() for the model --
    embedding-based similarity over title+abstract, which catches RFCs
    using different terminology for the same idea (an RFC's own internal
    acronym vs. the descriptive phrase other RFCs use in their titles)
    that neither exact-keyword matching nor BM25's term overlap would.
    """
    from services.rfc_corpus_index_service import RfcCorpusIndexService

    data = RfcCorpusIndexService.search_semantic(query, top_k=top_k)
    if data.get("error"):
        return f"Semantic search failed: {data['error']}"
    if not data["results"]:
        return f"No RFCs found for {query!r}."
    lines = [f"RFCs semantically closest to {query!r}:"]
    for r in data["results"]:
        lines.append(f"  {r['rfc']} (similarity {r['similarity']}): {r['title']}")
    return "\n".join(lines)


def _search_local_source(
    draft_name: str,
    query: str,
    top_k: int,
    start: int = 1,
    wg_cache: dict[str, str | None] | None = None,
    scope: str = "both",
) -> tuple[str, list[dict]]:
    """Format LocalSourceIndexService.search() for the model -- BM25 over
    one locally-tracked source's own downloaded content (draft/RFC text,
    its WG's threaded mail, or both; see services/local_source_index_service.py
    and its own `scope` param). This is the ONLY way this agent can search
    a Sources-tab-added draft that isn't a real Dify dataset --
    search_ietf_evolution_dataset and search_ietf_mailarchive_dataset only
    work for drafts with an actual dataset_id, which a local source never
    has.

    scope ("content", "mail", or "both") is set by the caller based on
    which of the two tools -- search_local_drafts_rfc or
    search_local_mailarchive -- was actually called; "both" only remains
    for any other/future caller that genuinely wants one merged ranking,
    not either live tool any more (splitting them was deliberate: see
    LOCAL_DRAFT_SEARCH_TOOL_NAME/LOCAL_MAIL_SEARCH_TOOL_NAME's own
    comment).

    Accepts an RFC number too, resolved the same way add_local_source does
    -- confirmed live that a model which had just pulled a source by RFC
    number turned around and searched for it by that same RFC number
    rather than its draft name (both refer to the same thing to a human,
    and there's no reason the model should have to track which form this
    one tool happens to require).

    Returns (formatted_text, structured_hits) -- the second element mirrors
    numbered_evidence's {"text", "kind"} shape (see the evolution/
    mailarchive branch in ask()) and uses the same global `start` numbering
    convention via _format_hits, so a caller can extend its own
    numbered_evidence list. Confirmed live: every one of 16 real Panorama
    runs through this tool found real mail_thread hits (e.g. a 1996 Tony
    Bates message, a 2004 Yakov Rekhter thread) that never reached the
    session's persisted evidence/claim_labels because this function used to
    just return a plain string nobody collected -- the UI's journey/
    evidence map looked email-free even though the search itself worked.

    wg_cache: optional {draft_name: wg} memo so repeat calls for the same
    draft within one ask() run don't each pay resolve_wg_for_draft's own
    two live Datatracker round trips (confirmed live: this tool alone gets
    called 8-32 times per question, usually for the same 1-3 drafts) --
    that function stays deliberately uncached itself (see its own
    docstring), this is just this one hot caller memoizing its own calls.
    """
    from services.ietf_import_service import IetfImportService
    from services.local_source_index_service import LocalSourceIndexService

    rfc_match = _RFC_IDENTIFIER_RE.match(draft_name.strip())
    if rfc_match:
        resolved = IetfImportService.resolve_draft_name_for_rfc(rfc_match.group(1))
        if resolved:
            draft_name = resolved

    if wg_cache is not None and draft_name in wg_cache:
        wg = wg_cache[draft_name]
    else:
        wg = IetfImportService.resolve_wg_for_draft(draft_name)
        if wg_cache is not None:
            wg_cache[draft_name] = wg

    data = LocalSourceIndexService.search(draft_name, query, top_k=top_k, wg=wg, scope=scope)
    if data.get("error"):
        return f"Local search failed for {draft_name!r}: {data['error']}", []
    if not data["results"]:
        no_match_scope = {"content": " drafts/RFC text", "mail": "'s WG mail archive"}.get(scope, "")
        return f"No local matches for {query!r} in {draft_name!r}{no_match_scope}.", []
    # Tag each hit with its real kind regardless of scope -- harmless and
    # still useful when scope="both" (any other/future caller), and a
    # cheap double-check for the normal case too (both live tools now
    # request a single scope, so every hit's kind should already match
    # it). The header names which tool/corpus actually ran, not just the
    # draft -- confirmed live this used to read as drafts/RFC-only search
    # in the Research-activity trace even on questions whose real answer
    # came entirely from mail, because nothing in the visible text said
    # otherwise.
    _KIND_LABELS = {"draft": "draft", "rfc": "RFC", "mail_thread": "email"}
    hit_texts = [
        f"[{_KIND_LABELS.get(r['kind'], r['kind'])}] {r['id']} (score {r['score']}): {r['snippet']}"
        for r in data["results"]
    ]
    scope_label = {"content": "drafts/RFC text", "mail": "WG mail archive (rationale/discussion)"}.get(
        scope, "drafts/RFC + mail together"
    )
    observation = (
        f"Top local BM25 matches for {query!r} in {draft_name!r} (searched {scope_label}):\n"
        + _format_hits(hit_texts, start=start)
    )
    numbered = [{"text": h, "kind": r["kind"]} for h, r in zip(hit_texts, data["results"], strict=True)]
    return observation, numbered


_RFC_IDENTIFIER_RE = re.compile(r"^(?:rfc)?\s*(\d+)$", re.IGNORECASE)


def _add_local_source(identifier: str, owner_account_id: str | None = None) -> str:
    """The one tool in this agent with a real side effect: given an RFC
    number or a draft name, actually pull it -- register it as a tracked
    local source, download every revision + its RFC + its WG's mail (raw
    and threaded, see IetfImportService.sync_local_source), then build a
    BM25 index over all of it (LocalSourceIndexService.build_index) so
    search_local_drafts_rfc/search_local_mailarchive can use it immediately
    in the same conversation.
    This is genuinely not free (real network fetches, real disk writes,
    real time -- seconds to roughly a minute depending on the WG's mail
    volume), which is why every call is announced as a progress step, not
    silently absorbed into "thinking".

    owner_account_id: the asking account, forwarded to
    IetfImportService.sync_local_source so a source the agent pulls mid-
    conversation is owned by whoever asked the question, private by
    default like any other pull.

    Accepts an RFC number (resolved to its draft name via
    IetfImportService.resolve_draft_name_for_rfc -- the reverse of the
    forward draft->RFC lookup used elsewhere) or a draft name directly,
    since find_related_rfc_family/search_rfc_corpus_bm25/get_rfc_relations
    all surface RFC numbers, not draft names, and this project's whole
    local-source machinery is keyed by draft name.
    """
    from services.ietf_import_service import IetfImportService
    from services.local_source_index_service import LocalSourceIndexService

    identifier = identifier.strip()
    rfc_match = _RFC_IDENTIFIER_RE.match(identifier)
    if rfc_match:
        draft_name = IetfImportService.resolve_draft_name_for_rfc(rfc_match.group(1))
        if not draft_name:
            return (
                f"Could not resolve RFC{rfc_match.group(1)} to a draft name -- it may never have "
                "been a separate Internet-Draft, or Datatracker's page layout didn't match. Try "
                "passing the draft name directly if you know it."
            )
    else:
        draft_name = identifier

    result = IetfImportService.sync_local_source(draft_name, owner_account_id=owner_account_id)
    if result.get("error"):
        return f"Could not sync {draft_name!r}: {result['error']}"

    revisions = result.get("revisions", [])
    ok_revs = sum(1 for r in revisions if r.get("ok"))
    rfc_number = result.get("rfc_number")
    rfc_info = result.get("rfc") or {}
    wg = result.get("wg")
    mail_info = result.get("mail") or {}

    summary = [f"Pulled {draft_name}: {ok_revs}/{len(revisions)} revisions"]
    if rfc_number:
        summary.append(f"RFC {rfc_number} {'ok' if rfc_info.get('ok') else 'failed: ' + str(rfc_info.get('error'))}")
    else:
        summary.append("not yet published as an RFC")
    if wg:
        if mail_info.get("ok"):
            years = mail_info.get("years", [])
            total_emails = sum(y.get("total_emails", 0) for y in years)
            summary.append(f"WG {wg} mail: {total_emails} messages across {len(years)} years, threaded")
        else:
            summary.append(f"WG {wg} mail sync failed: {mail_info.get('error')}")
    else:
        summary.append("no WG resolved -- mail unavailable")

    index_result = LocalSourceIndexService.build_index(draft_name, wg, rfc_number)
    if index_result.get("error"):
        summary.append(f"indexing failed: {index_result['error']}")
    else:
        by_kind = ", ".join(f"{n} {k}" for k, n in index_result.get("by_kind", {}).items())
        summary.append(f"indexed {index_result.get('total_documents', 0)} documents ({by_kind})")
        summary.append(
            f"-- now searchable via search_local_drafts_rfc/search_local_mailarchive(draft_name={draft_name!r}, ...)"
        )

    return "; ".join(summary)


def _get_iesg_ballot_comments(draft_name: str, query: str | None = None) -> str:
    """Format IetfImportService.get_iesg_ballot_comments() for the model --
    IESG DISCUSS/comment text from standards-track review, a real venue for
    decision debate separate from the mailing list and meeting minutes (an
    AD raising a specific technical objection, tied to the exact revision
    it applied to). Optionally filtered to entries mentioning a phrase, the
    same way fetch_ietf_draft_text/fetch_ietf_rfc_text narrow a big primary
    source down to what's actually relevant.
    """
    from services.ietf_import_service import IetfImportService

    data = IetfImportService.get_iesg_ballot_comments(draft_name)
    if data.get("error"):
        return f"Could not fetch IESG ballot comments for {draft_name}: {data['error']}"

    comments = data["comments"]
    if query:
        needle = query.lower()
        comments = [c for c in comments if needle in c["discuss"].lower() or needle in c["comment"].lower()]

    if not comments:
        scope = f" mentioning {query!r}" if query else ""
        return f"No IESG ballot discuss/comment text found for {draft_name}{scope}."

    blocks = []
    for c in comments:
        header = f"--- {c['balloter']} | {c['position']} | rev {c['revision']} | {c['time'][:10]} ---"
        body_parts = []
        if c["discuss"]:
            body_parts.append(f"[DISCUSS]\n{c['discuss']}")
        if c["comment"]:
            body_parts.append(f"[COMMENT]\n{c['comment']}")
        blocks.append(f"{header}\n" + "\n\n".join(body_parts))
    return "\n\n".join(blocks)


def _diff_draft_revisions(draft_name: str, from_revision: str, to_revision: str, query: str | None) -> str:
    """Diff two draft revisions with the real `iddiff` tool (ietf-tools/iddiff on
    PyPI) -- a genuinely independent second opinion on what changed, using its
    own diff/section-splitting logic entirely separate from
    ietf_import_service.py's _diff_version_pair pipeline that built the
    evolution dataset. Useful when that dataset's precomputed diff for a
    change looks incomplete, ambiguous, or absent for a given query.
    """
    import os
    import tempfile

    from iddiff.iddiff import get_abdiff

    from_rev = from_revision.strip().zfill(2)
    to_rev = to_revision.strip().zfill(2)
    text_a = _http_get_text(f"{_ARCHIVE_BASE}{draft_name}-{from_rev}.txt")
    if text_a is None:
        return f"Could not fetch {draft_name}-{from_rev} -- check the draft name and revision number."
    text_b = _http_get_text(f"{_ARCHIVE_BASE}{draft_name}-{to_rev}.txt")
    if text_b is None:
        return f"Could not fetch {draft_name}-{to_rev} -- check the draft name and revision number."

    path_a = path_b = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f1:
            f1.write(text_a)
            path_a = f1.name
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f2:
            f2.write(text_b)
            path_b = f2.name
        diff_text = get_abdiff(path_a, path_b)
    finally:
        for path in (path_a, path_b):
            if path:
                os.unlink(path)

    if not diff_text.strip():
        return f"iddiff found no textual differences between {draft_name}-{from_rev} and {draft_name}-{to_rev}."
    label = f"{draft_name} rev {from_rev} -> rev {to_rev}, via the independent iddiff tool (not the evolution dataset)"
    citation_url = _iddiff_page_url(draft_name, from_rev, to_rev)
    return f"{_filter_primary_source_text(diff_text, query, source_label=label)}\n\nLive diff: {citation_url}"


def _find_iddiff_anchor(page_url: str, query: str) -> str | None:
    """Fetch a rendered author-tools.ietf.org iddiff page and find which
    numbered hunk (<tr id="diffNNNN">, one per contiguous changed block)
    contains *query* -- confirmed directly against a real page that every
    hunk gets one of these anchors, in document order. Returns the anchor id
    (e.g. "diff0023") or None if the page can't be fetched or nothing
    matches (ambiguous multi-hunk matches are also treated as no match --
    citing the wrong exact line would be worse than citing the whole page).
    """
    html = _http_get_text(page_url)
    if html is None:
        return None
    parts = re.split(r'<tr id="(diff\d+)">', html)
    needle = query.lower()
    matches = []
    for i in range(1, len(parts), 2):
        hunk_id = parts[i]
        hunk_text = re.sub(r"<[^>]+>", " ", parts[i + 1] if i + 1 < len(parts) else "")
        hunk_text = re.sub(r"\s+", " ", hunk_text).lower()
        if needle in hunk_text:
            matches.append(hunk_id)
    return matches[0] if len(matches) == 1 else None


def _cite_iddiff_url(draft_name: str, from_revision: str, to_revision: str, query: str | None) -> str:
    """Build a citable, clickable live-diff URL on IETF's own hosted
    author-tools.ietf.org/iddiff service, optionally anchored to the exact
    changed hunk. This is for producing something to put IN the final
    answer for a human to click through, not evidence for the model to
    read -- see _format_evolution_hits for the cheap version attached to
    every evolution search hit automatically, and _diff_draft_revisions for
    the independent-second-opinion tool this shares its URL-building with.
    """
    from_rev = from_revision.strip().zfill(2)
    to_sentinel = to_revision.strip().lower()
    if to_sentinel in ("rfc", "final"):
        rfc_number = _resolve_rfc_number_for_draft(draft_name)
        if not rfc_number:
            return (
                f"{draft_name} doesn't appear to have been published as an RFC yet -- "
                "give a specific revision instead."
            )
        to_target = f"rfc{rfc_number}"
        to_label = f"RFC {rfc_number}"
    else:
        to_rev = to_revision.strip().zfill(2)
        to_target = f"{draft_name}-{to_rev}"
        to_label = f"rev {to_rev}"

    from urllib.parse import urlencode

    params = {"url1": f"{draft_name}-{from_rev}", "url2": to_target, "difftype": "--html"}
    url = f"{_IDDIFF_TOOL_BASE}?{urlencode(params)}"

    if not query:
        return f"{url}  ({draft_name} rev {from_rev} -> {to_label})"

    anchor = _find_iddiff_anchor(url, query)
    if anchor:
        return f"{url}#{anchor}  ({draft_name} rev {from_rev} -> {to_label}, jumps to the matching hunk)"
    return f"{url}  ({draft_name} rev {from_rev} -> {to_label}, couldn't pinpoint an exact hunk for {query!r})"


def _verify_answer(
    draft_answer: str, evidence_log: list[str], model_instance, usage_sink: list | None = None
) -> str:
    from graphon.model_runtime.entities import SystemPromptMessage, UserPromptMessage

    if not evidence_log:
        return (
            "No evidence has been retrieved yet -- search the evolution and mailarchive tools before calling "
            "verify_answer."
        )

    evidence_block = "\n\n".join(f"--- evidence [{i}] ---\n{e}" for i, e in enumerate(evidence_log, start=1))
    result = _invoke_llm_with_retry(
        model_instance,
        usage_sink=usage_sink,
        prompt_messages=[
            SystemPromptMessage(content=_VERIFY_INSTRUCTION),
            UserPromptMessage(
                content=(
                    f"=== EVIDENCE RETRIEVED SO FAR ===\n{evidence_block}\n\n"
                    f"=== DRAFT ANSWER TO CHECK ===\n{draft_answer}"
                )
            ),
        ],
        # top_p omitted: some model providers (e.g. Anthropic's newer Claude
        # models) reject a request that sets both temperature and top_p,
        # and top_p=1 was a no-op default anyway. max_tokens is NOT set
        # here -- see _invoke_llm_with_retry's own comment on
        # _OLLAMA_PROVIDER for why that has to be scoped to Ollama only,
        # not every provider's call.
        model_parameters={"temperature": 0.1},
        tools=[],
        stop=[],
        stream=False,
    )
    content = result.message.content
    return content if isinstance(content, str) else str(content)


# Matches verify_skill.md's "CLAIM [N]: stated|inferred|unresolved" line
# convention -- same regex-over-a-text-convention approach as
# _extract_message_links elsewhere in this file, not a new architectural
# pattern. There's no structured-output mode in play here, just a line
# format the verifier is asked to follow.
_CLAIM_LABEL_RE = re.compile(r"^CLAIM \[(\d+)\]:\s*(stated|inferred|unresolved)\s*$", re.IGNORECASE | re.MULTILINE)

# verify_skill.md requires the verifier to end every real response with
# exactly one of these two lines. Matching on this (not just "the call
# didn't raise") is what lets _dispatch_tool_call tell a genuine
# verification apart from _verify_answer's own early-return guidance
# strings ("No evidence has been retrieved yet...") and from the
# "verify_answer failed: <network error>" text _run_tool_call's own
# exception handler writes in its place -- neither ends with a VERDICT
# line, so neither can be mistaken for a real pass.
_VERIFY_VERDICT_RE = re.compile(r"^VERDICT:\s*(?:no issues found|issues found)\s*$", re.IGNORECASE | re.MULTILINE)


def _parse_claim_labels(verify_response: str) -> dict[int, str]:
    """Extracts verify_answer's per-citation classification into
    {citation_number: status}. A citation the verifier didn't emit a CLAIM
    line for at all is simply absent from this dict -- the caller (ask())
    defaults an unclassified citation to "unresolved" rather than this
    function guessing, since failing toward under-claiming confidence is
    the whole point of having three named states instead of a numeric
    score.
    """
    return {int(n): status.lower() for n, status in _CLAIM_LABEL_RE.findall(verify_response)}


def _tool(name: str, description: str, properties: dict, required: list[str]):
    from graphon.model_runtime.entities import PromptMessageTool

    return PromptMessageTool(
        name=name,
        description=description,
        parameters={"type": "object", "properties": properties, "required": required},
    )


# Tool names are module-level constants (rather than only local variables
# inside ask()) so a caller outside the agent loop -- serve_ui.py's tool
# listing, for one -- can build the exact same tool set without duplicating
# a second copy of these strings.
EVOLUTION_TOOL_NAME = "search_ietf_evolution_dataset"
MAILARCHIVE_TOOL_NAME = "search_ietf_mailarchive_dataset"
FETCH_DRAFT_TOOL_NAME = "fetch_ietf_draft_text"
FETCH_RFC_TOOL_NAME = "fetch_ietf_rfc_text"
DIFF_REVISIONS_TOOL_NAME = "diff_ietf_draft_revisions"
CITE_DIFF_TOOL_NAME = "cite_iddiff_url"
DISCOVERY_TOOL_NAME = "list_available_ietf_corpora"
VERIFY_TOOL_NAME = "verify_answer"
MINUTES_TOOL_NAME = "search_wg_minutes"
RFC_RELATIONS_TOOL_NAME = "get_rfc_relations"
RFC_FAMILY_TOOL_NAME = "find_related_rfc_family"
IESG_BALLOT_TOOL_NAME = "get_iesg_ballot_comments"
RFC_BM25_SEARCH_TOOL_NAME = "search_rfc_corpus_bm25"
RFC_SEMANTIC_SEARCH_TOOL_NAME = "find_similar_rfcs_by_meaning"
# Split from one combined search_local_source into two, mirroring the real
# search_ietf_evolution_dataset/search_ietf_mailarchive_dataset pair -- a
# single tool that always ranked draft/RFC text and mail together made it
# look, in the Research-activity trace, like local sources were mostly a
# drafts/RFC lookup with email as an afterthought, even on questions where
# mail hits were doing all the real work. This project's whole point is
# surfacing rationale, which lives in the mail, not the spec text -- that
# needs to be a distinct, visible step for a local-only source exactly
# like it already is for a real dataset, not folded into one generic call.
LOCAL_DRAFT_SEARCH_TOOL_NAME = "search_local_drafts_rfc"
LOCAL_MAIL_SEARCH_TOOL_NAME = "search_local_mailarchive"
ADD_LOCAL_SOURCE_TOOL_NAME = "add_local_source"

# Short, human-facing labels for live progress/UI display -- kept separate
# from the tool names themselves (those are the function-calling contract;
# renaming them would be pure churn) and separate from tool_summaries()'s
# descriptions (those are the model's real instructions, not a UI label).
_TOOL_DISPLAY_NAMES = {
    DISCOVERY_TOOL_NAME: "Discover drafts",
    EVOLUTION_TOOL_NAME: "Search decisions",
    MAILARCHIVE_TOOL_NAME: "Search discussions",
    FETCH_DRAFT_TOOL_NAME: "Fetch draft text",
    FETCH_RFC_TOOL_NAME: "Fetch RFC text",
    DIFF_REVISIONS_TOOL_NAME: "Diff revisions",
    CITE_DIFF_TOOL_NAME: "Cite a diff",
    VERIFY_TOOL_NAME: "Verify answer",
    MINUTES_TOOL_NAME: "Search minutes",
    RFC_RELATIONS_TOOL_NAME: "Check RFC relations (obsoletes/updates)",
    RFC_FAMILY_TOOL_NAME: "Find RFC family (citations)",
    RFC_BM25_SEARCH_TOOL_NAME: "Search all RFCs (BM25 keyword)",
    RFC_SEMANTIC_SEARCH_TOOL_NAME: "Find similar RFCs (semantic)",
    IESG_BALLOT_TOOL_NAME: "Check IESG ballot",
    LOCAL_DRAFT_SEARCH_TOOL_NAME: "Search local drafts/RFC (BM25)",
    LOCAL_MAIL_SEARCH_TOOL_NAME: "Search local mail archive (BM25)",
    ADD_LOCAL_SOURCE_TOOL_NAME: "Pull a new RFC/draft locally",
}


def tool_display_name(tool_name: str) -> str:
    return _TOOL_DISPLAY_NAMES.get(tool_name, tool_name)


def _build_tools() -> list:
    """Build the actual tool schemas passed to invoke_llm() -- the real
    descriptions the model uses to decide when to call each tool, not
    prose written separately for a human. This is the single source of
    truth for what each tool "does" in the agent's own words: ask() uses
    it directly, and serve_ui.py's /api/tools endpoint calls it too, so
    what a human sees in the UI can never drift from what the agent
    actually operates under -- there was no other description to fall
    back on to keep in sync, so this makes drift structurally impossible
    instead of a discipline problem.
    """
    dataset_id_param = {"dataset_id": {"type": "string", "description": "dataset id, from list_available_ietf_corpora"}}
    return [
        _tool(
            DISCOVERY_TOOL_NAME,
            (
                "List every IETF draft this instance has an evolution/decision "
                "corpus for, its resolved working group, and the dataset_id of "
                "its mailarchive corpus when one is available. Call this first "
                "if you don't already know which dataset_id to search."
            ),
            {},
            [],
        ),
        _tool(
            EVOLUTION_TOOL_NAME,
            "Search an evolution/decision dataset (tagged, section-level draft-revision diffs) by its dataset_id.",
            {**dataset_id_param, "query": {"type": "string", "description": "search query"}},
            ["dataset_id", "query"],
        ),
        _tool(
            MAILARCHIVE_TOOL_NAME,
            "Search a mailarchive dataset (working-group mailing-list discussion) by its dataset_id.",
            {**dataset_id_param, "query": {"type": "string", "description": "search query"}},
            ["dataset_id", "query"],
        ),
        _tool(
            FETCH_DRAFT_TOOL_NAME,
            "Fetch a specific revision of an IETF draft directly from ietf.org and optionally search it for a phrase.",
            {
                "draft_name": {"type": "string", "description": "e.g. draft-ietf-ledbat-congestion"},
                "revision": {"type": "string", "description": "two-digit revision number, e.g. '09'"},
                "query": {
                    "type": "string",
                    "description": "optional phrase -- only paragraphs containing it are returned",
                },
            },
            ["draft_name", "revision"],
        ),
        _tool(
            FETCH_RFC_TOOL_NAME,
            "Fetch the final published RFC text directly from rfc-editor.org and optionally search it for a phrase.",
            {
                "rfc_number": {"type": "string", "description": "e.g. '6817' or 'RFC6817'"},
                "query": {
                    "type": "string",
                    "description": "optional phrase -- only paragraphs containing it are returned",
                },
            },
            ["rfc_number"],
        ),
        _tool(
            DIFF_REVISIONS_TOOL_NAME,
            (
                "Diff two revisions of a draft directly with the independent `iddiff` "
                "tool (not the evolution dataset's precomputed diff) and optionally "
                "search the diff for a phrase. Use this as a second opinion when the "
                "evolution dataset's diff for a change looks incomplete, ambiguous, "
                "or doesn't turn up anything for a query you'd expect it to."
            ),
            {
                "draft_name": {"type": "string", "description": "e.g. draft-ietf-ledbat-congestion"},
                "from_revision": {"type": "string", "description": "two-digit revision number, e.g. '08'"},
                "to_revision": {"type": "string", "description": "two-digit revision number, e.g. '09'"},
                "query": {
                    "type": "string",
                    "description": "optional phrase -- only diff blocks containing it are returned",
                },
            },
            ["draft_name", "from_revision", "to_revision"],
        ),
        _tool(
            CITE_DIFF_TOOL_NAME,
            (
                "Build a live, clickable citation URL on IETF's own hosted diff "
                "viewer (author-tools.ietf.org) for a specific change, so a human "
                "reader can verify it themselves instead of trusting your summary. "
                "Every evolution-dataset search result already comes with a "
                "'Live diff' URL for free -- call this instead only when you want "
                "a MORE precise link that jumps straight to the exact changed "
                "hunk (pass the distinctive phrase you're citing as query). Set "
                "to_revision to 'rfc' to cite against the final published RFC "
                "instead of another draft revision."
            ),
            {
                "draft_name": {"type": "string", "description": "e.g. draft-ietf-ledbat-congestion"},
                "from_revision": {"type": "string", "description": "two-digit revision number, e.g. '08'"},
                "to_revision": {
                    "type": "string",
                    "description": "two-digit revision number, e.g. '09' -- or 'rfc' for the final published RFC",
                },
                "query": {
                    "type": "string",
                    "description": (
                        "a distinctive phrase from the exact change you're citing, to jump to that hunk "
                        "precisely -- omit to just link the whole diff page"
                    ),
                },
            },
            ["draft_name", "from_revision", "to_revision"],
        ),
        _tool(
            VERIFY_TOOL_NAME,
            "Audit a draft answer against the evidence retrieved so far, with fresh eyes, before finalizing.",
            {"draft_answer": {"type": "string", "description": "the full draft answer to check"}},
            ["draft_answer"],
        ),
        _tool(
            MINUTES_TOOL_NAME,
            (
                "Search a working group's already-downloaded meeting minutes for a phrase -- a discussion "
                "that never happened on the mailing list can still show up here, since some decisions get "
                "made or explained live in a meeting. Only covers minutes already pulled via the Sources "
                "tab; if none are downloaded for this WG, it says so rather than fetching anything itself."
            ),
            {
                "wg": {"type": "string", "description": "WG acronym, e.g. 'sidr'"},
                "query": {"type": "string", "description": "search phrase"},
            },
            ["wg", "query"],
        ),
        _tool(
            RFC_RELATIONS_TOOL_NAME,
            (
                "Look up which RFCs a given RFC obsoletes/is obsoleted by, and updates/is updated by, via "
                "IETF Datatracker. Use this when a decision looks unexplained in this RFC's own history -- "
                "it may actually be explained by an earlier RFC this one obsoletes, or fixed/clarified by a "
                "later RFC that updates it (common in families like DNSSEC, where several RFCs define "
                "different pieces and later ones amend earlier ones)."
            ),
            {"rfc_number": {"type": "string", "description": "e.g. '4035' or 'RFC4035'"}},
            ["rfc_number"],
        ),
        _tool(
            RFC_FAMILY_TOOL_NAME,
            (
                "Find the topically-related family of RFCs around one RFC, beyond structural "
                "obsoletes/updates relations -- some topics (DNSSEC is the motivating example) are "
                "actually explained across a cluster of RFCs tied together only by citation and shared "
                "topic, with one or more BCP/Informational documents acting as an overview or roadmap "
                "(e.g. RFC 9364 for DNSSEC). Use this when get_rfc_relations comes back empty or "
                "insufficient and the decision still looks like it might be explained elsewhere in the "
                "same topic family. Requires an exact keyword match between this RFC's own topic "
                "keyword and a candidate's title, so it can come back empty even when a real family "
                "exists (e.g. an RFC whose keyword is its own narrow internal acronym, not shared "
                "vocabulary with related RFCs' titles) -- if that happens, try search_rfc_corpus_bm25 "
                "or find_similar_rfcs_by_meaning instead of concluding no family exists."
            ),
            {"rfc_number": {"type": "string", "description": "e.g. '4035' or 'RFC4035'"}},
            ["rfc_number"],
        ),
        _tool(
            RFC_BM25_SEARCH_TOOL_NAME,
            (
                "Keyword-search the ENTIRE published RFC corpus (~9,930 RFCs) via BM25 ranking -- "
                "unlike find_related_rfc_family, which only considers RFCs already linked to one "
                "RFC by citation, this searches every RFC ever published for a topic phrase. Pass "
                "an RFC number instead of a phrase to search using that RFC's own title+abstract "
                "text. Use this to find an RFC by topic when you don't have a starting RFC yet, or "
                "as a cross-check when find_related_rfc_family comes back empty -- that heuristic "
                "requires an exact keyword match and can miss real relations that BM25's broader "
                "term overlap over title+abstract still catches."
            ),
            {
                "query": {
                    "type": "string",
                    "description": (
                        "a topic phrase (e.g. 'DNSSEC key rollover'), or an RFC number to search "
                        "using its own title+abstract"
                    ),
                },
                "scope": {
                    "type": "string",
                    "description": (
                        "'title_abstract' (default, always available) or 'full_text' (requires a "
                        "one-time index build; the tool returns build instructions if it isn't built yet)"
                    ),
                },
                "top_k": {"type": "integer", "description": "how many results to return (default 10)"},
            },
            ["query"],
        ),
        _tool(
            RFC_SEMANTIC_SEARCH_TOOL_NAME,
            (
                "Semantic-search the whole RFC corpus (title+abstract) by meaning via a local "
                "embedding model, not exact wording -- catches RFCs that describe the same idea "
                "with different terminology (e.g. an RFC's own internal acronym vs. the descriptive "
                "phrase other related RFCs use), which neither find_related_rfc_family's exact-"
                "keyword match nor search_rfc_corpus_bm25's term overlap would find. Requires a "
                "one-time index build; returns build instructions if it isn't built yet."
            ),
            {
                "query": {
                    "type": "string",
                    "description": "a topic phrase, or an RFC number to search using its own title+abstract",
                },
                "top_k": {"type": "integer", "description": "how many results to return (default 10)"},
            },
            ["query"],
        ),
        _tool(
            LOCAL_DRAFT_SEARCH_TOOL_NAME,
            (
                "Keyword-search (BM25) the SPEC TEXT ONLY -- draft revisions plus its published RFC, if "
                "any -- of one draft added via the Sources tab's \"Add a new draft as a source\" flow. "
                "Tells you WHAT the spec says/requires, never WHY: a local-only draft's own text is no "
                "more evidence of rationale than a real dataset's evolution-diff text is. For the "
                "reasoning behind a decision, use search_local_mailarchive instead -- this is the local "
                "equivalent of search_ietf_evolution_dataset, and that same WHAT-vs-WHY split applies. "
                "This is the ONLY tool that can search such a draft's text: it has no real Dify dataset, "
                "so search_ietf_evolution_dataset doesn't work for it. list_available_ietf_corpora's "
                "observation lists which local sources currently have a built content index -- one "
                "that's been added/synced but never indexed via \"Build index\" has nothing to search "
                "yet, and this tool will say so rather than silently returning nothing."
            ),
            {
                "draft_name": {
                    "type": "string",
                    "description": (
                        "the local source's draft name (e.g. 'draft-ietf-quic-transport') or its RFC "
                        "number (e.g. '4035') -- either resolves to the same source"
                    ),
                },
                "query": {"type": "string", "description": "a topic phrase or keyword"},
                "top_k": {"type": "integer", "description": "how many results to return (default 5)"},
            },
            ["draft_name", "query"],
        ),
        _tool(
            LOCAL_MAIL_SEARCH_TOOL_NAME,
            (
                "Keyword-search (BM25) the MAIL ARCHIVE ONLY -- that draft's WG's mailing-list "
                "discussion, already threaded (parent/child, no BM25 or embedding model involved in the "
                "threading itself) -- for a draft added via the Sources tab. This is where the actual "
                "rationale lives: the local equivalent of search_ietf_mailarchive_dataset, and it should "
                "get the same priority you'd give that tool -- call this whenever the question is about "
                "WHY, not just after search_local_drafts_rfc comes up thin. This is the ONLY tool that "
                "can search such a draft's mail: it has no real Dify dataset, so "
                "search_ietf_mailarchive_dataset doesn't work for it. Coverage is scoped per WORKING "
                "GROUP, not per draft -- once one draft in a WG has mail pulled and indexed, every other "
                "draft in that same WG is immediately searchable here too, no separate pull needed. "
                "list_available_ietf_corpora's observation lists which local sources currently have a "
                "built mail index -- one that's been added/synced but never indexed via \"Build index\" "
                "has nothing to search yet, and this tool will say so rather than silently returning "
                "nothing."
            ),
            {
                "draft_name": {
                    "type": "string",
                    "description": (
                        "the local source's draft name (e.g. 'draft-ietf-quic-transport') or its RFC "
                        "number (e.g. '4035') -- either resolves to the same source (its WG's mail is "
                        "what actually gets searched)"
                    ),
                },
                "query": {"type": "string", "description": "a topic phrase or keyword"},
                "top_k": {"type": "integer", "description": "how many results to return (default 5)"},
            },
            ["draft_name", "query"],
        ),
        _tool(
            ADD_LOCAL_SOURCE_TOOL_NAME,
            (
                "Actually pull a new RFC or draft in as a searchable local source -- registers it, "
                "downloads every revision plus its RFC plus its WG's mail (raw and threaded), and "
                "builds a local BM25 index over all of it in one call, so search_local_drafts_rfc and "
                "search_local_mailarchive can both use it immediately afterward in this same "
                "conversation. This is the ONLY tool in this "
                "agent that writes anything or costs real time (real network fetches and disk writes, "
                "typically seconds up to roughly a minute depending on the WG's mail volume) -- every "
                "other tool is a read-only lookup. Use it when the user asks you to gather, pull, crawl, "
                "or build up material on a topic (e.g. 'find RFCs related to DNSSEC and pull the "
                "relevant ones'): first use find_related_rfc_family / search_rfc_corpus_bm25 / "
                "get_rfc_relations to discover candidate RFCs, THEN call this only on the ones that "
                "genuinely look central to the question -- not every match found, since each call is a "
                "real, moderately expensive operation, not a free lookup. Accepts either an RFC number "
                "(e.g. '4035', resolved to its original draft name automatically) or a draft name "
                "directly."
            ),
            {
                "identifier": {
                    "type": "string",
                    "description": (
                        "an RFC number (e.g. '4035' or 'RFC4035') or a draft name "
                        "(e.g. 'draft-ietf-dnsext-dnssec-protocol')"
                    ),
                },
            },
            ["identifier"],
        ),
        _tool(
            IESG_BALLOT_TOOL_NAME,
            (
                "Fetch IESG DISCUSS/comment text left on a draft during its standards-track review -- a "
                "real, distinct venue from the mailing list and meeting minutes where a decision can get "
                "argued out (an Area Director raising a specific technical objection, tied to the exact "
                "revision it applied to). Only returns positions with actual discuss/comment text, never "
                "a bare vote. Optionally filter to comments mentioning a phrase."
            ),
            {
                "draft_name": {"type": "string", "description": "e.g. draft-ietf-sidr-bgpsec-protocol"},
                "query": {
                    "type": "string",
                    "description": "optional phrase -- only discuss/comment text containing it is returned",
                },
            },
            ["draft_name"],
        ),
    ]


def tool_summaries() -> list[dict]:
    """Plain-dict {name, description} for every tool, straight from
    _build_tools() -- for a caller (serve_ui.py) that wants to display what
    each tool does without duplicating the description text by hand.
    """
    return [{"name": t.name, "description": t.description} for t in _build_tools()]


def skill_texts() -> dict:
    """The agent's own orchestration instructions, verbatim -- for a caller
    (serve_ui.py) that wants to show HOW the tools above get combined into an
    answer, not just what each one does in isolation.

    "guardrails" is a list, not a single fixed field, on purpose: verify_answer
    is the only automatic check today (the model can't finalize an answer
    without it running at least once), but it's not conceptually the only
    kind of guardrail this agent could ever have -- a future one (e.g. a
    citation-completeness check) would just be another entry here, not a
    reshape of the response.
    """
    return {
        "agent": _INSTRUCTION,
        "guardrails": [
            {
                "name": "Fact-check before finalizing",
                "purpose": (
                    "A second, independent LLM call audits every claim in the draft answer against the "
                    "evidence actually retrieved so far, before it's shown -- catches unsupported claims and "
                    "misclassified alternatives. The model can voluntarily call this itself, but a safety net "
                    "forces exactly one call before any final answer is accepted either way."
                ),
                "instruction": _VERIFY_INSTRUCTION,
            },
        ],
    }


def ask(
    query: str,
    evolution_dataset_id: str | None = None,
    mailarchive_dataset_id: str | None = None,
    draft: str | None = None,
    model_provider: str = _DEFAULT_MODEL_PROVIDER,
    model_name: str = _DEFAULT_MODEL_NAME,
    mail_top_k: int = 50,
    verbose: bool = False,
    trace: list[dict] | None = None,
    on_event=None,
    max_iterations: int | None = None,
    extra_instruction: str | None = None,
    history: list[dict] | None = None,
    usage: list[dict] | None = None,
    cancel_event=None,
    claim_labels: dict[int, str] | None = None,
    evidence: list[dict] | None = None,
    viewer_account_id: str | None = None,
    verify_status: list[str] | None = None,
) -> str:
    """... (see module docstring for the full design).

    verify_status: an output param, same single-value-via-list convention
    as `usage` -- _finish appends exactly one of "ok" (verify_answer ran
    and returned a real VERDICT at least once), "failed" (it ran at least
    once but never returned one -- e.g. the gpt.uio.no timeouts confirmed
    live), or "not_run" (never called at all). A caller (serve_ui.py) that
    saves this onto the message can show a reader a plain "this answer
    couldn't be fully fact-checked" signal instead of leaving every
    citation's claim_labels entry silently absent, which looked
    indistinguishable from a citation the verifier actually rejected.

    max_iterations: overrides _MAX_ITERATIONS for this call (None keeps the
    default). extra_instruction: appended to the system prompt for this call
    only (None leaves _INSTRUCTION unchanged) -- both let a caller (the
    Deep Dive tab) run a genuinely more thorough pass without a second copy
    of this whole function; every existing caller omits both and is
    unaffected.

    history: prior turns of the same Prism session, oldest first, each
    {"query": str, "answer": str} -- spliced in as alternating
    User/AssistantPromptMessages before the current query so the model sees
    this as a continuing conversation. None (the default, every existing
    caller) omits history entirely and behaves exactly as before.

    usage: optional out-param list (same pattern as `trace`) -- if given, one
    dict summarizing every LLMUsage seen across this whole ask() call (main
    loop iterations plus any verify_answer call) is appended to it just
    before returning, for a caller that wants to persist cost/token totals
    for the turn (e.g. onto a Message row). None (the default) skips this
    entirely; every existing caller is unaffected.

    viewer_account_id: the account asking this question, threaded into every
    corpus-discovery call this turn makes (_list_available_corpora and,
    through it, _discover_evolution_corpora/IetfImportService.
    list_local_source_names) so the agent only ever searches/cites datasets
    and local sources that account can actually see -- its own pulls plus
    anything shared. Also attributes ownership if this turn ends up calling
    the add_local_source tool. None (the default, every existing caller)
    means "no known viewer": discovery falls back to shared-only, the same
    fail-closed default those functions use with no other caller context.

    cancel_event: optional threading.Event -- checked once at the top of
    each main-loop iteration; if set, the loop stops immediately and
    returns early (through _finish, so trace/usage still reflect whatever
    was actually done) instead of running to completion or to
    max_iterations. This is real, not a UI-only illusion: the SSE
    connection closing client-side does NOT stop the loop running
    server-side, since it's a genuinely separate background thread (see
    serve_ui.py's _sse_stream) -- a caller that wants a working Stop button
    needs this. None (the default, every existing caller) never checks it.

    trace: optional list to append structured tool-call events to (tool
    name, args, iteration, whether it was self-directed or safety-net
    forced, and a preview of what it returned) -- for a caller that wants
    to show the tool-call activity itself (e.g. a UI), not just the final
    answer. None (the default) skips this entirely; every existing
    caller (CLI, battery scripts) omits it and is unaffected.

    on_event: optional callback invoked with {"stage": ..., "message": ...}
    live, as each tool call starts and before each LLM call -- for a caller
    (serve_ui.py's SSE route) that wants to stream progress rather than
    block silently until the whole answer is ready. trace still records
    the same tool calls after the fact for the collapsible inspector;
    on_event is for showing it as it happens.

    viewer_account_id: the account asking. When given (every web request),
    the model runs ONLY on that account's own workspace and its own saved
    key -- OwnModelRequiredError if it has none, never the dataset
    workspace's key. See _model_instance_for.

    claim_labels: optional out-param dict (same pattern as `trace`/`usage`)
    -- populated with {citation_number: "stated"|"inferred"|"unresolved"},
    parsed from verify_answer's own per-citation audit (see
    _parse_claim_labels/verify_skill.md), for a caller that wants to show
    each [N] citation's evidence strength rather than a bare bracket. A
    citation verify_answer never classified is simply absent here -- the
    caller should treat a missing entry the same as "unresolved" (fail
    toward under-claiming confidence, not over-claiming it). None (the
    default) skips this entirely; every existing caller is unaffected.

    evidence: optional out-param list of {"text": str, "kind": "mail"|
    "evolution"} (same pattern as `trace`/`usage`) -- populated with every
    mailarchive/evolution search hit actually seen this call, un-truncated,
    in the same globally-unique numbering the model itself cites (so entry
    N-1 is what citation [N] in the answer refers to) -- for a caller that
    wants to show a citation's real source text, not just trace's own
    400-char observation_preview. Only these two tools' results are ever
    numbered at all (every other tool's output is
    unnumbered text the model can quote but never bracket-cite), so this is
    not the same list as everything ask() retrieved overall. None (the
    default) skips this entirely; every existing caller is unaffected.
    """
    from graphon.model_runtime.entities import (
        AssistantPromptMessage,
        SystemPromptMessage,
        ToolPromptMessage,
        UserPromptMessage,
    )
    from extensions.ext_database import db
    from models.dataset import Dataset

    dataset_cache: dict[str, Dataset] = {}

    def _get_dataset(dataset_id: str) -> Dataset | None:
        if dataset_id not in dataset_cache:
            try:
                dataset_cache[dataset_id] = db.session.query(Dataset).filter_by(id=dataset_id).first()
            except Exception:
                # dataset_id is agent-supplied (an LLM tool-call argument), not
                # validated input -- confirmed live that a malformed value
                # (the model had confused a document COUNT it had just seen in
                # another tool's own output text for a dataset id) reaches
                # here as a non-UUID string, and the `id` column's UUID cast
                # raises inside Postgres before SQLAlchemy's .first() ever
                # returns, aborting the whole request instead of giving the
                # agent the ordinary "no dataset found" observation below.
                # Roll back so the aborted transaction doesn't also fail
                # every subsequent query this request makes.
                db.session.rollback()
                dataset_cache[dataset_id] = None
        return dataset_cache[dataset_id]

    if evolution_dataset_id and not _get_dataset(evolution_dataset_id):
        sys.exit(f"evolution dataset not found: {evolution_dataset_id}")
    if mailarchive_dataset_id and not _get_dataset(mailarchive_dataset_id):
        sys.exit(f"mailarchive dataset not found: {mailarchive_dataset_id}")

    # Candidates start from CLI hints (if given) and are otherwise filled in
    # by list_available_ietf_corpora the first time it's called with exactly
    # one unambiguous draft -- see the mailarchive safety net below.
    evolution_dataset_id_candidate = evolution_dataset_id
    mailarchive_dataset_id_candidate = mailarchive_dataset_id

    # Set below, once, whenever `draft` resolves to exactly one real thing
    # (dataset or local source) -- this pair is the deterministic decision
    # "is this a scoped/simple search" (non-None) vs "panorama" (both None),
    # enforced in _dispatch_tool_call by refusing out-of-scope tool calls
    # outright rather than only asking the model not to make them in the
    # prompt. Confirmed live: a prompt-only version of this ("stay within
    # this draft") was NOT reliably honored across reruns of the exact same
    # scoped question -- this makes the wrong call impossible to execute,
    # not just discouraged.
    scoped_draft_name: str | None = None
    scoped_rfc_number: str | None = None

    # A human-friendly --draft hint (name, RFC number, or WG acronym) is a
    # deterministic fast path, same spirit as the raw dataset-id hints but
    # something an actual person could plausibly type -- resolved eagerly so
    # the agent skips discovery entirely, same efficiency win raw ids give.
    # Doesn't override raw ids if both are somehow given.
    if draft and not (evolution_dataset_id_candidate and mailarchive_dataset_id_candidate):
        # include_local_source_lines=False: only `draft_catalog` (real
        # datasets) is read below -- _resolve_draft_hint never looks at
        # local sources at all, so the local-sources text block this
        # skips was 100% wasted work here too. Confirmed live: this call
        # alone, left at its default, was still paying the full ~300-
        # local-source Datatracker-WG-resolution cost on every single
        # draft-hinted run even after the discovery-TOOL's own call site
        # got this same fix -- this earlier one runs first, before the
        # agent's first tool call even happens.
        _, draft_catalog = _list_available_corpora(viewer_account_id, include_local_source_lines=False)
        resolved = _resolve_draft_hint(draft, draft_catalog)
        if not resolved:
            # draft_catalog only ever holds real Dify-dataset drafts -- a
            # draft hint naming a local-only source (Sources tab) legitimately
            # exists but will never be in there. Confirmed live: this used to
            # sys.exit() unconditionally here, so the Draft picker's own
            # (correct, post-fix) local-source entries always failed the
            # instant anyone actually picked one and asked a question --
            # exactly the question this draft-hint path exists to make
            # faster, broken for the majority of what this deployment has.
            # No dataset ids to pre-seed for a local source (it has none),
            # so this just proceeds exactly as if no draft hint were given
            # at all -- the agent still finds it via search_local_drafts_rfc/
            # search_local_mailarchive, same as always, just without the
            # dataset-id shortcut a real dataset gets.
            from services.ietf_import_service import IetfImportService

            local_names = IetfImportService.list_local_source_names(viewer_account_id)
            needle = draft.strip().lower()
            matched_local_name = next((name for name in local_names if name.lower() == needle), None)
            # A bare "RFC 3168"-style hint never equals a draft name
            # directly (local sources are tracked by draft name -- this
            # project's identity key -- not RFC number). Confirmed live:
            # an admin had already downloaded and shared draft-ietf-tsvwg-
            # ecn (= RFC 3168), but Workspace's "start from an RFC" still
            # got "Known drafts: (none found)" because this check only
            # ever did a literal string match. _resolve_draft_hint already
            # does this RFC-number translation for registered Dify
            # datasets above; local sources need the same live reverse
            # lookup (RFC number -> draft name) before giving up on them.
            if matched_local_name is None and re.match(r"^rfc\s*\d+$", needle):
                # resolve_draft_name_for_rfc builds its Datatracker URL
                # from this string verbatim and doesn't strip internal
                # whitespace itself -- confirmed live that the un-stripped
                # "rfc 3168" (the exact form Workspace sends) 404'd as
                # ".../doc/rfc%203168/", while "rfc3168" 200s correctly.
                resolved_name = IetfImportService.resolve_draft_name_for_rfc(re.sub(r"\s+", "", needle))
                if resolved_name:
                    matched_local_name = next(
                        (name for name in local_names if name.lower() == resolved_name.lower()), None
                    )
            is_local = matched_local_name is not None
            if not is_local:
                # Confirmed live: sys.exit()-ing here took down the whole
                # web request with a raw CLI-flavored "SystemExit: --draft
                # ... did not match" message surfaced straight to the
                # browser -- for an interactive CLI run, a hard fail on a
                # mistyped --draft is reasonable; for a question submitted
                # through the UI (e.g. Workspace's "start from an RFC"), a
                # hint that happens not to match THIS account's corpus is a
                # normal, expected case, not a fatal one. Same fallback as
                # the local-source branch below: proceed with no hint at
                # all, exactly as if none had been given -- the agent still
                # finds the right source itself via its own search tools.
                known = ", ".join(entry["draft_name"] for entry in draft_catalog) or "(none found)"
                print(
                    f"[draft hint] {draft!r} did not match exactly one known draft or local source "
                    f"(known drafts: {known}) -- proceeding without a draft hint.",
                    file=sys.stderr,
                )
            else:
                if verbose:
                    print(f"[draft hint] {draft!r} resolved to a local-only source, no dataset ids to pre-seed", file=sys.stderr)
                scoped_draft_name = matched_local_name
                scoped_rfc_number = IetfImportService.resolve_rfc_number_for_draft(scoped_draft_name)
        else:
            if verbose:
                print(f"[draft hint] {draft!r} resolved to {resolved['draft_name']}", file=sys.stderr)
            if not evolution_dataset_id_candidate:
                evolution_dataset_id_candidate = resolved["evolution_dataset_id"]
            if not mailarchive_dataset_id_candidate and resolved.get("mailarchive_dataset_id"):
                mailarchive_dataset_id_candidate = resolved["mailarchive_dataset_id"]
            scoped_draft_name = resolved["draft_name"]
            scoped_rfc_number = resolved.get("rfc_number")

    if evolution_dataset_id_candidate:
        tenant_id = _get_dataset(evolution_dataset_id_candidate).tenant_id
    elif mailarchive_dataset_id_candidate:
        tenant_id = _get_dataset(mailarchive_dataset_id_candidate).tenant_id
    else:
        tenant_id = _resolve_fallback_tenant_id(viewer_account_id)

    evolution_tool_name = EVOLUTION_TOOL_NAME
    mailarchive_tool_name = MAILARCHIVE_TOOL_NAME
    fetch_draft_tool_name = FETCH_DRAFT_TOOL_NAME
    fetch_rfc_tool_name = FETCH_RFC_TOOL_NAME
    diff_revisions_tool_name = DIFF_REVISIONS_TOOL_NAME
    cite_diff_tool_name = CITE_DIFF_TOOL_NAME
    discovery_tool_name = DISCOVERY_TOOL_NAME
    verify_tool_name = VERIFY_TOOL_NAME
    minutes_tool_name = MINUTES_TOOL_NAME
    rfc_relations_tool_name = RFC_RELATIONS_TOOL_NAME
    rfc_family_tool_name = RFC_FAMILY_TOOL_NAME
    iesg_ballot_tool_name = IESG_BALLOT_TOOL_NAME
    rfc_bm25_search_tool_name = RFC_BM25_SEARCH_TOOL_NAME
    rfc_semantic_search_tool_name = RFC_SEMANTIC_SEARCH_TOOL_NAME
    local_draft_search_tool_name = LOCAL_DRAFT_SEARCH_TOOL_NAME
    local_mail_search_tool_name = LOCAL_MAIL_SEARCH_TOOL_NAME
    add_local_source_tool_name = ADD_LOCAL_SOURCE_TOOL_NAME
    # Tools that search the wider RFC landscape no matter what arguments
    # they're given -- refused outright in scoped/simple mode (see
    # scoped_draft_name's own comment, and _dispatch_tool_call's use of it).
    _WIDE_SCOPE_TOOL_NAMES = frozenset(
        {rfc_relations_tool_name, rfc_family_tool_name, rfc_bm25_search_tool_name, rfc_semantic_search_tool_name}
    )
    tools = _build_tools()

    # When hints are given (as every existing battery test script does), tell
    # the model directly instead of letting it burn a turn on discovery just
    # to learn a dataset_id it could have been told immediately -- discovery
    # stays available if it wants to double check or the hint turns out wrong.
    known_ids = []
    if evolution_dataset_id_candidate:
        known_ids.append(f"evolution dataset_id={evolution_dataset_id_candidate}")
    if mailarchive_dataset_id_candidate:
        known_ids.append(f"mailarchive dataset_id={mailarchive_dataset_id_candidate}")
    # scoped_draft_name is never covered by known_ids above when it resolved
    # via a local source (which has no dataset ids at all) -- confirmed
    # live, that gap meant the model was told (via _NARROW_SCOPE_ADDENDUM)
    # to "stay within the one draft already selected" without ever being
    # told which draft that was, and it reasonably answered by asking the
    # user to name one. Always naming it here, regardless of which path
    # resolved it, closes that gap.
    if scoped_draft_name:
        known_ids.append(
            f"draft={scoped_draft_name}" + (f" (RFC {scoped_rfc_number})" if scoped_rfc_number else "")
        )
    hint_suffix = f"\n\n(Already known: {'; '.join(known_ids)}.)" if known_ids else ""

    system_instruction = f"{_INSTRUCTION}\n\n{extra_instruction}" if extra_instruction else _INSTRUCTION
    if extra_instruction:
        # Exactly one of these, decided by whether an explicit --draft hint
        # was given (resolved above, real dataset or local source either
        # way) -- confirmed live, leaving the wide-scope encouragement in
        # place even when a draft was explicitly selected is why a question
        # scoped to one draft kept exploring hundreds of unrelated drafts.
        system_instruction += f"\n\n{_NARROW_SCOPE_ADDENDUM if draft else _WIDE_SCOPE_ADDENDUM}"
    history_messages: list = []
    for turn in history or []:
        history_messages.append(UserPromptMessage(content=turn["query"]))
        history_messages.append(AssistantPromptMessage(content=turn["answer"]))

    prompt_messages: list = [
        SystemPromptMessage(content=system_instruction),
        *history_messages,
        UserPromptMessage(content=f"{query}{hint_suffix}"),
    ]

    # A web request always has viewer_account_id: the model is then that
    # account's own, never the dataset's tenant (see _model_instance_for).
    model_instance = _model_instance_for(viewer_account_id, tenant_id, model_provider, model_name)

    mailarchive_called = False
    mailarchive_forced = False
    verify_called = False  # only True once _verify_answer actually returns a real VERDICT, not merely on dispatch
    verify_attempted = False  # True the moment verify_answer runs at all, success or failure -- see verify_status
    verify_forced = False
    discovery_called = False
    discovery_forced = False
    last_evolution_call = None  # (query, observation) -- used to build a forced mailarchive query if needed
    evidence_log: list[str] = []  # every dataset/fetch observation, fed to verify_answer
    evolution_citations: list[tuple[str, str, str, str]] = []  # (header, from_rev, to_rev, url), every hit ever seen
    usage_log: list = []  # every LLMUsage seen this call (main loop + any verify_answer), summarized in _finish
    # Reflects whichever verify_answer call was most recent when the loop
    # exits -- if the model revises its draft again after that call without
    # a further verify_answer pass (the safety net only guarantees at least
    # one, not one on every subsequent edit), these labels can trail the
    # exact final wording slightly. Citation numbers themselves stay valid
    # regardless (numbered_evidence below is append-only, never renumbered),
    # so this already-accepted gap in the verify-then-revise design is minor
    # here.
    last_verify_response = ""
    # Flat, one-entry-per-hit list backing the [N] citations the model
    # actually writes in its answer -- NOT the same as evidence_log above,
    # which holds one entry per TOOL CALL (each internally containing
    # possibly several hits) for verify_answer's own content-based fact-
    # checking, which never needed numeric alignment with the answer's own
    # citations. Every read-only fetch/search tool below gets a numbered
    # slot here when it finds something real (gated by _has_evidence so an
    # empty/error result never claims one) -- confirmed live (the HPACK
    # question, citing fetch_ietf_rfc_text's RFC 7541 text) that the model
    # writes [N] bracket citations against whatever it just read regardless
    # of which tool produced it, not only mailarchive/evolution/local-source
    # hits; this used to leave those citations pointing at nothing for the
    # UI's click-to-see-evidence feature to show.
    numbered_evidence: list[dict] = []

    def _has_evidence(observation: str, negative_markers: tuple[str, ...]) -> bool:
        """True if `observation` is a genuine finding, not an empty/error
        result -- checked against each tool's own known "nothing here"
        phrasing (one substring per tool, collected directly from that
        tool's own formatting function) so a negative result never
        consumes a citation slot a model could point to as if it were
        real support for a claim.
        """
        return not any(marker in observation for marker in negative_markers)

    # resolve_wg_for_draft is a live, uncached (by design) Datatracker
    # lookup -- two round trips. search_local_drafts_rfc/search_local_mailarchive
    # are called many times per run, usually for the same handful of draft names (confirmed
    # live: 8-32 calls per question), so resolving fresh every time would
    # add that network cost to every single call. This cache is scoped to
    # just this one ask() run, not a change to resolve_wg_for_draft's own
    # no-caching contract (other callers of that function are unaffected).
    wg_resolution_cache: dict[str, str | None] = {}

    def _mentions_revision_pair(text: str, from_rev: str, to_rev: str) -> bool:
        def mentions(rev: str) -> bool:
            # "rev 08" / "revision 08" / "rev. 8" -- require the word so
            # bare digits from dates ("2008") or other numbers don't match.
            pattern = rf"rev(?:ision)?\.?\s*0*{int(rev)}\b"
            return re.search(pattern, text, re.IGNORECASE) is not None

        return mentions(from_rev) and mentions(to_rev)

    def _finalize_answer(content: str) -> str:
        """Append a live-diff citation footer for a human to click through --
        in Python, not left to the model to remember. Testing showed it
        reliably read the "Live diff" URL that comes free with every
        evolution hit as evidence, but didn't reliably reproduce it in the
        final answer text even when explicitly instructed to; the earlier
        mailarchive-search and verify_answer safety nets exist for the exact
        same reason -- prompt compliance for something that matters isn't
        the same as guaranteeing it.

        Skips entirely if the model already cited one itself (confirmed this
        happens sometimes) -- trust it rather than risk citing a different,
        wrong pair alongside a correct inline one. Otherwise picks whichever
        seen evolution hit has its revision pair actually mentioned in the
        answer text, not just the top-ranked hit of the last search: a real
        run cited "revision 08"/"revision 09" inline while the top-ranked
        hit for that query was a different, less relevant rev04->rev05 pair
        -- rank order in a search isn't the same as relevance to the answer
        that got written from it. Falls back to the most recent search's
        top hit only when nothing in the answer text matches anything seen.
        """
        if "author-tools.ietf.org/iddiff" in content:
            return content
        for header, from_rev, to_rev, url in evolution_citations:
            if _mentions_revision_pair(content, from_rev, to_rev):
                return f"{content}\n\n---\nLive diff: {url}\n({header})"
        # Nothing in the answer text matched a seen hit's revision pair --
        # fall back to the most recent search's own top (rank [1]) hit.
        if last_evolution_call:
            match = re.search(
                r"^\[1\] (ietf-evolution draft:\S+ from:\S+ to:\S+ section:\S+ change:\S+ \| [^\n]+)"
                r"\n.*?Live diff: (\S+)",
                last_evolution_call[1],
                re.DOTALL,
            )
            if match:
                header, url = match.groups()
                return f"{content}\n\n---\nLive diff: {url}\n({header})"
        return content

    _URL_RE = re.compile(r"https?://\S+")

    def _url_is_reachable(url: str) -> bool:
        """A real existence check, not a guess -- confirmed live that a
        fabricated citation URL can look exactly as plausible as a real
        one (right host, right path shape) while being completely dead,
        which no amount of string-matching against retrieved evidence can
        catch by itself (a corrupted domain still "matches" if the
        corruption happened before the match check ever ran). HEAD first
        since this only ever runs on one single surfaced URL per answer,
        not per evidence item; some servers reject HEAD with 405/501, so a
        plain GET is the fallback, not the default.
        """
        import httpx

        try:
            with httpx.Client(timeout=10.0, follow_redirects=True) as client:
                resp = client.head(url)
                if resp.status_code in (405, 501):
                    resp = client.get(url)
                return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def _strip_unverified_live_diff(content: str) -> str:
        """_finalize_answer above only ever ADDS a real evolution-citation
        footer -- it was never responsible for removing a "Live diff"-style
        one the model wrote itself, and the model sometimes does, with a
        URL it invented rather than one any tool actually gave it.
        Confirmed live on the ULA/RFC4193 question: a genuinely-retrieved
        mail Message-ID (a real search_local_mailarchive hit) got wrapped
        in a fabricated mailarchive.ietf.org web link, complete with a
        corrupted domain (.fr silently became .com) -- and the result
        looked exactly as citable as a real one, since nothing checked it.

        Telling the model not to do this (see agent_skill.md) measurably
        helps but -- per this project's own established pattern for the
        real evolution-citation footer (_finalize_answer's own docstring:
        "didn't reliably reproduce it... even when explicitly instructed
        to") -- prompt compliance for something that matters is never
        treated as a guarantee here, so this is enforced in code instead:
        any line mentioning "live diff" alongside a URL that isn't either
        a real author-tools.ietf.org/iddiff link or a URL that genuinely
        appears somewhere in this run's own retrieved evidence gets
        dropped outright, deterministically, before _finalize_answer ever
        runs -- so a real one it adds afterward is never second-guessed by
        a fabricated one sitting next to it. Passing the structural check
        is necessary but not sufficient -- confirmed live (see above) that
        a fabricated URL can coincidentally be well-formed, so the one URL
        that survives also gets a real _url_is_reachable check before the
        line is kept; either check failing drops the line, same outcome.
        Only ever checked for the single surfaced "live diff" line, not
        every evidence URL -- that's what makes a live network check
        affordable here at all.
        """
        verified_urls = {url for _, _, _, url in evolution_citations}
        for item in numbered_evidence:
            verified_urls.update(u.rstrip(".,);") for u in _URL_RE.findall(item.get("text", "")))

        kept_lines = []
        for line in content.split("\n"):
            urls_in_line = _URL_RE.findall(line)
            if urls_in_line and "live diff" in line.lower():
                structurally_ok = any(
                    "author-tools.ietf.org/iddiff" in u or u.rstrip(".,);") in verified_urls
                    for u in urls_in_line
                )
                if not structurally_ok or not any(_url_is_reachable(u.rstrip(".,);")) for u in urls_in_line):
                    continue  # drop this line -- fabricated, or real-looking but dead
            kept_lines.append(line)
        return "\n".join(kept_lines)

    def _finish(content: str) -> str:
        """Every return path funnels through here (not just _finalize_answer
        directly) so the usage summary is appended exactly once regardless
        of which of the three exit points was taken.
        """
        final = _finalize_answer(_strip_unverified_live_diff(content))
        if usage is not None:
            usage.append(_summarize_usage(usage_log))
        if claim_labels is not None:
            claim_labels.update(_parse_claim_labels(last_verify_response))
        if evidence is not None:
            evidence.extend(numbered_evidence)
        if verify_status is not None:
            verify_status.append("ok" if verify_called else ("failed" if verify_attempted else "not_run"))
        return final

    def _run_tool_call(
        tool_name: str, args: dict, iteration: int, forced: bool = False, reasoning: str | None = None
    ) -> str:
        """Thin wrapper around _dispatch_tool_call that records a trace
        entry when the caller asked for one (see ask()'s trace param) --
        kept separate from dispatch itself so every call path (model-
        initiated and safety-net forced) is traced uniformly in one place.

        Also the one seam every tool call funnels through, so it's the one
        place to catch a tool's own failure (a network timeout, a malformed
        upstream response, a subprocess error) and turn it into an
        observation the model can react to -- try something else, or note
        in the final answer that this couldn't be verified -- instead of an
        uncaught exception aborting the whole ask() call and losing
        everything already found this turn. Two specific instances of
        exactly this were already fixed one call site at a time (a
        malformed mail message, a bad agent-supplied dataset_id); this
        generalizes that same fix to every tool instead of waiting to hit
        the next one. db.session.rollback() mirrors the dataset_id fix's
        own reasoning: an aborted DB-level exception otherwise poisons
        every subsequent query in the same request, not just this one.
        """
        if on_event:
            # args/iteration are additive here (the live Research-activity
            # visualization derives its route map's branch/merge points from
            # iteration, and each node's "Scope" from args) -- observation/
            # errored aren't known yet at this point (dispatch hasn't run),
            # so a live step is only ever a partial preview of the same
            # shape `trace` below actually persists; the UI re-syncs to the
            # full trace once ask() returns.
            on_event({"stage": "tool_call", "tool": tool_name, "forced": forced, "args": args, "iteration": iteration})
        errored = False
        try:
            observation = _dispatch_tool_call(tool_name, args, iteration)
        except Exception as exc:
            from extensions.ext_database import db

            db.session.rollback()
            errored = True
            observation = (
                f"{tool_name} failed: {type(exc).__name__}: {exc}. "
                "Try a different tool or approach, or note in the final answer that this couldn't be verified."
            )
            if verbose:
                traceback.print_exc()
        if trace is not None:
            trace.append(
                {
                    "tool": tool_name,
                    "args": args,
                    "iteration": iteration,
                    "forced": forced,
                    "errored": errored,
                    "observation_preview": (observation[:400] + " …") if len(observation) > 400 else observation,
                    # The model's own one-sentence rationale for this specific
                    # call (agent_skill.md asks for one before every tool
                    # call) -- previously only ever sent live via on_event's
                    # "reasoning" stage, never persisted here, so Research
                    # activity's reasoning lines vanished the moment a
                    # session was reopened (fresh page load, no live SSE
                    # stream to replay them from) even though the "✓ Tool
                    # Name" checklist itself survived via this same trace.
                    "reasoning": reasoning or None,
                }
            )
        return observation

    def _dispatch_tool_call(tool_name: str, args: dict, iteration: int) -> str:
        # Split across two statements to stay under the line-length limit;
        # ruff's FURB154 wants these merged, which would violate E501 instead.
        nonlocal mailarchive_called, last_evolution_call, verify_called, discovery_called  # noqa: FURB154
        nonlocal evolution_dataset_id_candidate, mailarchive_dataset_id_candidate
        nonlocal last_verify_response, verify_attempted

        if scoped_draft_name and tool_name != discovery_tool_name:
            # Deterministic scope enforcement, not a prompt request -- see
            # scoped_draft_name's own comment above for why. Two cases:
            # (1) a tool that only ever searches the WIDER landscape, no
            # matter what arguments it's given, is refused outright; (2) a
            # tool that takes a specific draft_name/rfc_number/identifier is
            # refused only when that argument names something other than
            # the one draft actually selected -- its own WG's minutes/ballot
            # history stays fully available (those tools take no such
            # argument at all, so they never hit this second check).
            if tool_name in _WIDE_SCOPE_TOOL_NAMES:
                return (
                    f"Not available for this question: it's scoped to {scoped_draft_name} only "
                    "(a specific draft was selected before asking, which rules out the wider "
                    f"RFC landscape). {tool_name} is a cross-RFC-landscape tool -- stay within "
                    "this draft's own text and its working group's mail/minutes instead."
                )
            candidate = (args.get("draft_name") or args.get("rfc_number") or args.get("identifier") or "").strip()
            if candidate:
                candidate_norm = re.sub(r"^rfc\s*", "", candidate.lower())
                scoped_rfc_norm = re.sub(r"^rfc\s*", "", (scoped_rfc_number or "").lower())
                matches_draft = candidate.lower() == scoped_draft_name.lower()
                matches_rfc = bool(scoped_rfc_number) and candidate_norm == scoped_rfc_norm
                if not (matches_draft or matches_rfc):
                    return (
                        f"Not available for this question: it's scoped to {scoped_draft_name} only, "
                        f"not {candidate!r}. A specific draft was selected before asking -- stay "
                        "within it rather than following this to a different draft or RFC."
                    )

        if tool_name == discovery_tool_name:
            discovery_called = True
            # include_local_source_lines=not draft: when a draft hint was
            # already given (resolved earlier, real dataset or local-only),
            # the model doesn't need the full local-sources listing for
            # every OTHER source in the deployment too -- confirmed live,
            # with ~300 accumulated local sources this alone cost ~600 live
            # Datatracker round trips PER discovery call (the agent called
            # it twice in one run), bloating context with hundreds of
            # unrelated drafts and contributing to that run's eventual LLM
            # response timeouts, independent of how narrow the actual
            # question was.
            #
            # summarize_local_sources=True (the no-draft/"panorama question"
            # case, where include_local_source_lines is True): at 8,375
            # accumulated local sources, the full per-draft enumeration this
            # used to do unconditionally took 8+ minutes and produced a
            # ~280,000-token observation that outright overflowed a
            # 262k-context model's very next prompt -- confirmed live. The
            # model still finds the right local source by guessing its
            # draft/WG name directly (confirmed live across two real runs),
            # so a cheap count + guidance line is enough signal here.
            catalog_text, catalog = _list_available_corpora(
                viewer_account_id, include_local_source_lines=not draft, summarize_local_sources=not draft
            )
            if verbose:
                print(f"[iter {iteration}] {tool_name}", file=sys.stderr)
            if len(catalog) == 1:
                if not evolution_dataset_id_candidate:
                    evolution_dataset_id_candidate = catalog[0]["evolution_dataset_id"]
                if not mailarchive_dataset_id_candidate and catalog[0]["mailarchive_dataset_id"]:
                    mailarchive_dataset_id_candidate = catalog[0]["mailarchive_dataset_id"]
            evidence_log.append(catalog_text)
            return catalog_text

        if tool_name in (evolution_tool_name, mailarchive_tool_name):
            is_mailarchive = tool_name == mailarchive_tool_name
            dataset_id = args.get("dataset_id") or (
                mailarchive_dataset_id_candidate if is_mailarchive else evolution_dataset_id_candidate
            )
            if not dataset_id:
                return f"No dataset_id given and none known yet -- call {discovery_tool_name} first."
            dataset = _get_dataset(dataset_id)
            if not dataset:
                return f"No dataset found with id {dataset_id!r}."
            refined_query = args.get("query", query)
            top_k = mail_top_k if is_mailarchive else 5
            if verbose:
                print(
                    f"[iter {iteration}] {tool_name} dataset_id={dataset_id!r} query={refined_query!r}",
                    file=sys.stderr,
                )
            hits = _retrieve(dataset, refined_query, top_k=top_k)
            # Global, ever-increasing start rather than each call restarting
            # at 1 -- otherwise "[1]" from this search and "[1]" from an
            # earlier one would both appear in the model's own answer text
            # meaning two different things, with nothing to tell them apart.
            citation_start = len(numbered_evidence) + 1
            if is_mailarchive:
                observation = _format_hits(hits, start=citation_start)
                mailarchive_called = True
                mailarchive_dataset_id_candidate = dataset_id
            else:
                observation, citations = _format_evolution_hits(hits, start=citation_start)
                evolution_citations.extend(citations)
                last_evolution_call = (refined_query, observation)
                evolution_dataset_id_candidate = dataset_id
            kind = "mail" if is_mailarchive else "evolution"
            numbered_evidence.extend({"text": h, "kind": kind} for h in hits)
            evidence_log.append(observation)
            return observation

        if tool_name == fetch_draft_tool_name:
            draft_name = args.get("draft_name", "")
            revision = args.get("revision", "")
            fetch_query = args.get("query")
            if verbose:
                print(
                    f"[iter {iteration}] {tool_name} draft={draft_name!r} rev={revision!r} query={fetch_query!r}",
                    file=sys.stderr,
                )
            citation_start = len(numbered_evidence) + 1
            observation = _fetch_draft_text(draft_name, revision, fetch_query)
            if _has_evidence(observation, ("Could not fetch", "No paragraph containing all of")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "draft"})
            evidence_log.append(observation)
            return observation

        if tool_name == fetch_rfc_tool_name:
            rfc_number = args.get("rfc_number", "")
            fetch_query = args.get("query")
            if verbose:
                print(f"[iter {iteration}] {tool_name} rfc={rfc_number!r} query={fetch_query!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _fetch_rfc_text(rfc_number, fetch_query)
            if _has_evidence(observation, ("Could not fetch", "No paragraph containing all of")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "rfc"})
            evidence_log.append(observation)
            return observation

        if tool_name == diff_revisions_tool_name:
            draft_name = args.get("draft_name", "")
            from_revision = args.get("from_revision", "")
            to_revision = args.get("to_revision", "")
            diff_query = args.get("query")
            if verbose:
                print(
                    f"[iter {iteration}] {tool_name} draft={draft_name!r} "
                    f"from={from_revision!r} to={to_revision!r} query={diff_query!r}",
                    file=sys.stderr,
                )
            observation = _diff_draft_revisions(draft_name, from_revision, to_revision, diff_query)
            evidence_log.append(observation)
            return observation

        if tool_name == cite_diff_tool_name:
            draft_name = args.get("draft_name", "")
            from_revision = args.get("from_revision", "")
            to_revision = args.get("to_revision", "")
            cite_query = args.get("query")
            if verbose:
                print(
                    f"[iter {iteration}] {tool_name} draft={draft_name!r} "
                    f"from={from_revision!r} to={to_revision!r} query={cite_query!r}",
                    file=sys.stderr,
                )
            # Not appended to evidence_log: this is a citation URL to embed
            # in the final answer, not evidence to fact-check claims against.
            return _cite_iddiff_url(draft_name, from_revision, to_revision, cite_query)

        if tool_name == verify_tool_name:
            draft_answer = args.get("draft_answer", "")
            if verbose:
                print(f"[iter {iteration}] {tool_name} draft_answer_len={len(draft_answer)}", file=sys.stderr)
            verify_attempted = True
            last_verify_response = _verify_answer(draft_answer, evidence_log, model_instance, usage_sink=usage_log)
            # Only a real VERDICT line counts as verified -- confirmed live
            # that a call dispatched fine but the verifier itself then
            # failed outright (two gpt.uio.no timeouts in a row on one
            # real question) used to still set verify_called = True here
            # unconditionally, on dispatch rather than success, so the
            # safety net below never got a chance to retry it and the
            # answer shipped with every citation unclassified -- see
            # _VERIFY_VERDICT_RE's own comment for the three cases this
            # tells apart.
            if _VERIFY_VERDICT_RE.search(last_verify_response):
                verify_called = True
            return last_verify_response

        if tool_name == minutes_tool_name:
            wg = args.get("wg", "")
            minutes_query = args.get("query", "")
            if verbose:
                print(f"[iter {iteration}] {tool_name} wg={wg!r} query={minutes_query!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _search_wg_minutes(wg, minutes_query)
            if _has_evidence(observation, ("No minutes downloaded locally", "-- no match for")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "minutes"})
            evidence_log.append(observation)
            return observation

        if tool_name == rfc_relations_tool_name:
            rfc_number = args.get("rfc_number", "")
            if verbose:
                print(f"[iter {iteration}] {tool_name} rfc={rfc_number!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _get_rfc_relations(rfc_number)
            if _has_evidence(observation, ("Could not look up relations", "stands alone in that graph")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "rfc"})
            evidence_log.append(observation)
            return observation

        if tool_name == rfc_family_tool_name:
            rfc_number = args.get("rfc_number", "")
            if verbose:
                print(f"[iter {iteration}] {tool_name} rfc={rfc_number!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _find_related_rfc_family(rfc_number)
            if _has_evidence(observation, ("Could not look up the RFC family", "No related-RFC family found")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "rfc"})
            evidence_log.append(observation)
            return observation

        if tool_name == iesg_ballot_tool_name:
            draft_name = args.get("draft_name", "")
            ballot_query = args.get("query")
            if verbose:
                print(f"[iter {iteration}] {tool_name} draft={draft_name!r} query={ballot_query!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _get_iesg_ballot_comments(draft_name, ballot_query)
            if _has_evidence(
                observation, ("Could not fetch IESG ballot comments", "No IESG ballot discuss/comment text found")
            ):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "iesg_ballot"})
            evidence_log.append(observation)
            return observation

        if tool_name == rfc_bm25_search_tool_name:
            search_query = args.get("query", "")
            scope = args.get("scope") or "title_abstract"
            top_k = args.get("top_k") or 10
            if verbose:
                print(f"[iter {iteration}] {tool_name} query={search_query!r} scope={scope!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _search_rfc_corpus_bm25(search_query, scope, top_k)
            if _has_evidence(observation, ("BM25 search failed", "No RFCs matched")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "rfc"})
            evidence_log.append(observation)
            return observation

        if tool_name == rfc_semantic_search_tool_name:
            search_query = args.get("query", "")
            top_k = args.get("top_k") or 10
            if verbose:
                print(f"[iter {iteration}] {tool_name} query={search_query!r}", file=sys.stderr)
            citation_start = len(numbered_evidence) + 1
            observation = _find_similar_rfcs_by_meaning(search_query, top_k)
            if _has_evidence(observation, ("Semantic search failed", "No RFCs found for")):
                observation = f"[{citation_start}] {observation}"
                numbered_evidence.append({"text": observation, "kind": "rfc"})
            evidence_log.append(observation)
            return observation

        if tool_name in (local_draft_search_tool_name, local_mail_search_tool_name):
            local_draft_name = args.get("draft_name", "")
            search_query = args.get("query", "")
            top_k = args.get("top_k") or 5
            scope = "content" if tool_name == local_draft_search_tool_name else "mail"
            if verbose:
                print(
                    f"[iter {iteration}] {tool_name} draft={local_draft_name!r} query={search_query!r}",
                    file=sys.stderr,
                )
            citation_start = len(numbered_evidence) + 1
            observation, hits = _search_local_source(
                local_draft_name, search_query, top_k, start=citation_start, wg_cache=wg_resolution_cache, scope=scope
            )
            numbered_evidence.extend(hits)
            evidence_log.append(observation)
            return observation

        if tool_name == add_local_source_tool_name:
            identifier = args.get("identifier", "")
            if verbose:
                print(f"[iter {iteration}] {tool_name} identifier={identifier!r}", file=sys.stderr)
            observation = _add_local_source(identifier, owner_account_id=viewer_account_id)
            evidence_log.append(observation)
            return observation

        return f"there is no tool named {tool_name}"

    def _force_tool_call(tool_name: str, args: dict, content: str, iteration: int) -> None:
        observation = _run_tool_call(tool_name, args, iteration, forced=True, reasoning=content.strip() or None)
        forced_call_id = str(uuid.uuid4())
        prompt_messages.append(
            AssistantPromptMessage(
                content=content,
                tool_calls=[
                    AssistantPromptMessage.ToolCall(
                        id=forced_call_id,
                        type="function",
                        function=AssistantPromptMessage.ToolCall.ToolCallFunction(
                            name=tool_name, arguments=json.dumps(args)
                        ),
                    )
                ],
            )
        )
        prompt_messages.append(ToolPromptMessage(content=observation, tool_call_id=forced_call_id, name=tool_name))

    effective_max_iterations = max_iterations or _MAX_ITERATIONS
    for iteration in range(1, effective_max_iterations + 1):
        # Three forced safety-net rounds are budgeted in _MAX_ITERATIONS; after
        # all floors are satisfied, or once the model does everything on its
        # own, tool-free rounds are forced to guarantee termination.
        is_last = iteration == effective_max_iterations
        # Whether any of the three safety nets below would still fire if the
        # model stopped calling tools right now -- same three conditions as
        # the "if not tool_calls" branch's own checks, kept in sync with
        # them rather than factored out, since the real checks there are
        # what actually forces the tool call and must stay the source of
        # truth. Recomputed every iteration since these inputs (the
        # candidates, verify_called) change as the loop runs.
        needs_safety_net = (
            (
                not evolution_dataset_id_candidate
                and not mailarchive_dataset_id_candidate
                and not (discovery_called or discovery_forced)
                and not verify_called
            )
            or (not (mailarchive_called or mailarchive_forced) and mailarchive_dataset_id_candidate)
            or not verify_called
        )
        # See _SAFETY_NET_RESERVE's own comment: a model that keeps calling
        # tools every round never naturally reaches the branch the safety
        # nets live in, so the last few rounds withhold tools too -- same
        # mechanism as is_last, just not claiming to be the absolute final
        # round, so a net can still fire and `continue` into a later
        # reserved round rather than everything being crammed into one.
        reserved = (not is_last) and needs_safety_net and iteration > effective_max_iterations - _SAFETY_NET_RESERVE
        if cancel_event is not None and cancel_event.is_set():
            return _finish(f"Cancelled by user after {iteration - 1} step(s).")
        if on_event:
            on_event({"stage": "thinking"})
        # is_last/reserved drop `tools` to [] alone to force a stop, but a
        # weaker model (confirmed live: Haiku 4.5) can read the empty tool
        # list as "no results this round" rather than "no tools exist
        # anymore" and respond with more search narration instead of an
        # answer. Spelling it out here as an explicit message removes that
        # ambiguity rather than relying on every model to infer it from an
        # empty list.
        call_messages = prompt_messages
        if is_last:
            call_messages = [
                *prompt_messages,
                UserPromptMessage(
                    content=(
                        "You have no more tool calls available -- this is your final turn. "
                        "Do not describe a search you would run; write your complete answer to "
                        "the original question now, using only the evidence already gathered above."
                    )
                ),
            ]
        elif reserved:
            call_messages = [
                *prompt_messages,
                UserPromptMessage(
                    content=(
                        "No tool calls are available this round -- write your best complete answer "
                        "to the original question now, using only the evidence already gathered "
                        "above. Do not describe a search you would run; you may get a chance to "
                        "revise after a fact-check."
                    )
                ),
            ]
        result = _invoke_llm_with_retry(
            model_instance,
            usage_sink=usage_log,
            prompt_messages=call_messages,
            # top_p omitted: some model providers (e.g. Anthropic's newer
            # Claude models) reject a request that sets both temperature
            # and top_p, and top_p=1 was a no-op default anyway. max_tokens
            # is NOT set here -- see _invoke_llm_with_retry's own comment
            # on _OLLAMA_PROVIDER for why that has to be scoped to Ollama
            # only, not every provider's call -- confirmed live that an
            # unconditional 1500 cap starved a completely different
            # provider's reasoning model of the budget it needed to answer
            # at all (its own <think> block alone used up the whole cap).
            model_parameters={"temperature": 0.3},
            tools=[] if (is_last or reserved) else tools,
            stop=[],
            stream=False,
        )
        message = result.message
        content = message.content if isinstance(message.content, str) else str(message.content or "")
        # Guards against a provider/model returning a tool call whose
        # function name isn't one of OUR registered tools at all --
        # confirmed live (Mistral via an openai_api_compatible endpoint)
        # that it can emit a "tool call" whose name is garbage (seen live:
        # a bare comma-separated list of citation numbers, presumably a
        # formatting slip while it was reasoning about citations). Blindly
        # replaying that into prompt_messages crashes every subsequent
        # iteration identically -- the provider's own function-name
        # pattern validation rejects the WHOLE request once it's embedded
        # in history, deterministically, not a transient error, so a retry
        # loop can't recover from it either. Dropped here and treated the
        # same as the model not calling a tool at all this round, instead
        # of permanently corrupting the rest of this run over one bad call.
        valid_tool_names = {t.name for t in tools}
        tool_calls = [tc for tc in (message.tool_calls or []) if tc.function.name in valid_tool_names]

        if not tool_calls:
            if is_last:
                return _finish(content)

            if (
                not evolution_dataset_id_candidate
                and not mailarchive_dataset_id_candidate
                and not (discovery_called or discovery_forced)
                and not verify_called
            ):
                # Safety net #0: nothing known yet and discovery never ran --
                # force it so the mailarchive floor below has a candidate to
                # use. No-op once a CLI hint or a prior discovery call has
                # already populated a candidate.
                #
                # The `not verify_called` guard: confirmed live (Panorama,
                # an RFC-relationship question with no draft/dataset context
                # at all) that without it, a model which legitimately never
                # needed discovery -- it answered entirely via
                # get_rfc_relations/find_related_rfc_family/
                # search_rfc_corpus_bm25 and already ran verify_answer --
                # still got a discovery call forced on it AFTER verification,
                # out of order and by then pointless. That forced call
                # wasn't just wasted: the very next LLM invocation failed
                # with a generic, reproducible provider error every retry
                # (not transient -- same failure 3/3 times), strongly
                # suggesting the late, out-of-order forced call corrupted
                # the conversation state the provider expected. Once
                # verify_answer has already run, the answer is already
                # substantiated by whatever tools the model actually used --
                # forcing discovery that late can only break things, not
                # improve the answer.
                discovery_forced = True
                if verbose:
                    print(f"[forced] {discovery_tool_name}", file=sys.stderr)
                _force_tool_call(discovery_tool_name, {}, content, iteration)
                continue

            if not (mailarchive_called or mailarchive_forced) and mailarchive_dataset_id_candidate:
                # Safety net #1: never let a final answer through without at
                # least one mailarchive search having happened, when we
                # actually know which dataset that would even be -- forcing
                # a guess would be worse than not forcing at all.
                mailarchive_forced = True
                mail_query = f"{query}\n\n{last_evolution_call[1]}" if last_evolution_call else query
                if verbose:
                    print(
                        f"[forced] {mailarchive_tool_name} dataset_id={mailarchive_dataset_id_candidate!r} "
                        f"query={mail_query!r}",
                        file=sys.stderr,
                    )
                _force_tool_call(
                    mailarchive_tool_name,
                    {"dataset_id": mailarchive_dataset_id_candidate, "query": mail_query},
                    content,
                    iteration,
                )
                continue

            if not verify_called:
                # Safety net #2: never let a final answer through without at
                # least one verify_answer pass that actually succeeded --
                # deliberately checks verify_called, not verify_forced, so
                # a prior attempt that was forced but then failed (a
                # network error, not a rejection) gets retried here instead
                # of being accepted as done forever. Each retry still costs
                # a real iteration, so this is naturally bounded by
                # _SAFETY_NET_RESERVE/the overall budget, not unbounded.
                verify_forced = True
                if verbose:
                    print(f"[forced] {verify_tool_name}", file=sys.stderr)
                _force_tool_call(verify_tool_name, {"draft_answer": content}, content, iteration)
                continue

            return _finish(content)

        # agent_skill.md asks the model for a one-sentence rationale alongside
        # each tool call -- surface it live rather than only the fixed
        # "Using: <tool>" status label, so the stream shows actual reasoning
        # instead of a canned progress indicator.
        if content.strip() and on_event:
            on_event({"stage": "reasoning", "message": content.strip()})

        assistant_msg = AssistantPromptMessage(content=content, tool_calls=tool_calls)
        prompt_messages.append(assistant_msg)

        for tool_call in tool_calls:
            try:
                args = json.loads(tool_call.function.arguments) if tool_call.function.arguments else {}
            except json.JSONDecodeError:
                args = {}
            observation = _run_tool_call(tool_call.function.name, args, iteration, reasoning=content.strip() or None)
            prompt_messages.append(
                ToolPromptMessage(content=observation, tool_call_id=tool_call.id, name=tool_call.function.name)
            )

    # Ran out of iterations while the model still wanted to call tools; the
    # final iteration above was forced tool-free, so `content` holds its answer.
    return _finish(content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--query", required=True, help="the question to ask")
    parser.add_argument("--dataset", default=None, help="mailarchive dataset id (omit to let the agent discover it)")
    parser.add_argument(
        "--evolution-dataset", default=None, help="evolution/decision dataset id (omit to let the agent discover it)"
    )
    parser.add_argument(
        "--draft",
        default=None,
        help=(
            "which draft this question is about -- draft name, RFC number (e.g. '8205' or 'RFC 8205'), "
            "or WG acronym. A human-friendly alternative to --dataset/--evolution-dataset; ignored if both "
            "of those are given. Omit to let the agent discover it from the question itself."
        ),
    )
    parser.add_argument(
        "--model", default=_DEFAULT_MODEL_NAME, help="omit to use the tenant's own configured default model"
    )
    parser.add_argument(
        "--model-provider",
        default=_DEFAULT_MODEL_PROVIDER,
        help="omit to use the tenant's own configured default model",
    )
    parser.add_argument("--mail-top-k", type=int, default=50)
    parser.add_argument(
        "--verbose", action="store_true", help="print each tool call (seeded and self-directed) to stderr"
    )
    args = parser.parse_args()

    _, app = create_app()
    with app.app_context():
        answer = ask(
            query=args.query,
            evolution_dataset_id=args.evolution_dataset,
            mailarchive_dataset_id=args.dataset,
            draft=args.draft,
            model_provider=args.model_provider,
            model_name=args.model,
            mail_top_k=args.mail_top_k,
            verbose=args.verbose,
        )
        print(answer)


if __name__ == "__main__":
    main()
