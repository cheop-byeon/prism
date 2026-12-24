"""Standalone local web UI for ask_decision_agent.py.

There is no way to test ask_decision_agent.py's actual behavior through
Dify's own Studio -- it bypasses Dify's AgentChatAppRunner entirely (see
ask_decision_agent.py's module docstring for why), so no app record, no
Studio configuration page, exists for it. Studio's agent-chat UI at
/app/<id>/configuration only ever shows sync_decision_agent.py's app,
which is a genuinely different, less capable implementation: 2 fixed
tools instead of 8, hard-wired to one draft, no discovery, no safety
nets, no citations. Testing through that page would show the OLD
behavior this whole effort moved away from, not the current one.

This is a deliberately small, separate Flask app -- not a new route
bolted onto the real Dify api service, which runs via gunicorn with no
hot reload (confirmed: FLASK_DEBUG=false), so new routes there would need
a container restart on every change. It reuses ask_decision_agent.py's
functions directly (same Dify app/DB context via app_factory.create_app())
but serves its own single HTML page and two small JSON endpoints.

Every tool ask_decision_agent.py has is hand-rolled and invisible to
Dify's own tool picker, since the whole agent loop bypasses Dify's
runner -- that's true of all eight of them equally, so the page states
it once (in the sidebar heading) instead of repeating it on every card.
What actually varies per tool is its description, and _TOOL_KIND below:
descriptions come from tool_summaries(), the same strings the model
itself sees when deciding whether to call a tool, so the page can never
drift from what the agent actually operates under.

Run (inside the api container, or via the ietf_ui docker-compose service
that wraps this same command with the right network/env/volumes):

    docker exec -w /app/api docker-api-1 python scripts/agentic_rag/serve_ui.py

Then open http://localhost:8765/ (or whatever port is mapped).
"""

# ruff: noqa: T201 -- stdout output is the point of a CLI tool

import gzip
import hashlib
import html
import os
import re
import sys
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, "/app/api")

# Lets this whole app be reverse-proxied under a path prefix (e.g. nginx
# serving it at https://domain/prism rather than its own subdomain) without
# a rebuild -- unset in local dev, where it's reached directly at the root.
_URL_PREFIX = os.environ.get("PRISM_URL_PREFIX", "").rstrip("/")

from app_factory import create_app
from libs.helper import RateLimiter

# Keyed by a per-request id handed to the client as the first SSE event (see
# _make_research_work) so a Stop button can actually halt the background
# thread ask() runs in -- not just close the client's own connection, which
# does nothing server-side (see ask()'s cancel_event docstring). Scoped to
# only the three research routes on purpose: _sse_stream is shared by many
# other routes in this file (mail sync, RFC graph, topic-pull, ...) that
# this change doesn't touch at all.
_ACTIVE_CANCEL_EVENTS: dict[str, threading.Event] = {}

# Research is the single expensive path now -- a multi-iteration agent loop,
# each iteration a real LLM call, always at the old Deep Dive/Panorama
# budget (there's no cheaper tier left to fall back to). Reuses Dify's own
# generic Redis sliding-window limiter (already used for things like
# password-reset throttling) rather than hand-rolling one; keyed per-account
# now that this route requires real login. 20/hour is a starting guess for a
# small-team internal tool, not a measured number.
_RESEARCH_RATE_LIMITER = RateLimiter(prefix="prism_research", max_attempts=20, time_window=3600)
# MCP tool calls are cheap lookups (no model), but one investigation in an
# assistant can make 10 to 30 of them, so the hourly allowance is generous.
_MCP_RATE_LIMITER = RateLimiter(prefix="prism_mcp", max_attempts=600, time_window=3600)
# Dynamic client registration needs no login, so it's limited per address.
_OAUTH_REGISTER_RATE_LIMITER = RateLimiter(prefix="prism_oauth_register", max_attempts=20, time_window=3600)

# Purely a visual grouping -- unlike the old uniform "custom" badge, this
# actually varies per tool. Descriptions themselves come from
# tool_summaries() at request time, not from a second hand-written copy here.
_TOOL_KIND = {
    "list_available_ietf_corpora": "discovery",
    "search_ietf_evolution_dataset": "retrieval",
    "search_ietf_mailarchive_dataset": "retrieval",
    "fetch_ietf_draft_text": "fetch",
    "fetch_ietf_rfc_text": "fetch",
    "diff_ietf_draft_revisions": "diff",
    "cite_iddiff_url": "diff",
    "verify_answer": "verify",
    "search_wg_minutes": "retrieval",
    "get_rfc_relations": "discovery",
    "find_related_rfc_family": "discovery",
    "search_rfc_corpus_bm25": "discovery",
    "find_similar_rfcs_by_meaning": "discovery",
    "get_iesg_ballot_comments": "retrieval",
    "search_local_drafts_rfc": "retrieval",
    "search_local_mailarchive": "retrieval",
    "add_local_source": "action",
}

# Two different questions were being flattened into one flat list: what
# domain a tool touches (_TOOL_KIND above) versus what ROLE it plays in the
# agent's reasoning. Every entry here is a genuine external capability
# (fetch/search/query something outside the model) except verify_answer,
# which is a guardrail -- it doesn't reach outside the conversation at all,
# it re-invokes the same LLM to audit the draft answer against evidence
# already retrieved. Grouping them separately in the UI says that
# distinction out loud instead of listing a grounding check next to
# "fetch RFC text" as if they were the same kind of thing.
_TOOL_GROUP = {
    "verify_answer": "guardrail",
}

# Tools with a safety-net floor (ask()'s _force_tool_call) that invokes
# them even if the model doesn't choose to -- not purely agent-driven, a
# hybrid with a hardcoded minimum. Surfaced in the UI so "how agentic is
# this really" has an honest answer instead of every tool looking equally
# optional.
_TOOL_FORCIBLE = {
    "list_available_ietf_corpora",
    "search_ietf_mailarchive_dataset",
    "verify_answer",
}

# What each tool actually touches outside this script, and a real (not
# fabricated) example call -- shown in the UI's second-level "Detail" panel,
# once someone's already expanded a tool and wants to know how it connects
# to the real world, not just what it does. Unlike _TOOL_KIND/description,
# there's no single-source-of-truth function for this (it's about the
# implementation's own HTTP calls/subprocess use, not the model-facing
# contract), so it's hand-maintained here -- update it if a tool's actual
# resource changes.
_TOOL_DETAILS = {
    "list_available_ietf_corpora": {
        "resource": (
            "IETF Datatracker API (datatracker.ietf.org) -- live lookup of each "
            "discovered draft's owning working group."
        ),
        "example": (
            "list_available_ietf_corpora()\n# -> catalog of every draft this instance has data for, with dataset ids"
        ),
    },
    "search_ietf_evolution_dataset": {
        "resource": (
            "Internal Dify dataset only -- this project's own precomputed "
            "section-level draft diffs, no external call at query time."
        ),
        "example": (
            'search_ietf_evolution_dataset(\n  dataset_id="cf4328a3-f10e-47f2-b7d6-ef4ad555bce7",\n'
            '  query="Safety of LEDBAT"\n)'
        ),
    },
    "search_ietf_mailarchive_dataset": {
        "resource": (
            "Internal Dify dataset only -- built from the WG's real mailing-list "
            "archive ahead of time, no external call at query time."
        ),
        "example": (
            'search_ietf_mailarchive_dataset(\n  dataset_id="cd7ef874-417e-45a6-a917-461e4cdf20c3",\n'
            '  query="An INIT_CWND of"\n)'
        ),
    },
    "fetch_ietf_draft_text": {
        "resource": "ietf.org draft archive (www.ietf.org/archive/id/) -- live fetch of the actual draft text.",
        "example": 'fetch_ietf_draft_text(\n  draft_name="draft-ietf-ledbat-congestion",\n  revision="09"\n)',
    },
    "fetch_ietf_rfc_text": {
        "resource": "RFC Editor (www.rfc-editor.org) -- live fetch of the final published spec.",
        "example": 'fetch_ietf_rfc_text(rfc_number="6817")',
    },
    "diff_ietf_draft_revisions": {
        "resource": (
            "iddiff (ietf-tools/iddiff on PyPI) -- the same independent diff tool "
            "IETF's own author-tools site runs, executed locally."
        ),
        "example": (
            'diff_ietf_draft_revisions(\n  draft_name="draft-ietf-ledbat-congestion",\n'
            '  from_revision="08",\n  to_revision="09"\n)'
        ),
    },
    "cite_iddiff_url": {
        "resource": (
            "author-tools.ietf.org/iddiff -- IETF's own hosted diff viewer; "
            "builds a real clickable URL, no local computation."
        ),
        "example": (
            'cite_iddiff_url(\n  draft_name="draft-ietf-ledbat-congestion",\n'
            '  from_revision="08",\n  to_revision="09"\n)\n'
            "# -> https://author-tools.ietf.org/iddiff?url1=draft-ietf-ledbat-congestion-08"
            "&url2=draft-ietf-ledbat-congestion-09&difftype=--html"
        ),
    },
    "verify_answer": {
        "resource": (
            "No external resource -- a second, fresh call to the same LLM, "
            "auditing the draft answer against evidence already retrieved."
        ),
        "example": "Runs automatically before every final answer; not something a user calls directly.",
    },
    "search_wg_minutes": {
        "resource": (
            "Local files only -- meeting minutes already pulled via the Sources tab's "
            '"Add sources" section, no external call at query time.'
        ),
        "example": 'search_wg_minutes(\n  wg="sidr",\n  query="Expire Time"\n)',
    },
    "get_rfc_relations": {
        "resource": (
            "IETF Datatracker API (datatracker.ietf.org) -- live lookup of an RFC's "
            "obsoletes/obsoleted-by and updates/updated-by relationships."
        ),
        "example": (
            'get_rfc_relations(rfc_number="4035")\n# -> obsoletes 9 earlier DNSSEC RFCs, updated by 7 later ones'
        ),
    },
    "find_related_rfc_family": {
        "resource": (
            "IETF Datatracker API (datatracker.ietf.org) -- citation graph + keyword lookup, "
            "several calls per invocation (all citing documents, then batched metadata)."
        ),
        "example": (
            'find_related_rfc_family(rfc_number="4035")\n'
            "# -> 11 DNSSEC-specific RFCs including RFC 9364 (the DNSSEC roadmap), out of 513 total citing docs"
        ),
    },
    "search_rfc_corpus_bm25": {
        "resource": (
            "Local BM25 index over the whole published RFC corpus (~9,930 RFCs' title+abstract, "
            "built once via build_rfc_corpus_index.py and cached to disk) -- no external call at "
            "query time. A 'full_text' scope also exists but needs its own separate, much larger "
            "one-time index build first."
        ),
        "example": (
            'search_rfc_corpus_bm25(query="RFC6378", top_k=8)\n'
            "# -> RFC7324, RFC5654, RFC6372, RFC5921... real MPLS-TP linear-protection relatives that\n"
            "# find_related_rfc_family missed entirely (its exact-keyword match required the literal\n"
            "# text \"PSC\" -- RFC 6378's own internal acronym -- in each candidate's title)"
        ),
    },
    "find_similar_rfcs_by_meaning": {
        "resource": (
            "Local embedding index (rfc-dralign-q8 via Ollama on the host machine, title+abstract "
            "for the whole corpus, built once via build_rfc_corpus_index.py) -- no external call at "
            "query time beyond embedding the query itself."
        ),
        "example": (
            'find_similar_rfcs_by_meaning(query="RFC6378", top_k=8)\n'
            "# -> ranks the corpus by meaning, not exact wording -- catches relatives that use\n"
            "# different terminology than either RFC 6378's own keywords or BM25's term overlap would"
        ),
    },
    "get_iesg_ballot_comments": {
        "resource": (
            "IETF Datatracker API (datatracker.ietf.org) -- the ballotpositiondocevent resource, "
            "which carries the actual DISCUSS/comment text a plain docevent listing doesn't expose."
        ),
        "example": (
            'get_iesg_ballot_comments(\n  draft_name="draft-ietf-sidr-bgpsec-protocol",\n'
            '  query="SKI"\n)\n# -> Stephen Farrell\'s DISCUSS questioning the hardcoded SHA-1 SKI length'
        ),
    },
    "search_local_drafts_rfc": {
        "resource": (
            "Local BM25 index built from one Sources-tab local source's own draft/RFC text only "
            "(services/local_source_index_service.py, scope='content'), built via the Sources tab's "
            '"Build index" button. No external call at query time; no real Dify dataset involved at '
            "all. Local equivalent of search_ietf_evolution_dataset -- tells you WHAT the spec says, "
            "not why."
        ),
        "example": (
            'search_local_drafts_rfc(\n  draft_name="draft-ietf-quic-transport",\n'
            '  query="stream priority"\n)\n# -> ranked draft/RFC text from that source\'s own local '
            "index"
        ),
    },
    "search_local_mailarchive": {
        "resource": (
            "Local BM25 index built from one Sources-tab local source's WG's threaded mail only "
            "(services/local_source_index_service.py, scope='mail'), built via the Sources tab's "
            '"Build index" button. No external call at query time; no real Dify dataset involved at '
            "all. Local equivalent of search_ietf_mailarchive_dataset -- this is where rationale "
            "actually lives. Scoped per working group, not per draft: indexing one draft's WG makes "
            "every other local draft in that same WG searchable here too."
        ),
        "example": (
            'search_local_mailarchive(\n  draft_name="draft-ietf-quic-transport",\n'
            '  query="stream priority"\n)\n# -> ranked mail threads from that WG\'s own local index, '
            'e.g. the "HTTP/3 with strict priorities" thread'
        ),
    },
    "add_local_source": {
        "resource": (
            "IETF Datatracker + ietf.org archive + WG mailing list, all live -- registers the source "
            "(IetfImportService.register_local_source), downloads every revision, its RFC, and its WG's "
            "mail (raw + threaded), then builds a local BM25 index over all of it. The only tool here "
            "that writes to disk or costs real time -- everything else is a read-only lookup."
        ),
        "example": (
            'add_local_source(identifier="4035")\n'
            "# -> resolves RFC4035 to draft-ietf-dnsext-dnssec-protocol, pulls its revisions + RFC + "
            "dnsext WG mail,\n# indexes all of it, ready for search_local_drafts_rfc/"
            "search_local_mailarchive in the same turn"
        ),
    },
}


def _tool_info() -> list[dict]:
    from scripts.agentic_rag.ask_decision_agent import tool_display_name, tool_summaries

    return [
        {
            **t,
            "kind": _TOOL_KIND.get(t["name"], "other"),
            "group": _TOOL_GROUP.get(t["name"], "capability"),
            "forced": t["name"] in _TOOL_FORCIBLE,
            "display_name": tool_display_name(t["name"]),
            **_TOOL_DETAILS.get(t["name"], {"resource": "", "example": ""}),
        }
        for t in tool_summaries()
    ]


_PAGE_HTML = (Path(__file__).parent / "serve_ui_template.html").read_text(encoding="utf-8")
_LOGIN_PAGE_TEMPLATE = (Path(__file__).parent / "login_template.html").read_text(encoding="utf-8")
# The public privacy notice (https://prism.uiocloud.no/privacy), also the
# privacy policy link on Google's sign-in consent screen. Static.
_PRIVACY_PAGE_HTML = (Path(__file__).parent / "privacy_template.html").read_text(encoding="utf-8")
# A separate, from-scratch page following the prism-spectrum mockup's own
# design system (po-shell/po-rail/po-viewtabs, its own --po-* palette) --
# deliberately not a variant of _PAGE_HTML, so the two never mix mid-
# migration (see commit reverting the earlier in-place attempt). Served on
# its own port (_SPECTRUM_PORT below) rather than a second route on 8765,
# so it's a genuinely separate page to open side by side, not a mode
# switch inside the existing one.
_SPECTRUM_PAGE_HTML = (Path(__file__).parent / "serve_ui_spectrum_template.html").read_text(encoding="utf-8")
_SPECTRUM_PORT = 8766


class IndexPage(StrEnum):
    """Which page `/` serves: spectrum to everyone; the classic page only to
    data admins -- it's an older, fuller maintenance view, not something
    self-service sign-ups should land on."""

    SPECTRUM = "spectrum"
    CLASSIC = "classic"
    CLASSIC_FORBIDDEN = "classic_forbidden"


def _resolve_index_page(server_port: str | None, is_data_admin: bool) -> IndexPage:
    if server_port == str(_SPECTRUM_PORT):
        return IndexPage.SPECTRUM
    return IndexPage.CLASSIC if is_data_admin else IndexPage.CLASSIC_FORBIDDEN


def _spectrum_home_url(url_prefix: str, scheme: str, hostname: str) -> str:
    """Where to send a non-admin who opened the classic page. Behind nginx
    (a URL prefix is set) spectrum's public path is /spectrum/ on the same
    origin; in local dev each page is its own port with no prefix."""
    if url_prefix:
        return "/spectrum/"
    return f"{scheme}://{hostname}:{_SPECTRUM_PORT}/"


# Resized/re-encoded from the original (1122x1402, 1.7MB) down to ~95KB --
# this loads on every visit to the login page, unauthenticated, so size
# matters here in a way it doesn't for the rest of this app.
_LOGIN_HERO_JPEG = (Path(__file__).parent / "prism_hero.jpg").read_bytes()
# Every page's own <link rel="icon"> points here -- without one, a browser
# falls back to probing the bare domain's /favicon.ico, which (since
# neither this app nor nginx ever defined one) fell through to whatever
# the real Dify web console happens to serve there instead. A simple
# triangle in this app's own title-gradient colors (--po-accent ->
# --po-purple -> --po-cyan) reads as "a prism" even at 16x16.
_FAVICON_SVG = (Path(__file__).parent / "prism_favicon.svg").read_bytes()

# The richer "light through a prism" mark (same one used in login_template.html's
# hero/form-logo and serve_ui_template.html's nav) rendered as a standalone,
# portable SVG for transactional emails -- those templates (reset_password_mail_
# template_en-US.html et al.) need a real public <img src> URL, which can't use
# currentColor/CSS variables (there's no page CSS context for an email client to
# resolve them against), so the triangle's fill/stroke are hardcoded here for a
# light (not this app's own dark theme) background instead.
_PRISM_LOGO_EMAIL_SVG = (Path(__file__).parent / "prism_logo_email.svg").read_bytes()

# Standard 4-color Google "G" mark -- used on the login page's OAuth button.
# A neutral "institution" icon for the OpenID Connect button (Feide), rather
# than any organisation's logo.
_INSTITUTION_ICON_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true"><path d="M3 9l9-5 9 5"/><path d="M5 10v8M9.5 10v8M14.5 10v8M19 10v8"/>'
    '<path d="M3 20h18"/></svg>'
)

_GITHUB_ICON_SVG = (
    '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">'
    '<path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37'
    "-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33"
    ".66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21"
    " 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27"
    ".82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0"
    ' 0016 8c0-4.42-3.58-8-8-8z"/></svg>'
)

_GOOGLE_ICON_SVG = (
    '<svg viewBox="0 0 24 24">'
    '<path fill="#4285F4" d="M23.52 12.27c0-.85-.08-1.67-.22-2.45H12v4.63h6.46c-.28 1.5-1.13 2.77-2.4 3.62v3h3.88'
    'c2.27-2.09 3.58-5.17 3.58-8.8z"/>'
    '<path fill="#34A853" d="M12 24c3.24 0 5.96-1.07 7.95-2.9l-3.88-3c-1.08.72-2.45 1.15-4.07 1.15-3.13 0-5.78-2.11'
    '-6.73-4.96H1.27v3.1C3.25 21.3 7.31 24 12 24z"/>'
    '<path fill="#FBBC05" d="M5.27 14.29A7.2 7.2 0 0 1 4.86 12c0-.79.14-1.56.4-2.29v-3.1H1.27A11.99 11.99 0 0 0 0 12'
    'c0 1.94.46 3.77 1.27 5.39l4-3.1z"/>'
    '<path fill="#EA4335" d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.45-3.45C17.95 1.19 15.24 0 12 0 7.31 0 3.25 2.7 1.27'
    ' 6.61l4 3.1C6.22 6.86 8.87 4.75 12 4.75z"/>'
    "</svg>"
)


def _enabled_social_logins(config) -> list[tuple[str, str, str]]:
    """(provider, label, icon) for each sign-in provider that will actually
    work: social sign-in switched on (ENABLE_SOCIAL_OAUTH_LOGIN, without
    which Dify answers 403) and the provider's client configured. The
    OpenID Connect provider (Feide, for UiO and Norwegian universities)
    first, then GitHub, then Google."""
    if not config.ENABLE_SOCIAL_OAUTH_LOGIN:
        return []
    providers = []
    if config.OIDC_ISSUER and config.OIDC_CLIENT_ID and config.OIDC_CLIENT_SECRET:
        providers.append(("oidc", html.escape(config.OIDC_LABEL or "Feide"), _INSTITUTION_ICON_SVG))
    if config.GITHUB_CLIENT_ID and config.GITHUB_CLIENT_SECRET:
        providers.append(("github", "GitHub", _GITHUB_ICON_SVG))
    if config.GOOGLE_CLIENT_ID and config.GOOGLE_CLIENT_SECRET:
        providers.append(("google", "Google", _GOOGLE_ICON_SVG))
    return providers


def _render_login_page() -> str:
    """Fills in login_template.html's two placeholders:

    __API_BASE__: the real Dify api service's own base URL (NOT this
    standalone page's own server) -- CONSOLE_API_URL is meant to hold this
    but is unset in this dev environment (confirmed live), which would also
    break Google OAuth's own redirect_uri construction independent of
    Prism, so the fallback matters beyond just this page. Falls back to
    localhost:5001, the api container's actual published port (confirmed
    live via `docker port`).

    __SOCIAL_BUTTONS__: GitHub and Google sign-in buttons, only for those
    that will work (see _enabled_social_logins). They reuse Dify's own
    /console/api/oauth/login/<provider> flow as-is; nothing OAuth-related is
    reimplemented here.
    """
    from configs import dify_config

    api_base = dify_config.CONSOLE_API_URL or "http://localhost:5001"
    social_html = "".join(
        f'<a class="btn-google" data-oauth-provider="{provider}" '
        f'href="{api_base}/console/api/oauth/login/{provider}">{icon}Sign in with {label}</a>'
        for provider, label, icon in _enabled_social_logins(dify_config)
    )
    if social_html:
        social_html += '<div class="divider">or</div>'
    return (
        _LOGIN_PAGE_TEMPLATE.replace("__API_BASE__", api_base)
        .replace("__SOCIAL_BUTTONS__", social_html)
        .replace("__PRISM_URL_PREFIX__", _URL_PREFIX)
    )


def _render_index_page(account) -> str:
    """Fills in serve_ui_template.html's account-menu placeholders --
    per user direction after seeing the custom "My keys" modal: "we
    should not do anything extra here, but just reuse dify's UI and
    relevant functions." Dify's real Settings/Model Provider page
    already does credential management AND plugin installation/browsing
    together, better than anything worth hand-building here (confirmed
    live: it has its own "Install model providers" marketplace browser
    built in) -- so this links out to it directly instead.

    __API_BASE__: same fallback as _render_login_page, reused here for
    the account menu's real logout call (POST __API_BASE__/console/api/logout).

    __CONSOLE_WEB_URL__: the real Dify web console's own base URL --
    CONSOLE_WEB_URL defaults to localhost:3000 in this dev environment;
    ./dev/start-web is the actual, already-documented way to run it.
    Session cookies aren't port-scoped (confirmed live: opening it in the
    same browser landed already logged in, no separate sign-in), so
    "Settings" opens straight into Model Provider with no extra login
    step. Dify's own route for that page is /integrations/model-provider
    (web/app/components/plugins/plugin-routes.ts); the older
    /apps?action=showSettings&tab=provider modal no longer opens it.

    __ACCOUNT_EMAIL__ / __ACCOUNT_INITIAL__: shown in the account menu,
    matching what Dify's own header shows under the account name.
    """
    from configs import dify_config

    api_base = dify_config.CONSOLE_API_URL or "http://localhost:5001"
    console_web_url = dify_config.CONSOLE_WEB_URL or "http://localhost:3000"
    initial = (account.email or "?")[0].upper()
    return (
        _PAGE_HTML.replace("__API_BASE__", api_base)
        .replace("__CONSOLE_WEB_URL__", console_web_url)
        .replace("__ACCOUNT_EMAIL__", account.email)
        .replace("__ACCOUNT_INITIAL__", initial)
        .replace("__PRISM_URL_PREFIX__", _URL_PREFIX)
    )


# The RFC Graph page's map and lineage views, vendored from rfc-atlas by
# dev/sync-rfc-atlas (see rfc_atlas/SOURCE.md). Held gzipped in memory and
# sent as-is to browsers that accept gzip, since nginx doesn't compress here.
# _ATLAS_VERSION is a content hash put in the asset URLs, so browsers can
# cache them indefinitely and still pick up a new sync straight away.
_ATLAS_DIR = Path(__file__).parent / "rfc_atlas"


def _load_atlas_assets(atlas_dir: Path) -> tuple[dict[str, tuple[bytes, str]], str]:
    script_path = atlas_dir / "atlas-embed.js"
    data_path = atlas_dir / "atlas-data.json.gz"
    if not (script_path.is_file() and data_path.is_file()):
        return {}, "missing"
    script = script_path.read_bytes()
    data_gz = data_path.read_bytes()
    assets = {
        "atlas-embed.js": (gzip.compress(script, mtime=0), "text/javascript; charset=utf-8"),
        "atlas-data.json": (data_gz, "application/json"),
    }
    version = hashlib.sha256(script + data_gz).hexdigest()[:12]
    return assets, version


_ATLAS_ASSETS, _ATLAS_VERSION = _load_atlas_assets(_ATLAS_DIR)


def _atlas_asset_response(name: str, accept_encoding: str) -> tuple[bytes, int, dict[str, str]]:
    asset = _ATLAS_ASSETS.get(name)
    if asset is None:
        return b"Not found", 404, {"Content-Type": "text/plain; charset=utf-8"}
    body, content_type = asset
    headers = {
        "Content-Type": content_type,
        "Cache-Control": "private, max-age=31536000, immutable",
        "Vary": "Accept-Encoding",
    }
    if "gzip" in accept_encoding.lower():
        headers["Content-Encoding"] = "gzip"
        return body, 200, headers
    return gzip.decompress(body), 200, headers


def _render_spectrum_page(account, is_data_admin: bool) -> str:
    """Same placeholder-fill as _render_index_page, against
    _SPECTRUM_PAGE_HTML instead -- kept as a separate function (not a
    parameter on _render_index_page) since the two pages' placeholder needs
    are expected to diverge as the spectrum page grows its own account/nav
    chrome.

    __ADMIN_ONLY_HIDDEN__ hides the Users nav entry and the Classic view
    link for non-admins at render time, so they never flash into view;
    the server still enforces both (/api/admin/* and the classic page
    itself refuse non-admins) -- this only keeps the UI from offering
    them."""
    from configs import dify_config

    api_base = dify_config.CONSOLE_API_URL or "http://localhost:5001"
    console_web_url = dify_config.CONSOLE_WEB_URL or "http://localhost:3000"
    initial = (account.email or "?")[0].upper()
    return (
        _SPECTRUM_PAGE_HTML.replace("__API_BASE__", api_base)
        .replace("__CONSOLE_WEB_URL__", console_web_url)
        .replace("__ACCOUNT_EMAIL__", account.email)
        .replace("__ACCOUNT_INITIAL__", initial)
        .replace("__PRISM_URL_PREFIX__", _URL_PREFIX)
        .replace("__ADMIN_ONLY_HIDDEN__", "" if is_data_admin else " hidden")
        .replace("__IS_DATA_ADMIN__", "true" if is_data_admin else "false")
        .replace("__ATLAS_VERSION__", _ATLAS_VERSION)
    )


# The whole-corpus obsoletes/updates graph takes ~2 minutes to build (a few
# dozen paginated relation fetches plus ~80 batched metadata lookups) but
# never changes within a container's lifetime -- cached here so only the
# first request pays that cost; every request after returns instantly.
_global_graph_cache: dict | None = None
# Guards the cache build itself -- without this, two requests landing
# during the same cold-start window (confirmed live: two browser tabs, or
# one tab's client-side retry after its own request looked stalled) each
# see _global_graph_cache as None and kick off their own independent ~2
# minute rebuild, doubling the Datatracker hammering and, worse, starving
# every *other* concurrent request's thread of the GIL badly enough to
# make an otherwise-instant endpoint (like /api/corpora/freshness) time
# out too. The second caller now just blocks on the lock and reuses
# whatever the first caller produces.
_global_graph_lock = threading.Lock()


def _sse_stream(app, work_fn):
    """Run work_fn(on_event) -> JSON-serializable result in a background
    thread, streaming every on_event(...) call plus the final result (or an
    error) to the browser as Server-Sent Events -- lets a synchronous,
    potentially slow function (an agent loop, a multi-lane LLM judgment
    pass) report live progress without becoming a generator itself.

    Runs in its own thread because Flask's dev server handles one request
    at a time by default; blocking synchronously here would make the whole
    UI unresponsive until work_fn finished, defeating the point of
    streaming. The thread needs its own app-context push since Flask's
    context is thread-local and doesn't cross into a manually spawned one.
    """
    import json
    import queue
    import threading

    from flask import Response

    events: queue.Queue = queue.Queue()
    done = object()

    def on_event(event: dict) -> None:
        events.put(("event", event))

    def runner() -> None:
        try:
            with app.app_context():
                result = work_fn(on_event)
            events.put(("result", result))
        except (SystemExit, Exception) as exc:
            from services.agentic_rag_session_service import OwnModelRequiredError

            if isinstance(exc, OwnModelRequiredError):
                # An expected, user-fixable state, not a crash: just say what to do.
                events.put(("error", str(exc)))
            else:
                traceback.print_exc()
                events.put(("error", f"{type(exc).__name__}: {exc}"))
        finally:
            events.put((done, None))

    threading.Thread(target=runner, daemon=True).start()

    def generate():
        while True:
            kind, payload = events.get()
            if kind is done:
                break
            if kind == "event":
                yield f"data: {json.dumps({'type': 'progress', **payload})}\n\n"
            elif kind == "result":
                yield f"data: {json.dumps({'type': 'result', 'data': payload})}\n\n"
            elif kind == "error":
                yield f"data: {json.dumps({'type': 'error', 'message': payload})}\n\n"

    return Response(generate(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


def _authenticate_console_request(request):
    """Replicates the "console"/"inner_api" branch of
    extensions.ext_login.load_user_from_request by hand.

    That loader only verifies a token when request.blueprint is "console" or
    "inner_api" (checked live) -- every route below is registered directly
    on the bare app with no blueprint at all (this is a small standalone
    Flask app, not a route bolted onto the real api service -- see this
    file's module docstring), so request.blueprint is always None here and
    none of that loader's branches ever fire. @login_required as-is would
    therefore reject every request regardless of a valid cookie.

    extract_access_token checks a cookie first, header second -- so a
    browser tab that's already logged into Dify's console sends the same
    cookie here (same host, just a different port; cookies aren't
    port-scoped) and this authenticates exactly like the real console does,
    without needing serve_ui.py's routes to live under that blueprint name.

    Returns the logged-in Account, or None if unauthenticated.
    """
    from werkzeug.exceptions import Unauthorized

    from extensions.ext_login import load_account
    from libs.passport import PassportService
    from libs.token import extract_access_token

    auth_token = extract_access_token(request)
    if not auth_token:
        return None
    try:
        decoded = PassportService().verify(auth_token)
    except Unauthorized:
        return None
    if decoded.get("token_source"):
        return None
    user_id = decoded.get("user_id")
    if not user_id:
        return None
    return load_account(user_id)


# Formerly gated every mail-sync/draft-download/local-sync/topic-pull route
# to members of one specific tenant (see _is_data_admin) -- replaced by real
# per-source ownership (IetfLocalSource.owner_account_id / Dataset.created_by,
# see IetfImportService.register_local_source and
# ask_decision_agent._discover_evolution_corpora): any logged-in account may
# now pull its own sources, own what it pulls, and choose whether to share
# it, the same way Sessions/Research already worked. /api/observability and
# everything under /api/admin/ (user list, ban/unban) remain gated here --
# org-wide visibility/control over every account, not one account's own
# data, so they stay restricted rather than opened to every self-service
# sign-up. /api/admin/ is a prefix, not an exact path, since its own
# sub-routes take a dynamic account_id segment (e.g. /api/admin/users/
# <id>/status) that can't be enumerated as fixed strings up front.
_DATA_ADMIN_ONLY_EXACT_PATHS = {
    "/api/observability",
}
_DATA_ADMIN_ONLY_PREFIXES = ("/api/admin/",)


def _is_data_admin_route(path: str) -> bool:
    return path in _DATA_ADMIN_ONLY_EXACT_PATHS or path.startswith(_DATA_ADMIN_ONLY_PREFIXES)


def _bearer_token(auth_header: str | None) -> str:
    """The credential in an `Authorization: Bearer ...` header, or ''."""
    if not auth_header or auth_header[:7].lower() != "bearer ":
        return ""
    return auth_header[7:].strip()


def _token_route(path: str, bearer: str) -> str:
    """How the login gate treats a request, by path and bearer credential.

    "mcp": the MCP endpoint, which takes a Prism access token and nothing
    else (never the login cookie). "token-elsewhere": a Prism access token
    sent anywhere else, refused, since a token only opens the MCP tools.
    "console": everything else, authenticated by the console login.
    """
    if path == "/mcp":
        return "mcp"
    if bearer.startswith(_PRISM_TOKEN_PREFIXES):
        return "token-elsewhere"
    return "console"


def _is_data_admin(account) -> bool:
    """Whether `account` is a genuine member of the tenant that owns the
    real IETF datasets -- NOT the account's own personal tenant, which
    every self-service sign-up gets automatically. ask_decision_agent.py's
    default tenant resolution (a dataset's real owner, or the first tenant
    in the DB) is unrelated to this check and to data-admin status either
    way; a personal tenant only ever comes into play as an opt-in
    bring-your-own-key override for model resolution specifically (see
    get_owned_tenant_id/get_own_model_instance), never for dataset
    access. Self-service sign-ups are never added as members of the real
    workspace, so this check excludes them by construction -- only
    accounts someone deliberately invited to it pass.
    """
    from extensions.ext_database import db
    from models.account import TenantAccountJoin
    from services.agentic_rag_session_service import get_data_tenant_id

    admin_tenant_id = get_data_tenant_id()
    return (
        db.session.query(TenantAccountJoin)
        .filter(
            TenantAccountJoin.tenant_id == admin_tenant_id,
            TenantAccountJoin.account_id == account.id,
        )
        .first()
        is not None
    )


_PUBLIC_PATHS = frozenset(
    {"/login", "/login-hero.jpg", "/favicon.svg", "/prism-logo-email.svg", "/api/signup", "/unsubscribe", "/privacy"}
)

# Personal access tokens, OAuth access tokens, OAuth refresh tokens. None of
# them opens anything but the MCP endpoint.
_PRISM_TOKEN_PREFIXES = ("prism_pat_", "prism_oat_", "prism_ort_")

# OAuth endpoints an app calls without the user's login cookie: discovery,
# registration, token exchange and revocation. /oauth/authorize is not one:
# that is where the user signs in and approves.
_OAUTH_PUBLIC_PATHS = frozenset({"/oauth/register", "/oauth/token", "/oauth/revoke"})


def _is_oauth_public_path(path: str) -> bool:
    return path in _OAUTH_PUBLIC_PATHS or path.startswith("/.well-known/")


def _oauth_urls(base: str) -> dict[str, str]:
    """Prism's OAuth and MCP addresses, from its public base URL (e.g.
    https://prism.uiocloud.no/prism, or http://localhost:8766 in dev).

    The discovery documents live at the host root, with the base's path
    appended (RFC 9728, RFC 8414), so nginx forwards those exact paths."""
    parts = urlsplit(base)
    origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    return {
        "issuer": base,
        "resource": f"{base}/mcp",
        "resource_metadata": f"{origin}/.well-known/oauth-protected-resource{path}/mcp",
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
    }


def _prism_public_base() -> str:
    """Prism's public base URL for the current request: what the OAuth
    documents name and what access tokens are bound to."""
    from flask import request

    from configs import dify_config

    return _public_base_url(_URL_PREFIX, dify_config.CONSOLE_WEB_URL, request.host_url)


def _with_query(uri: str, params: dict[str, str]) -> str:
    from urllib.parse import urlencode

    return uri + ("&" if "?" in uri else "?") + urlencode({k: v for k, v in params.items() if v})


def _render_consent_page(
    *, app_name: str, redirect_host: str, email: str, fields: dict[str, str], action: str, error: str | None = None
) -> str:
    """The page where a signed-in user allows an app (Claude, say) to use
    Prism for them. Without `fields`, it shows `error` and no form."""
    import html as html_lib

    esc = html_lib.escape
    if error is not None:
        body = f"<h1>Can't connect</h1><p>{esc(error)}</p>"
    else:
        hidden = "".join(f'<input type="hidden" name="{esc(k)}" value="{esc(v)}">' for k, v in fields.items())
        body = (
            f"<h1>Allow {esc(app_name)} to use Prism?</h1>"
            f"<p>It will look things up in Prism for you: RFC and draft text, RFC status, working-group mail and "
            f"Prism's research tools. It can only read. It can't change anything, and it uses none of your model "
            f"credits in Prism.</p>"
            f"<p class=meta>Signed in as <strong>{esc(email)}</strong><br>"
            f"You'll go back to <strong>{esc(redirect_host)}</strong></p>"
            f'<form method="post" action="{esc(action)}">{hidden}'
            f'<button type="submit" name="decision" value="allow">Allow</button>'
            f'<button type="submit" name="decision" value="deny" class=secondary>Cancel</button></form>'
            f"<p class=meta>You can disconnect it any time in Prism, under Connect an assistant.</p>"
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect to Prism</title><link rel="icon" type="image/svg+xml" href="{_URL_PREFIX}/favicon.svg">
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: light-dark(#f5f6ff, #0c1020); color: light-dark(#25284c, #eff1ff);
    padding: 20px; box-sizing: border-box; }}
  main {{ max-width: 460px; background: light-dark(#ffffff, #151b30); border: 1px solid light-dark(#dce0f4, #2d3656);
    border-radius: 14px; padding: 28px; }}
  h1 {{ font: 500 22px Georgia, serif; margin: 0 0 12px; }}
  p {{ font-size: 14px; line-height: 1.6; color: light-dark(#636987, #a5aecb); margin: 0 0 18px; }}
  p strong {{ color: light-dark(#25284c, #eff1ff); font-weight: 600; }}
  .meta {{ font-size: 13px; }}
  form {{ display: flex; gap: 10px; margin: 0 0 18px; }}
  button {{ background: linear-gradient(110deg, #6350ca, #a18af8); color: #fff; border: 0; border-radius: 7px;
    padding: 10px 18px; font-size: 14px; font-weight: 600; cursor: pointer; }}
  button.secondary {{ background: transparent; color: light-dark(#636987, #a5aecb);
    border: 1px solid light-dark(#dce0f4, #2d3656); }}
</style></head>
<body><main>{body}</main></body></html>"""


def _public_base_url(url_prefix: str, console_web_url: str | None, request_host_url: str) -> str:
    """Prism's public address, for links inside emails. Behind nginx (a URL
    prefix is set) Prism lives under CONSOLE_WEB_URL + prefix; in local dev
    it's whatever host and port the admin's own request came in on."""
    if url_prefix:
        return (console_web_url or request_host_url).rstrip("/") + url_prefix
    return request_host_url.rstrip("/")


def _render_unsubscribe_page(*, email: str | None, opted_out: bool, account_id: str, token: str) -> str:
    """The page an emailed unsubscribe link opens. Unsubscribing takes a
    button press (a POST), not just the link visit, so mail scanners that
    prefetch links can't unsubscribe someone by accident."""
    import html as html_lib

    if email is None:
        heading = "This link isn't valid"
        message = "It may be incomplete. Copy the whole link from the email and try again."
        form = ""
    else:
        heading = "You're unsubscribed" if opted_out else "Product updates from Prism"
        state = "won't" if opted_out else "will"
        message = (
            f"<strong>{html_lib.escape(email)}</strong> {state} receive emails about new Prism features. "
            "Service notices, such as planned maintenance, are still sent to every account."
        )
        action, label = ("resubscribe", "Resubscribe") if opted_out else ("unsubscribe", "Unsubscribe")
        form = (
            f'<form method="post"><input type="hidden" name="a" value="{html_lib.escape(account_id)}">'
            f'<input type="hidden" name="t" value="{html_lib.escape(token)}">'
            f'<input type="hidden" name="action" value="{action}">'
            f'<button type="submit">{label}</button></form>'
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Prism email preferences</title><link rel="icon" type="image/svg+xml" href="{_URL_PREFIX}/favicon.svg">
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background: light-dark(#f5f6ff, #0c1020); color: light-dark(#25284c, #eff1ff);
    padding: 20px; box-sizing: border-box; }}
  main {{ max-width: 440px; background: light-dark(#ffffff, #151b30); border: 1px solid light-dark(#dce0f4, #2d3656);
    border-radius: 14px; padding: 28px; }}
  h1 {{ font: 500 22px Georgia, serif; margin: 0 0 12px; }}
  p {{ font-size: 14px; line-height: 1.6; color: light-dark(#636987, #a5aecb); margin: 0 0 20px; }}
  p strong {{ color: light-dark(#25284c, #eff1ff); font-weight: 600; }}
  button {{ background: linear-gradient(110deg, #6350ca, #a18af8); color: #fff; border: 0; border-radius: 7px;
    padding: 10px 18px; font-size: 14px; font-weight: 600; cursor: pointer; }}
</style></head>
<body><main><h1>{heading}</h1><p>{message}</p>{form}</main></body></html>"""


def main() -> None:
    from flask import Response, g, jsonify, make_response, redirect, request

    _, app = create_app()

    @app.before_request
    def _require_console_login():
        # Normalized against _URL_PREFIX so every literal path check below
        # (and _DATA_ADMIN_ONLY_EXACT_PATHS/_is_data_admin_route) can keep
        # comparing against the app's own un-prefixed route names, regardless
        # of whatever path nginx is actually proxying this app under.
        path = request.path.removeprefix(_URL_PREFIX) or "/"
        # Must stay reachable while logged out, or nobody could ever reach
        # the form that logs them in (or the hero image it displays) --
        # everything else in this app is gated, these two routes are the
        # deliberate exception.
        # /unsubscribe is reached from an emailed link by people who may not
        # be logged in; it authenticates with the link's own signed token.
        if path in _PUBLIC_PATHS or _is_oauth_public_path(path):
            return None
        # The MCP endpoint takes a Prism access token and nothing else: an
        # assistant has no login cookie, and refusing the cookie here keeps a
        # web page in the user's browser from calling it on their behalf.
        # A token, in turn, opens nothing but this endpoint.
        bearer = _bearer_token(request.headers.get("Authorization"))
        route = _token_route(path, bearer)
        if route == "mcp":
            from services.prism_access_token_service import PrismAccessTokenService
            from services.prism_oauth_service import ACCESS_PREFIX, PrismOAuthService

            urls = _oauth_urls(_prism_public_base())
            if bearer.startswith(ACCESS_PREFIX):
                token_account = PrismOAuthService.authenticate(bearer, urls["resource"])
            else:
                token_account = PrismAccessTokenService.authenticate(bearer)
            if token_account is None:
                # resource_metadata tells an OAuth client where to start
                # signing in (RFC 9728); a token-based client just reads
                # the message.
                response = jsonify(
                    {"error": "A valid Prism access token is required. Create one in Prism under Connect an assistant."}
                )
                response.status_code = 401
                challenge = f'Bearer realm="Prism", resource_metadata="{urls["resource_metadata"]}"'
                if bearer:
                    challenge += ', error="invalid_token"'
                response.headers["WWW-Authenticate"] = challenge
                return response
            g.account = token_account
            return None
        if route == "token-elsewhere":
            return jsonify({"error": "Prism access tokens only work with the MCP endpoint."}), 403
        account = _authenticate_console_request(request)
        if account is None:
            if path == "/":
                return redirect(f"{_URL_PREFIX}/login")
            if path == "/oauth/authorize" and request.method == "GET":
                # Sign in, then come straight back to approve. /login is the
                # bare path on purpose: nginx serves the login page there and
                # its /prism/login redirect would drop the query string.
                from urllib.parse import quote

                return redirect("/login?next=" + quote(request.full_path, safe=""))
            return jsonify({"error": "Log in to Dify's console first."}), 401
        g.account = account
        if _is_data_admin_route(path) and not _is_data_admin(account):
            return jsonify({"error": "This action is restricted to data maintainers."}), 403

    @app.route(f"{_URL_PREFIX}/login", methods=["GET"])
    def login_page():
        # Already signed in (e.g. back from GitHub, or an old tab): go on to
        # where the sign-in was for, instead of showing the form again.
        if _authenticate_console_request(request) is not None:
            next_path = request.args.get("next") or ""
            if next_path.startswith(f"{_URL_PREFIX}/oauth/authorize?"):
                return redirect(next_path)
            return redirect(f"{_URL_PREFIX}/")
        return _render_login_page()

    @app.route(f"{_URL_PREFIX}/login-hero.jpg", methods=["GET"])
    def login_hero():
        return _LOGIN_HERO_JPEG, 200, {"Content-Type": "image/jpeg", "Cache-Control": "public, max-age=86400"}

    @app.route(f"{_URL_PREFIX}/favicon.svg", methods=["GET"])
    def favicon():
        return _FAVICON_SVG, 200, {"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400"}

    @app.route(f"{_URL_PREFIX}/privacy", methods=["GET"])
    def privacy():
        headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "public, max-age=3600"}
        return _PRIVACY_PAGE_HTML, 200, headers

    @app.route(f"{_URL_PREFIX}/prism-logo-email.svg", methods=["GET"])
    def prism_logo_email():
        return _PRISM_LOGO_EMAIL_SVG, 200, {"Content-Type": "image/svg+xml", "Cache-Control": "public, max-age=86400"}

    @app.route(f"{_URL_PREFIX}/api/signup", methods=["POST"])
    def signup():
        """Finishes self-service account creation, gated on a verified
        email-register token -- the real send-code/verify-code steps
        (/console/api/email-register/send-email -> /validity) now have a
        working mail provider (Resend) and run directly from the login
        page's own JS against that real console API, exactly the same way
        this page's login form already calls /console/api/login directly.
        Only this final "actually create the account" step lives here,
        because it needs to end in Prism's own cookies, not a raw JSON
        token pair -- which is also why it isn't just a proxy to the real
        /console/api/email-register endpoint: that one returns
        token_pair.model_dump() as plain JSON with no Set-Cookie at all,
        and HttpOnly cookies (what set_access_token_to_cookie etc. actually
        set) can only ever be set by a Set-Cookie response header, never by
        client-side JS -- so finishing the login step server-side, in the
        same request that creates the account, is the only way to end up
        with real HttpOnly auth cookies rather than a weaker JS-writable
        substitute.

        `token` must be a reset_password-shaped... no -- an
        email_register-token whose stored phase is "register", i.e. one
        that has ALREADY passed /console/api/email-register/validity's own
        code check (that endpoint only mints a phase=register token after
        verifying the emailed code matches). This route re-validates that
        phase itself rather than trusting the client's say-so, exactly the
        same check /console/api/email-register's own final step makes.

        Still "replicates Dify's business logic, not reimplementing it":
        the account is created and logged in by the very same
        application service /console/api/email-register's own final step
        calls, never a hand-rolled account-creation path.
        """
        from constants.languages import languages
        from extensions.ext_application_services import application_services
        from libs.helper import extract_remote_ip
        from libs.password import valid_password
        from libs.token import set_access_token_to_cookie, set_csrf_token_to_cookie, set_refresh_token_to_cookie
        from services.account_errors import (
            AccountEmailAlreadyInUseError,
            AccountEmailDomainSuspendedError,
            AccountEmailFrozenError,
            EmailRegistrationSeatsLimitError,
            InvalidEmailRegistrationTokenError,
        )

        payload = request.get_json(silent=True) or {}
        token = (payload.get("token") or "").strip()
        password = payload.get("password") or ""
        password_confirm = payload.get("password_confirm") or ""

        if not token:
            return jsonify({"message": "Verify your email first."}), 400
        if password != password_confirm:
            return jsonify({"message": "The passwords do not match."}), 400
        try:
            valid_password(password)
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400

        try:
            token_pair = application_services().accounts.email_registration.register(
                remote_ip=extract_remote_ip(request),
                token=token,
                new_password=password,
                password_confirm=password_confirm,
                language=languages[0],
                timezone=None,
            )
        except InvalidEmailRegistrationTokenError:
            return jsonify({"message": "That verification code has expired -- request a new one."}), 400
        except AccountEmailAlreadyInUseError:
            return jsonify({"message": "A user with this email already exists."}), 400
        except AccountEmailFrozenError:
            return jsonify(
                {
                    "message": (
                        "This email was deleted within the past 30 days and is temporarily "
                        "unavailable for new account registration."
                    )
                }
            ), 400
        except AccountEmailDomainSuspendedError:
            return jsonify({"message": "Registration from this email domain is suspended."}), 400
        except EmailRegistrationSeatsLimitError:
            return jsonify({"message": "This workspace has no seats left for new accounts."}), 400

        response = make_response(jsonify({"result": "success"}))
        set_access_token_to_cookie(request, response, token_pair.access_token)
        set_refresh_token_to_cookie(request, response, token_pair.refresh_token)
        set_csrf_token_to_cookie(request, response, token_pair.csrf_token)
        return response

    @app.route(f"{_URL_PREFIX}/", methods=["GET"])
    def index():
        # Same app/routes bound to two ports (see main()) -- this is the one
        # place the two pages fork, rather than duplicating every /api/*
        # route under a second prefix.
        #
        # Deliberately keyed on the WSGI environ's SERVER_PORT, not
        # request.host: request.host reflects the HTTP Host header, which
        # nginx forwards UNCHANGED from the client's original request
        # (proxy_set_header Host $host in proxy.conf.template) regardless of
        # which internal port it actually proxied to -- confirmed live that
        # behind nginx, request.host is "prism.uiocloud.no" whether the
        # request came in through the :8765 (classic) or :8766 (spectrum)
        # location block, so a request.host check can never fork correctly
        # in production, only when a browser connects directly to a port in
        # local dev. SERVER_PORT is a WSGI-server-level fact (the actual
        # socket Werkzeug accepted this connection on) that a Host header
        # can't override, so it stays correct either way.
        is_data_admin = _is_data_admin(g.account)
        page = _resolve_index_page(request.environ.get("SERVER_PORT"), is_data_admin)
        if page is IndexPage.SPECTRUM:
            return _render_spectrum_page(g.account, is_data_admin=is_data_admin)
        if page is IndexPage.CLASSIC_FORBIDDEN:
            hostname = urlsplit(request.host_url).hostname or "localhost"
            return redirect(_spectrum_home_url(_URL_PREFIX, request.scheme, hostname))
        return _render_index_page(g.account)

    @app.route(f"{_URL_PREFIX}/api/models", methods=["GET"])
    def api_models():
        """Lists the VIEWING ACCOUNT's OWN actually-configured, active LLMs
        -- Dify is used here as a BYOK backend: every account is expected to
        configure its own models/API keys via Dify's real Settings/Model
        Provider service (/api/my-llm-credentials below), not to ride on the
        admin's own credentials. This was confirmed live as a real production
        bug: this route used to always list the admin tenant's own models to
        EVERY account regardless of who was asking, so a different account
        could see (and pick) a model it had no working credential for at
        all -- picking one then crashed deep in ask() with a confusing
        "Provider ... does not exist" once ModelManager tried to actually
        resolve that account's own (unconfigured) tenant. That crash wasn't
        the bug -- it was ask()'s tenant-scoping working exactly as intended
        (a non-admin account's query already never falls back to the admin's
        tenant/credentials, by design, via _resolve_fallback_tenant_id and
        get_own_model_instance, which every model call goes through). The actual
        bug was always in THIS listing, showing an account models it could
        never use. Sourcing the whole list from the viewer's own tenant
        fixes that: the admin's own account still sees exactly its own
        configured models (its own tenant IS admin_tenant_id), and every
        other account sees only what it has configured for itself -- an
        empty list until it configures something, never someone else's.

        "default" names ask()/decision_thread()'s actual fallback for THIS
        account -- its own tenant's Settings -> Model Provider -> System
        Model default. Looked up live here, not a hardcoded literal, so the
        picker always shows and pre-selects whatever model would actually
        run right now for this specific viewer.
        """
        from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
        from graphon.model_runtime.entities.model_entities import ModelType
        from services.agentic_rag_session_service import get_data_tenant_id, get_owned_tenant_id

        admin_tenant_id = get_data_tenant_id()
        # Every real account has exactly one owned tenant (its own workspace,
        # created alongside the account -- see create_account_and_tenant).
        # One without (only ever invited into others) has no models of its
        # own to list: never fall back to the data workspace's list, whose
        # keys it may not use.
        owned_tenant_id = get_owned_tenant_id(g.account)
        if not owned_tenant_id:
            return jsonify({"models": [], "default": {"provider": "", "model": ""}})

        provider_manager = create_plugin_provider_manager(tenant_id=owned_tenant_id)
        active_models = provider_manager.get_configurations(owned_tenant_id).get_models(
            model_type=ModelType.LLM, only_active=True
        )
        entries: dict[tuple[str, str], dict] = {
            (m.provider.provider, m.model): {
                "provider": m.provider.provider,
                "provider_label": m.provider.label.en_us,
                "model": m.model,
                "label": m.label.en_us,
                "byok": owned_tenant_id != admin_tenant_id,
            }
            for m in active_models
        }

        default_model_entity = provider_manager.get_default_model(tenant_id=owned_tenant_id, model_type=ModelType.LLM)
        default_entry = (
            {"provider": default_model_entity.provider.provider, "model": default_model_entity.model}
            if default_model_entity
            else {"provider": "", "model": ""}
        )

        return jsonify(
            {
                "models": list(entries.values()),
                "default": default_entry,
            }
        )

    @app.route(f"{_URL_PREFIX}/api/tools", methods=["GET"])
    def api_tools():
        return jsonify(_tool_info())

    @app.route(f"{_URL_PREFIX}/api/skills", methods=["GET"])
    def api_skills():
        from scripts.agentic_rag.ask_decision_agent import skill_texts

        return jsonify(skill_texts())

    @app.route(f"{_URL_PREFIX}/api/corpora", methods=["GET"])
    def api_corpora():
        from scripts.agentic_rag.ask_decision_agent import _list_available_corpora
        from services.ietf_import_service import IetfImportService

        try:
            # include_local_source_lines=False: this route only ever reads
            # `catalog` below, never the formatted text -- see that flag's
            # own docstring for why leaving it at its (ask()-oriented)
            # default made this single endpoint take 87s+ here.
            _text, catalog = _list_available_corpora(g.account.id, include_local_source_lines=False)
            # catalog only ever holds real Dify-dataset drafts (see
            # _list_available_corpora's own docstring -- local sources are
            # deliberately kept out of it since other callers rely on every
            # catalog entry carrying a real evolution_dataset_id). That's
            # correct for those callers, but it means the Draft picker
            # dropdown (this endpoint's only consumer) showed nothing but
            # the placeholder on a deployment like this one with zero real
            # datasets and hundreds of local-only sources -- so local
            # source names are listed here too, as their own field, rather
            # than folded into catalog.
            registered_names = {entry["draft_name"] for entry in catalog}
            local_names = [
                name for name in IetfImportService.list_local_source_names(g.account.id) if name not in registered_names
            ]
            # Resolved from the cached rfc-editor.org index (see
            # get_rfc_numbers_for_draft_names), not a live per-draft lookup --
            # this runs on every page load for potentially dozens of local
            # sources, so it has to stay cheap. A local source with no entry
            # here just hasn't been published as an RFC (or isn't in the
            # index yet), not a resolution failure.
            rfc_by_draft = IetfImportService.get_rfc_numbers_for_draft_names(local_names)
            local_sources = [{"draft_name": name, "rfc_number": rfc_by_draft.get(name)} for name in local_names]
            return jsonify({"catalog": catalog, "local_sources": local_sources})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/document-text", methods=["GET"])
    def api_document_text():
        """The Documents page's one real backend need: given an RFC number,
        draft name, or WG/topic hint, fetch that document's real text and
        return it pre-segmented into sections -- everything else on that
        page (the lookup itself, passage selection, "Explain this
        decision") is client-side against this one payload.
        """
        from scripts.agentic_rag.ask_decision_agent import resolve_document_text

        hint = (request.args.get("q") or "").strip()
        if not hint:
            return jsonify({"error": "q is required"}), 400
        try:
            result = resolve_document_text(hint)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500
        if result is None:
            return jsonify({"error": f"Couldn't find or fetch a document for {hint!r}."}), 404
        return jsonify(result)

    @app.route(f"{_URL_PREFIX}/api/corpora/stats", methods=["GET"])
    def api_corpora_stats():
        """Aggregate corpus-wide statistics for the Sources tab's stats
        panel -- RFC/draft counts, revisions per draft, WG mail coverage.

        Reads a small cache file (storage/ietf-downloads/index/_corpus_stats.json)
        rather than computing live: some per-WG mail index files are
        100MB+, and scanning all of them on every Sources page load would
        make this the slowest thing on the page for no benefit, since the
        corpus only changes when a bulk pull/index run happens, not on
        every request. Re-built by scripts/agentic_rag/build_corpus_stats.py,
        run manually after a bulk pull -- not on any automatic schedule.
        """
        import json
        from pathlib import Path

        cache_path = Path("/app/api/storage/ietf-downloads/index/_corpus_stats.json")
        if not cache_path.is_file():
            return jsonify({"available": False})
        try:
            stats = json.loads(cache_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            return jsonify({"available": False, "error": str(exc)})
        return jsonify({"available": True, **stats})

    @app.route(f"{_URL_PREFIX}/api/corpora/freshness", methods=["GET"])
    def api_corpora_freshness():
        """Per-corpus live state for the Corpora tab -- what the sidecar/
        Datatracker currently report, side by side with what's registered.
        Read-only: no download, no writing. Each per-corpus lookup is
        wrapped individually so one WG's sidecar hiccup doesn't blank the
        whole table.

        Also merges in locally-tracked sources (see IetfImportService.
        register_local_source): drafts added from this tab that don't have a
        Dify dataset yet, so they render as their own unit -- same mail-
        status/draft-relations facets as a real corpus, resolved live the
        same way, just flagged `is_local` so the frontend can add the
        raw-download actions a real corpus doesn't need (it already has an
        indexed dataset; a local source only has whatever's on disk).

        Pagination (page_size/offset) and filtering (q/kind) are opt-in via
        query params -- confirmed live that a full unpaginated fetch across
        ~45 registered+local entries takes 1-2 minutes (each local-only
        entry alone costs 2 live Datatracker calls just to resolve its own
        wg/rfc_number, on top of the per-entry mail/draft-relations lookups
        below), which is what actually made the Prism-Spectrum Sources page
        slow enough to prompt paging it. Omitting every one of these params
        reproduces the
        original unpaginated behavior exactly, so the classic page's own
        call site (which passes none) is unaffected. When page_size is
        given, the expensive local-only wg/rfc_number resolution itself
        also only runs for that page's entries -- slicing after building
        the enrichment rows would still pay that cost for every local
        source up front, defeating the point.
        """
        from scripts.agentic_rag.ask_decision_agent import _list_available_corpora
        from services.ietf_import_service import IetfImportService

        viewer_account_id = g.account.id
        try:
            # include_local_source_lines=False: this route does its own
            # separate, paginated local-source WG/rfc_number resolution
            # below (see this function's own docstring) -- the formatted
            # text _list_available_corpora would otherwise build here is
            # never read, just an extra ~87s of redundant live Datatracker
            # calls on top of the paginated work this route already does.
            _text, catalog = _list_available_corpora(viewer_account_id, include_local_source_lines=False)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

        registered_names = {entry["draft_name"] for entry in catalog}
        # Identity only at this point -- catalog entries already carry a
        # real rfc_number/wg with no live lookup; local-only entries defer
        # that live resolution until after paging/filtering below, since
        # it's the expensive part. is_owner is the same "does this account's
        # id match the recorded owner" check for both branches -- datasets
        # via Dataset.created_by (see _discover_evolution_corpora), local
        # sources via IetfLocalSource.owner_account_id -- surfaced so the
        # frontend only offers a share/unshare control to the real owner.
        identities = [
            {**entry, "is_local": False, "is_owner": entry["owner_account_id"] == viewer_account_id}
            for entry in catalog
        ]
        for draft_name in IetfImportService.list_local_source_names(viewer_account_id):
            if draft_name in registered_names:
                continue
            owner_info = IetfImportService.get_local_source_owner_info(draft_name) or {}
            identities.append(
                {
                    "draft_name": draft_name,
                    "is_local": True,
                    "owner_account_id": owner_info.get("owner_account_id"),
                    "shared": owner_info.get("shared", False),
                    "is_owner": owner_info.get("owner_account_id") == viewer_account_id,
                }
            )

        # has_wg_mail/wg_email_count/is_rfc from the cheap offline cache (see
        # build_corpus_stats.py), not the live per-entry resolution
        # _enrich() below does -- merged in here, before paging, so the
        # has_mail/is_rfc filter params below can act on the FULL list
        # rather than whatever one page _enrich() happens to touch, and so
        # the frontend's badges never have to wait on _enrich()'s live
        # calls. Missing cache (never built yet) just leaves every entry
        # unlabeled rather than erroring the whole route. Dataset entries
        # already carry a real rfc_number from the catalog (see this
        # route's own docstring) -- setdefault leaves that alone and only
        # fills it in for local-only entries, which don't.
        import json as _json

        draft_status_cache: dict[str, dict] = {}
        try:
            draft_status_cache = _json.loads(
                Path("/app/api/storage/ietf-downloads/index/_draft_status.json").read_text()
            )
        except (FileNotFoundError, _json.JSONDecodeError, OSError):
            pass
        for entry in identities:
            cached = draft_status_cache.get(entry["draft_name"])
            if cached:
                entry["has_wg_mail"] = cached["has_wg_mail"]
                entry["wg_email_count"] = cached["email_count"]
                entry.setdefault("wg", cached.get("wg"))
                entry.setdefault("rfc_number", cached.get("rfc_number"))
            else:
                entry["has_wg_mail"] = None
                entry["wg_email_count"] = None
                entry.setdefault("rfc_number", None)
            entry["is_rfc"] = bool(entry.get("rfc_number"))

        query = (request.args.get("q") or "").strip().lower()
        kind = (request.args.get("kind") or "").strip().lower()
        has_mail_param = (request.args.get("has_mail") or "").strip().lower()
        if has_mail_param in ("true", "false"):
            wanted = has_mail_param == "true"
            identities = [e for e in identities if e.get("has_wg_mail") == wanted]
        is_rfc_param = (request.args.get("is_rfc") or "").strip().lower()
        if is_rfc_param in ("true", "false"):
            wanted = is_rfc_param == "true"
            identities = [e for e in identities if e.get("is_rfc") == wanted]
        if query:
            unfiltered_identities = identities
            identities = [
                e
                for e in unfiltered_identities
                if query in e["draft_name"].lower()
                or query in str(e.get("rfc_number") or "").lower()
                or query in str(e.get("wg") or "").lower()
            ]
            # A bare RFC-number query (e.g. "5844" or "RFC 5844") can never
            # match a *local-only* entry above -- its rfc_number is
            # deliberately left unresolved until _enrich() below, exactly
            # so this filter stays cheap (see this route's own docstring).
            # Confirmed live: searching the RFC number of a draft you just
            # added as a local source returns nothing because of this.
            # Fixed with one reverse lookup (RFC -> draft name, the same
            # mechanism resolve_draft_name_for_rfc already exists for) --
            # far cheaper than resolving every local source's rfc_number
            # just to support this one query shape.
            normalized_query = re.sub(r"^rfc\s*", "", query, flags=re.IGNORECASE).strip()
            if normalized_query.isdigit():
                matched_names = {e["draft_name"] for e in identities}
                target_draft = IetfImportService.resolve_draft_name_for_rfc(normalized_query)
                if target_draft and target_draft not in matched_names:
                    extra = next((e for e in unfiltered_identities if e["draft_name"] == target_draft), None)
                    if extra is not None:
                        identities.append(extra)
        if kind in ("local", "dataset"):
            identities = [e for e in identities if e["is_local"] == (kind == "local")]

        # Stable order so paging through "load more" never reshuffles
        # already-seen rows underneath the caller.
        import operator

        identities.sort(key=operator.itemgetter("is_local", "draft_name"))
        total = len(identities)

        page_size_param = request.args.get("page_size")
        offset_param = request.args.get("offset")
        paginated = page_size_param is not None or offset_param is not None
        if paginated:
            try:
                page_size = max(1, min(50, int(page_size_param or 12)))
            except ValueError:
                page_size = 12
            try:
                offset = max(0, int(offset_param or 0))
            except ValueError:
                offset = 0
            identities = identities[offset : offset + page_size]
        else:
            offset = 0
            page_size = total

        # No owner email here: shared local sources reach other accounts, and
        # no page used it (the privacy notice promises emails aren't shown).

        def _enrich(entry: dict) -> dict:
            # Identity resolution AND enrichment for one entry, run off the
            # main thread below -- confirmed live that even a single local
            # entry's full cost (2 live calls just to resolve its own wg/
            # rfc_number, plus mail/draft-relations/local-status lookups)
            # is several real Datatracker round trips; doing that
            # sequentially for a 12-entry page still took ~2 minutes.
            # Independent per entry, so running the whole page concurrently
            # instead cuts total time to roughly the slowest single entry.
            if entry["is_local"]:
                entry = dict(entry)
                entry["rfc_number"] = IetfImportService.resolve_rfc_number_for_draft(entry["draft_name"])
                entry["wg"] = IetfImportService.resolve_wg_for_draft(entry["draft_name"])
                entry["evolution_dataset_id"] = None
                entry["mailarchive_dataset_id"] = None

            row = dict(entry)
            wg = entry.get("wg")
            if wg:
                try:
                    row["mail_status"] = IetfImportService.get_mailarchive_sync_status(wg)
                except Exception as exc:
                    row["mail_status"] = {"error": str(exc)}
            draft_name = entry.get("draft_name")
            if draft_name:
                try:
                    row["draft_relations"] = IetfImportService.get_draft_relations(draft_name)
                except Exception as exc:
                    row["draft_relations"] = {"error": str(exc)}
            if entry.get("is_local"):
                try:
                    row["local_status"] = IetfImportService.get_local_download_status(
                        draft_name, wg, entry.get("rfc_number")
                    )
                except Exception as exc:
                    row["local_status"] = {"error": str(exc)}
                try:
                    from services.local_source_index_service import LocalSourceIndexService

                    row["content_index_status"] = LocalSourceIndexService.get_content_index_status(draft_name)
                    # WG-keyed, not draft-keyed -- see _mail_index_path. draft_name
                    # is still passed for the legacy pre-split/pre-WG-keying
                    # fallback only.
                    row["mail_index_status"] = LocalSourceIndexService.get_mail_index_status(wg, draft_name)
                except Exception as exc:
                    row["content_index_status"] = {"error": str(exc)}
                    row["mail_index_status"] = {"error": str(exc)}
                try:
                    from services.job_status_service import JobStatusService

                    row["content_embedding_index_status"] = JobStatusService.get_status(
                        f"embed-content:{draft_name}"
                    ) or {"status": "not_started"}
                    # WG-keyed job, same reasoning as the mail index itself --
                    # two drafts in the same WG building "their" mail
                    # embeddings is really one job, not two.
                    row["mail_embedding_index_status"] = (
                        JobStatusService.get_status(f"embed-mail:{wg}") if wg else None
                    ) or {"status": "not_started"}
                except Exception as exc:
                    row["content_embedding_index_status"] = {"status": "error", "message": str(exc)}
                    row["mail_embedding_index_status"] = {"status": "error", "message": str(exc)}
            return row

        # concurrent.futures.ThreadPoolExecutor, not gevent.pool.Pool --
        # this process is `python scripts/agentic_rag/serve_ui.py`'s own
        # plain Flask dev server (threaded=True), never gunicorn, so it is
        # never gevent-monkey-patched (see api/app.py: monkey patching is
        # applied only by gunicorn's gevent worker class / Celery, not
        # here). Without that patching, gevent greenlets block the real OS
        # thread on every raw socket call instead of cooperatively
        # yielding -- confirmed live, a gevent.pool.Pool here hung for 180s+
        # on a page that a plain ThreadPoolExecutor (real OS threads, which
        # this exact function's own nested get_draft_relations() already
        # uses successfully below) finishes in a few seconds.
        with ThreadPoolExecutor(max_workers=min(12, max(1, len(identities)))) as pool:
            corpora = list(pool.map(_enrich, identities))
        return jsonify(
            {
                "corpora": corpora,
                "total": total,
                "offset": offset,
                "page_size": page_size,
                "has_more": paginated and offset + page_size < total,
            }
        )

    @app.route(f"{_URL_PREFIX}/api/corpora/rfc-suggestions", methods=["GET"])
    def api_corpora_rfc_suggestions():
        """Type-ahead suggestions for "Add a new draft as a source" -- the
        exact same IetfImportService.get_rfc_suggestions the Studio dataset-
        creation IETF importer popup already uses for its own RFC/draft
        search box (see web/app/components/datasets/create/ietf-importer),
        reused here rather than building a second, parallel lookup. Matches
        that popup's own debounce/query behavior: an empty query still
        returns a seed list, narrowing as the caller types a keyword.
        """
        from services.ietf_import_service import IetfImportService

        query = (request.args.get("query") or "").strip()
        try:
            limit = int(request.args.get("limit", "20"))
        except ValueError:
            limit = 20
        limit = max(1, min(50, limit))
        try:
            suggestions = IetfImportService.get_rfc_suggestions(query=query, limit=limit)
            return jsonify({"suggestions": suggestions})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/guess-document", methods=["GET"])
    def api_corpora_guess_document():
        """Best-effort "which document is this free-text question about"
        guess for Workspace's "Ask a question" composer -- lets it pre-fill
        Investigations' draft field before the agent even starts, rather
        than leaving it blank until the agent's own discovery tools figure
        scope out mid-run (which still happens regardless; this is purely a
        head start / UI nicety, never a hard requirement for the agent to
        actually find the right document).

        Reuses RfcCorpusIndexService.search_bm25 (scope="title_abstract"),
        the exact same free-text-to-RFC ranker the agent's own
        search_rfc_corpus_bm25 tool calls -- not a new search mechanism.
        "Confident" gates on an absolute score floor alone, not a margin
        over the runner-up -- confirmed live against 5 real questions that
        a margin/ratio check actively backfires here: a well-covered topic
        (e.g. "DNSSEC key rollover") correctly returns several genuinely
        relevant RFCs clustered close in score (RFC7583 23.8, RFC6781
        19.5, ratio ~1.2), which a margin check would wrongly read as
        "ambiguous" and reject, while an actually bad match ("INIT_CWND",
        which BM25 over title+abstract has no real signal for) still
        scored 14.05 -- not dramatically lower. The floor (15.0) is picked
        from that same small sample (genuinely on-topic queries scored
        19-32; "INIT_CWND" and a bare "What is DNS?" scored 10-14) --
        revisit it if real usage shows false positives/negatives; this is
        explicitly a best-effort head start, not a hard requirement, so an
        occasional wrong guess is an acceptable cost, not a correctness bug.
        Only covers published RFCs, not drafts still in progress -- the
        corpus this is built on (RfcCorpusIndexService) is RFC-only; an
        explicit "draft-xxx-yyy" or "RFC 1234" already named in the
        question is handled client-side instead (see the new draft-name/
        RFC-number regexes in the template), which covers drafts too since
        it's just reading what the user already typed, not searching
        anything.
        """
        from services.rfc_corpus_index_service import RfcCorpusIndexService

        query = (request.args.get("query") or "").strip()
        if not query:
            return jsonify({"confident": False})

        try:
            data = RfcCorpusIndexService.search_bm25(query, scope="title_abstract", top_k=3)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

        results = data.get("results") or []
        if not results:
            return jsonify({"confident": False})

        top = results[0]
        confident = top["score"] >= 15.0
        return jsonify(
            {
                "confident": confident,
                "rfc_number": top["rfc"] if confident else None,
                "title": top["title"] if confident else None,
            }
        )

    @app.route(f"{_URL_PREFIX}/api/corpora/mailing-lists", methods=["GET"])
    def api_corpora_mailing_lists():
        """Every known IETF mailing list name -- the exact same
        IetfImportService.get_mailing_lists the Studio importer popup uses
        for its own WG/mailing-list dropdown. A plain list (no per-entry
        live lookups, unlike rfc-suggestions), so the frontend fetches it
        once and filters client-side as the caller types -- same as the
        popup does.
        """
        from services.ietf_import_service import IetfImportService

        try:
            return jsonify({"lists": IetfImportService.get_mailing_lists()})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/wg-documents", methods=["GET"])
    def api_corpora_wg_documents():
        """Every Internet-Draft (published or not) for one WG -- the exact
        same IetfImportService.get_wg_documents the Studio importer popup
        uses for its own "pick a specific draft/RFC in this WG" picker, once
        a WG is chosen. A single paginated Datatracker document-listing call,
        not the per-entry-expensive path rfc-suggestions has -- reliable for
        drilling into a WG's full draft list, including ones never published
        as an RFC (rfc_number comes back null for those).
        """
        from services.ietf_import_service import IetfImportService

        wg = (request.args.get("wg") or "").strip()
        if not wg:
            return jsonify({"error": "wg is required"}), 400
        try:
            return jsonify({"documents": IetfImportService.get_wg_documents(wg)})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/rfc-years", methods=["GET"])
    def api_corpora_rfc_years():
        """Real publication year + title for a batch of RFC numbers, from
        rfc-editor.org's own index -- backs Decision history's "Across
        specifications" chronological map, so it doesn't guess or hand-
        author a date for a document the frontend already knows about from
        this investigation's own Research activity.
        """
        from services.ietf_import_service import IetfImportService

        raw = (request.args.get("rfc_numbers") or "").strip()
        if not raw:
            return jsonify({"error": "rfc_numbers is required"}), 400
        rfc_numbers = [n.strip() for n in raw.split(",") if n.strip()]
        try:
            return jsonify({"years": IetfImportService.get_rfc_years_and_titles(rfc_numbers)})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/mail-sync", methods=["POST"])
    def api_corpora_mail_sync():
        """Trigger the sidecar's incremental IMAP sync for one mailing list --
        download only, per the standalone UI's scope: this pulls fresh raw
        mail into the sidecar's own store. Turning that into an updated Dify
        dataset is still the existing manual Studio step.
        """
        from services.ietf_import_service import IetfImportService

        data = request.get_json(silent=True) or {}
        list_name = (data.get("list_name") or "").strip()
        if not list_name:
            return jsonify({"error": "list_name is required"}), 400
        try:
            IetfImportService.trigger_mailarchive_sync(list_name)
            status = IetfImportService.get_mailarchive_sync_status(list_name)
            return jsonify(status)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/draft-download", methods=["POST"])
    def api_corpora_draft_download():
        """Download one draft revision's raw text to local storage -- download
        only, same scope as mail-sync above: attaching/indexing it as a
        dataset document is still the existing manual Studio step.
        """
        from services.ietf_import_service import IetfImportService

        data = request.get_json(silent=True) or {}
        draft_name = (data.get("draft_name") or "").strip()
        revision = (data.get("revision") or "").strip()
        if not draft_name or not revision:
            return jsonify({"error": "draft_name and revision are required"}), 400
        full_name = f"{draft_name}-{revision.zfill(2)}"
        try:
            result, status_code = IetfImportService.download_drafts_to_local(
                {"draft_names": [full_name], "format": "txt"}
            )
            return jsonify(result), status_code
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/draft-download-all", methods=["GET"])
    def api_corpora_draft_download_all():
        """Download every existing revision of one draft (plus its published
        RFC, if any) in a single action -- the bulk counterpart to
        draft-download above. Streamed via SSE since a well-revised draft can
        mean 20-30+ sequential archive fetches, worth showing progress for
        rather than leaving the button looking stuck.
        """
        from services.ietf_import_service import IetfImportService

        draft_name = (request.args.get("draft_name") or "").strip()
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        account_id = g.account.id

        def work(on_event):
            return IetfImportService.download_all_draft_revisions_to_local(
                draft_name, on_event=on_event, owner_account_id=account_id
            )

        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/api/corpora/local-sync", methods=["GET"])
    def api_corpora_local_sync():
        """A local source's own unit card's "Sync" action -- either its
        draft revisions + RFC (idempotent -- only what's missing gets
        fetched), or its WG's mail (both raw and threaded), run
        independently per `target` so the Sources tab's two sync buttons
        don't always move together. `target` omitted keeps the old combined
        behavior (both in one call) for any other caller.
        """
        from services.ietf_import_service import IetfImportService

        draft_name = (request.args.get("draft_name") or "").strip()
        target = (request.args.get("target") or "").strip()
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        if target not in ("", "content", "mail"):
            return jsonify({"error": "target must be 'content' or 'mail'"}), 400
        account_id = g.account.id

        def work(on_event):
            if target == "content":
                return IetfImportService.download_all_draft_revisions_to_local(
                    draft_name, on_event=on_event, owner_account_id=account_id
                )
            if target == "mail":
                wg = IetfImportService.resolve_wg_for_draft(draft_name)
                if not wg:
                    return {"error": "Could not resolve a working group for this draft."}
                return IetfImportService.sync_local_source_mail(wg, on_event=on_event)
            return IetfImportService.sync_local_source(draft_name, on_event=on_event, owner_account_id=account_id)

        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/api/corpora/local-index", methods=["POST"])
    def api_corpora_local_index():
        """Build (or rebuild) a local BM25 index over one source's own
        downloaded content -- draft/RFC text, threaded mail, or both (per
        `target`, omitted keeps the old combined behavior), whatever's
        actually on disk for it. See LocalSourceIndexService; this is a
        from-scratch rebuild every time (cheap -- a handful of local text
        files, not a whole corpus), not an incremental update.
        """
        from services.ietf_import_service import IetfImportService
        from services.local_source_index_service import LocalSourceIndexService

        data = request.get_json(silent=True) or {}
        draft_name = (data.get("draft_name") or "").strip()
        target = (data.get("target") or "").strip()
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        if target not in ("", "content", "mail"):
            return jsonify({"error": "target must be 'content' or 'mail'"}), 400
        try:
            wg = IetfImportService.resolve_wg_for_draft(draft_name)
            rfc_number = IetfImportService.resolve_rfc_number_for_draft(draft_name)
            if target == "content":
                result = LocalSourceIndexService.build_content_index(draft_name, rfc_number)
            elif target == "mail":
                if not wg:
                    return jsonify({"error": "Could not resolve a working group for this draft."}), 400
                result = LocalSourceIndexService.build_mail_index(wg)
            else:
                result = LocalSourceIndexService.build_index(draft_name, wg, rfc_number)
            if result.get("error"):
                return jsonify(result), 400
            return jsonify(result)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/corpora/local-embedding-index", methods=["POST"])
    def api_corpora_local_embedding_index():
        """Kick off the (slow) embedding tier for one source's own local
        content or mail (per `target`) -- unlike build_index's BM25 tier
        above, this runs as a real Celery task (see
        tasks/local_source_embedding_index_task.py) so it keeps going after
        this request returns, and after the requesting page closes. Poll
        api_corpora_local_embedding_index_status for progress instead of
        waiting on this request.
        """
        from services.ietf_import_service import IetfImportService
        from services.job_status_service import JobStatusService
        from tasks.local_source_embedding_index_task import local_source_embedding_index_task

        data = request.get_json(silent=True) or {}
        draft_name = (data.get("draft_name") or "").strip()
        target = (data.get("target") or "content").strip()
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        if target not in ("content", "mail"):
            return jsonify({"error": "target must be 'content' or 'mail'"}), 400

        wg = IetfImportService.resolve_wg_for_draft(draft_name)
        rfc_number = IetfImportService.resolve_rfc_number_for_draft(draft_name)
        if target == "mail" and not wg:
            return jsonify({"error": "Could not resolve a working group for this draft."}), 400
        # Mail is WG-keyed (see LocalSourceIndexService._mail_index_path) --
        # two drafts in the same WG building "their" mail embeddings are
        # really one job, so the job key (and therefore in-progress/
        # already-completed detection) is keyed the same way.
        job_key = f"embed-mail:{wg}" if target == "mail" else f"embed-content:{draft_name}"
        existing = JobStatusService.get_status(job_key)
        if existing and existing["status"] in ("queued", "running"):
            return jsonify({"job_key": job_key, **existing})

        JobStatusService.set_status(job_key, "queued", message="Queued…")
        local_source_embedding_index_task.delay(job_key, draft_name, wg, rfc_number, target)
        return jsonify({"job_key": job_key, "status": "queued"})

    @app.route(f"{_URL_PREFIX}/api/corpora/local-embedding-index/status", methods=["GET"])
    def api_corpora_local_embedding_index_status():
        from services.ietf_import_service import IetfImportService
        from services.job_status_service import JobStatusService

        draft_name = (request.args.get("draft_name") or "").strip()
        target = (request.args.get("target") or "content").strip()
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        if target == "mail":
            wg = IetfImportService.resolve_wg_for_draft(draft_name)
            job_key = f"embed-mail:{wg}" if wg else None
        else:
            job_key = f"embed-content:{draft_name}"
        status = JobStatusService.get_status(job_key) if job_key else None
        if status is None:
            return jsonify({"status": "not_found"})
        return jsonify(status)

    @app.route(f"{_URL_PREFIX}/api/corpora/local-share", methods=["POST"])
    def api_corpora_local_share():
        """Toggle a local source's visibility to every other Prism account.
        Owner-only -- IetfImportService.set_local_source_shared itself
        refuses anyone else, this just surfaces that as a normal 403 instead
        of a 200 wrapping an {"error": ...} body.
        """
        from services.ietf_import_service import IetfImportService

        data = request.get_json(silent=True) or {}
        draft_name = (data.get("draft_name") or "").strip()
        shared = bool(data.get("shared"))
        if not draft_name:
            return jsonify({"error": "draft_name is required"}), 400
        result = IetfImportService.set_local_source_shared(draft_name, g.account.id, shared)
        if result.get("error"):
            status_code = 404 if "not a tracked" in result["error"] else 403
            return jsonify(result), status_code
        return jsonify(result)

    @app.route(f"{_URL_PREFIX}/api/corpora/topic-discover", methods=["GET"])
    def api_corpora_topic_discover():
        """Discover RFCs for a bare topic phrase (e.g. "DNSSEC") -- no LLM
        needed for the base case: BM25 + semantic search (see
        RfcCorpusIndexService) over the whole published-RFC corpus, merged
        and deduped. On top of that, one small, best-effort LLM check asks
        whether any of the top candidates is itself a roadmap/overview
        document that names and describes a family of RFCs for this topic
        (RFC9364 for DNSSEC is the canonical example) -- if so, a second
        call extracts that family with each member's role, which is far
        more useful than a bare ranked title list. Both calls degrade
        silently to the plain merged results on any failure (see
        services/rfc_family_roadmap_service.py) -- a topic search should
        never come back empty just because the roadmap-detection step had
        a bad day.
        """
        from scripts.agentic_rag.ask_decision_agent import _list_available_corpora
        from services.ietf_import_service import IetfImportService
        from services.rfc_corpus_index_service import RfcCorpusIndexService
        from services.rfc_family_roadmap_service import detect_roadmap_candidate, extract_family_from_roadmap

        query = (request.args.get("query") or "").strip()
        if not query:
            return jsonify({"error": "query is required"}), 400
        try:
            top_k = int(request.args.get("top_k", "20"))
        except ValueError:
            top_k = 20
        top_k = max(1, min(50, top_k))

        try:
            bm25 = RfcCorpusIndexService.search_bm25(query, scope="title_abstract", top_k=top_k)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500
        if bm25.get("error"):
            return jsonify({"error": bm25["error"]}), 500

        merged: dict[str, dict] = {}
        for r in bm25.get("results", []):
            merged[r["rfc"]] = {"rfc": r["rfc"].removeprefix("RFC"), "title": r["title"], "score": r["score"]}
        try:
            semantic = RfcCorpusIndexService.search_semantic(query, top_k=top_k)
            if not semantic.get("error"):
                for r in semantic.get("results", []):
                    if r["rfc"] not in merged:
                        merged[r["rfc"]] = {
                            "rfc": r["rfc"].removeprefix("RFC"),
                            "title": r["title"],
                            "score": r["similarity"],
                        }
        except Exception:
            # the embedding index is a separate, optional one-time build -- BM25 alone is fine without it
            traceback.print_exc()

        import operator

        ranked = sorted(merged.values(), key=operator.itemgetter("score"), reverse=True)[:top_k]

        # Known RFC numbers this instance already has -- real corpora and
        # already-added local sources alike -- so the UI can badge/pre-uncheck
        # them instead of offering to "add" something already tracked.
        # include_local_source_lines=False: only `catalog` is read below --
        # local sources' own RFC numbers are resolved separately right
        # after this, via the cheap per-draft resolve_rfc_number_for_draft,
        # not the expensive live-WG text block this flag skips.
        _text, catalog = _list_available_corpora(g.account.id, include_local_source_lines=False)
        known_rfc_numbers = {str(entry["rfc_number"]) for entry in catalog if entry.get("rfc_number")}
        for draft_name in IetfImportService.list_local_source_names(g.account.id):
            rfc_number = IetfImportService.resolve_rfc_number_for_draft(draft_name)
            if rfc_number:
                known_rfc_numbers.add(str(rfc_number))

        # The roadmap RFC itself doesn't necessarily rank near the top on
        # pure keyword score -- confirmed live: RFC9364 ("DNS Security
        # Extensions (DNSSEC)") ranked 11th for the bare query "DNSSEC",
        # just outside an earlier top-10 cutoff, since its title/abstract
        # reads as a general overview rather than packing in the
        # DNSSEC-specific compound terms narrower specs use. So the whole
        # ranked set (already capped at top_k) goes to roadmap detection,
        # not a further-truncated slice of it.
        title_abstract_corpus = RfcCorpusIndexService.build_title_abstract_corpus()
        for c in ranked:
            c["abstract"] = title_abstract_corpus.get(f"RFC{c['rfc']}", {}).get("abstract", "")

        roadmap = None
        try:
            model_instance = _demo_model_instance()
            roadmap_rfc = detect_roadmap_candidate(query, ranked, model_instance)
            if roadmap_rfc:
                family = extract_family_from_roadmap(roadmap_rfc, model_instance)
                if family:
                    for member in family:
                        member["already_local"] = member["rfc"] in known_rfc_numbers
                    roadmap = {
                        "rfc": roadmap_rfc,
                        "title": title_abstract_corpus.get(f"RFC{roadmap_rfc}", {}).get("title", ""),
                        "family": family,
                    }
        except Exception:
            traceback.print_exc()  # best-effort enhancement -- fall through to the plain ranked list

        family_rfcs = {m["rfc"] for m in roadmap["family"]} if roadmap else set()
        other = [
            {
                "rfc": c["rfc"],
                "title": c["title"],
                "score": round(c["score"], 3),
                "already_local": c["rfc"] in known_rfc_numbers,
            }
            for c in ranked
            if c["rfc"] not in family_rfcs and (not roadmap or c["rfc"] != roadmap["rfc"])
        ]

        return jsonify({"topic": query, "roadmap": roadmap, "other": other})

    @app.route(f"{_URL_PREFIX}/api/corpora/topic-pull", methods=["GET"])
    def api_corpora_topic_pull():
        """Pull a user-selected list of RFC numbers (from topic-discover)
        one at a time -- each resolved to its draft name, synced (revisions
        + RFC + WG mail, raw and threaded), and indexed. The same
        primitives add_local_source gives the agent, just user-selected via
        the Sources tab instead of agent-selected in conversation -- a bulk
        pull should always go through an explicit selection step first,
        never fire unconfirmed (see add_local_source's own docstring on why
        each pull is a real, moderately expensive operation).
        """
        from services.ietf_import_service import IetfImportService
        from services.local_source_index_service import LocalSourceIndexService

        rfc_numbers_param = (request.args.get("rfc_numbers") or "").strip()
        if not rfc_numbers_param:
            return jsonify({"error": "rfc_numbers is required"}), 400
        rfc_numbers = [n.strip() for n in rfc_numbers_param.split(",") if n.strip()]
        account_id = g.account.id

        def work(on_event):
            results = []
            for i, rfc_number in enumerate(rfc_numbers, start=1):
                on_event(
                    {
                        "stage": "pulling",
                        "current": i,
                        "total": len(rfc_numbers),
                        "message": f"RFC{rfc_number} ({i}/{len(rfc_numbers)})",
                    }
                )
                draft_name = IetfImportService.resolve_draft_name_for_rfc(rfc_number)
                if not draft_name:
                    results.append({"rfc": rfc_number, "ok": False, "error": "could not resolve a draft name"})
                    continue
                sync_result = IetfImportService.sync_local_source(draft_name, owner_account_id=account_id)
                if sync_result.get("error"):
                    results.append(
                        {"rfc": rfc_number, "draft_name": draft_name, "ok": False, "error": sync_result["error"]}
                    )
                    continue
                wg = sync_result.get("wg")
                index_result = LocalSourceIndexService.build_index(draft_name, wg, rfc_number)
                results.append(
                    {
                        "rfc": rfc_number,
                        "draft_name": draft_name,
                        "ok": True,
                        "revisions": sum(1 for r in sync_result.get("revisions", []) if r.get("ok")),
                        "mail_ok": bool((sync_result.get("mail") or {}).get("ok")),
                        "indexed": index_result.get("total_documents", 0),
                    }
                )
            return {"results": results}

        return _sse_stream(app, work)

    # Every non-draft/RFC/mailarchive Datatracker doctype -- shown in the
    # Sources tab's "Add sources" section per WG. Listed here (not derived
    # from IetfImportService) purely for display order/labels; the actual
    # listing and download both go through Datatracker's own type-parameterized
    # API, so adding a row here is the only step needed to surface a new type.
    _WG_RESOURCE_TYPES = [
        ("agenda", "Agenda"),
        ("minutes", "Minutes"),
        ("narrativeminutes", "Narrative Minutes"),
        ("bluesheets", "Bluesheets"),
        ("slides", "Slides"),
        ("chatlog", "Chat Log"),
        ("polls", "Polls"),
        ("procmaterials", "Proceedings Materials"),
        ("recording", "Recording"),
        ("charter", "Charter"),
        ("conflrev", "Conflict Review"),
        ("bofreq", "BOF Request"),
        ("statchg", "Status Change"),
        ("review", "Review"),
        ("statement", "Statement"),
    ]
    # Downloading every document of a type in one click could mean hundreds
    # of sequential requests to ietf.org (337 slide decks for one old WG,
    # seen while designing this) -- capped per click rather than uncapped,
    # with the listing still reporting the true total so the UI can show
    # "downloaded 30 of 337" instead of silently truncating.
    _WG_RESOURCE_DOWNLOAD_CAP = 30

    @app.route(f"{_URL_PREFIX}/api/sources/types", methods=["GET"])
    def api_sources_types():
        return jsonify({"types": [{"key": key, "label": label} for key, label in _WG_RESOURCE_TYPES]})

    @app.route(f"{_URL_PREFIX}/api/sources/<wg>/<doc_type>", methods=["GET"])
    def api_sources_list(wg, doc_type):
        from services.ietf_import_service import IetfImportService

        try:
            listing = IetfImportService.list_wg_resources(wg, doc_type)
            listing.update(IetfImportService.get_local_resource_status(doc_type, listing.get("documents", [])))
            return jsonify(listing)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/sources/<wg>/<doc_type>/download", methods=["GET"])
    def api_sources_download(wg, doc_type):
        """Download every (capped) document of one type for a WG -- download
        only, same scope as the rest of this tab: files land under
        storage/ietf-downloads/resources/, recordings come back as a link
        instead of a downloaded file, and attaching/indexing anything into a
        Dify dataset is still a separate, manual Studio step.
        """
        from services.ietf_import_service import IetfImportService

        def work(on_event):
            listing = IetfImportService.list_wg_resources(wg, doc_type)
            documents = listing.get("documents", [])[:_WG_RESOURCE_DOWNLOAD_CAP]
            results = []
            for i, doc in enumerate(documents, start=1):
                name = doc.get("name", "")
                on_event({"stage": "downloading", "message": f"{name} ({i}/{len(documents)})"})
                try:
                    outcome = IetfImportService.download_wg_resource_to_local(doc_type, doc)
                    results.append({**outcome, "ok": True})
                except Exception as exc:
                    results.append({"name": name, "ok": False, "error": str(exc)})
            return {"results": results, "total_available": listing.get("count", len(results))}

        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/mcp", methods=["POST"])
    def mcp_endpoint():
        """Prism's MCP server (Streamable HTTP, stateless, JSON responses).
        The login gate above has already resolved g.account from the
        request's access token; see prism_mcp.py for the tools."""
        from scripts.agentic_rag.prism_mcp import handle_message

        account = g.account

        def rate_limited() -> bool:
            if _MCP_RATE_LIMITER.is_rate_limited(account.id):
                return True
            _MCP_RATE_LIMITER.increment_rate_limit(account.id)
            return False

        def record_call(tool: str, duration_ms: int, is_error: bool) -> None:
            from services.prism_mcp_usage_service import PrismMcpUsageService

            PrismMcpUsageService.record(account.id, tool, duration_ms, is_error)

        status, payload = handle_message(
            request.get_json(silent=True),
            account,
            request.headers.get("MCP-Protocol-Version"),
            rate_limited,
            record_call,
        )
        if payload is None:
            return Response(status=status)
        response = jsonify(payload)
        response.status_code = status
        return response

    @app.route(f"{_URL_PREFIX}/mcp", methods=["GET", "DELETE"])
    def mcp_endpoint_other_methods():
        # Stateless server: no server-to-client stream and no session to end.
        return Response(status=405, headers={"Allow": "POST"})

    @app.route(f"{_URL_PREFIX}/api/tokens", methods=["GET"])
    def api_tokens_list():
        from services.prism_access_token_service import PrismAccessTokenService

        return jsonify({"tokens": PrismAccessTokenService.list_for_account(g.account.id)})

    @app.route(f"{_URL_PREFIX}/api/tokens", methods=["POST"])
    def api_tokens_create():
        """Create a token; the response is the only time it is shown. JSON
        only, so another site can't submit this from a plain form."""
        from services.prism_access_token_service import (
            DEFAULT_LIFETIME_DAYS,
            PrismAccessTokenService,
            TokenError,
        )

        if not request.is_json:
            return jsonify({"error": "Send JSON."}), 415
        body = request.get_json(silent=True) or {}
        try:
            lifetime = int(body.get("lifetime_days") or DEFAULT_LIFETIME_DAYS)
            created = PrismAccessTokenService.create(g.account.id, body.get("name") or "", lifetime)
        except (TokenError, TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"token": created.token, **created.record}), 201

    @app.route(f"{_URL_PREFIX}/api/tokens/<token_id>", methods=["DELETE"])
    def api_tokens_revoke(token_id):
        from services.prism_access_token_service import PrismAccessTokenService

        if not PrismAccessTokenService.revoke(g.account.id, token_id):
            return jsonify({"error": "Token not found."}), 404
        return jsonify({"result": "success"})

    # -- OAuth for the MCP endpoint (services/prism_oauth_service.py) -------
    # Lets Claude's Connectors and other OAuth-capable assistants connect by
    # the user signing in to Prism, instead of pasting a token.

    def _cors(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return response

    def _oauth_json(body: dict, status: int = 200):
        response = jsonify(body)
        response.status_code = status
        response.headers["Cache-Control"] = "no-store"
        return _cors(response)

    def _oauth_params() -> dict[str, str]:
        if request.form:
            return request.form.to_dict()
        body = request.get_json(silent=True)
        return {k: str(v) for k, v in body.items() if isinstance(v, (str, int))} if isinstance(body, dict) else {}

    def protected_resource_metadata():
        urls = _oauth_urls(_prism_public_base())
        return _oauth_json(
            {
                "resource": urls["resource"],
                "authorization_servers": [urls["issuer"]],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["prism"],
                "resource_name": "Prism",
            }
        )

    def authorization_server_metadata():
        urls = _oauth_urls(_prism_public_base())
        return _oauth_json(
            {
                "issuer": urls["issuer"],
                "authorization_endpoint": urls["authorization_endpoint"],
                "token_endpoint": urls["token_endpoint"],
                "registration_endpoint": urls["registration_endpoint"],
                "revocation_endpoint": urls["revocation_endpoint"],
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "revocation_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": ["prism"],
            }
        )

    _prm_rules = {f"/.well-known/oauth-protected-resource{_URL_PREFIX}/mcp"}
    _as_rules = {
        f"/.well-known/oauth-authorization-server{_URL_PREFIX}",
        f"/.well-known/openid-configuration{_URL_PREFIX}",
        f"{_URL_PREFIX}/.well-known/oauth-authorization-server",
        f"{_URL_PREFIX}/.well-known/openid-configuration",
    }
    for i, rule in enumerate(sorted(_prm_rules)):
        app.add_url_rule(rule, f"oauth_prm_{i}", protected_resource_metadata, methods=["GET", "OPTIONS"])
    for i, rule in enumerate(sorted(_as_rules)):
        app.add_url_rule(rule, f"oauth_as_{i}", authorization_server_metadata, methods=["GET", "OPTIONS"])

    @app.route(f"{_URL_PREFIX}/oauth/register", methods=["POST", "OPTIONS"])
    def oauth_register():
        from services.prism_oauth_service import OAuthError, PrismOAuthService

        if request.method == "OPTIONS":
            return _cors(Response(status=204))
        client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
        if _OAUTH_REGISTER_RATE_LIMITER.is_rate_limited(client_ip):
            return _oauth_json({"error": "slow_down", "error_description": "Too many registrations; wait a bit."}, 429)
        _OAUTH_REGISTER_RATE_LIMITER.increment_rate_limit(client_ip)
        body = request.get_json(silent=True)
        try:
            client = PrismOAuthService.register_client(body if isinstance(body, dict) else {})
        except OAuthError as exc:
            return _oauth_json(exc.as_dict(), exc.status)
        return _oauth_json(client, 201)

    @app.route(f"{_URL_PREFIX}/oauth/authorize", methods=["GET", "POST"])
    def oauth_authorize():
        from configs import dify_config
        from services.prism_oauth_service import OAuthError, PrismOAuthService

        params = request.args.to_dict() if request.method == "GET" else request.form.to_dict()
        urls = _oauth_urls(_prism_public_base())
        page_headers = {
            "Content-Type": "text/html; charset=utf-8",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "frame-ancestors 'none'",
            "Cache-Control": "no-store",
        }

        def error_page(message: str, status: int = 400):
            html = _render_consent_page(app_name="", redirect_host="", email="", fields={}, action="", error=message)
            return html, status, page_headers

        try:
            PrismOAuthService.check_client_redirect(params.get("client_id", ""), params.get("redirect_uri", ""))
        except OAuthError as exc:
            return error_page(str(exc))
        try:
            req = PrismOAuthService.check_authorize_request(params, urls["resource"])
        except OAuthError as exc:
            return redirect(
                _with_query(
                    params["redirect_uri"],
                    {"error": exc.error, "error_description": str(exc), "state": params.get("state", "")},
                )
            )

        account = g.account
        if request.method == "GET":
            fields = {
                k: params[k]
                for k in (
                    "client_id",
                    "redirect_uri",
                    "response_type",
                    "code_challenge",
                    "code_challenge_method",
                    "state",
                    "resource",
                )
                if params.get(k)
            }
            fields["consent"] = PrismOAuthService.consent_token(dify_config.SECRET_KEY, account.id, req)
            html = _render_consent_page(
                app_name=req.client.client_name,
                redirect_host=urlsplit(req.redirect_uri).netloc,
                email=account.email,
                fields=fields,
                action=f"{_URL_PREFIX}/oauth/authorize",
            )
            return html, 200, page_headers

        if not PrismOAuthService.check_consent_token(
            dify_config.SECRET_KEY, account.id, req, params.get("consent", "")
        ):
            return error_page("This approval page expired or didn't come from Prism. Start connecting again.")
        if params.get("decision") != "allow":
            return redirect(_with_query(req.redirect_uri, {"error": "access_denied", "state": req.state}))
        code = PrismOAuthService.issue_code(account.id, req)
        return redirect(_with_query(req.redirect_uri, {"code": code, "state": req.state, "iss": urls["issuer"]}))

    @app.route(f"{_URL_PREFIX}/oauth/token", methods=["POST", "OPTIONS"])
    def oauth_token():
        from services.prism_oauth_service import OAuthError, PrismOAuthService

        if request.method == "OPTIONS":
            return _cors(Response(status=204))
        params = _oauth_params()
        try:
            if params.get("grant_type") == "authorization_code":
                body = PrismOAuthService.exchange_code(params, _oauth_urls(_prism_public_base())["resource"])
            elif params.get("grant_type") == "refresh_token":
                body = PrismOAuthService.refresh(params)
            else:
                raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token.")
        except OAuthError as exc:
            return _oauth_json(exc.as_dict(), exc.status)
        return _oauth_json(body)

    @app.route(f"{_URL_PREFIX}/oauth/revoke", methods=["POST", "OPTIONS"])
    def oauth_revoke():
        from services.prism_oauth_service import PrismOAuthService

        if request.method == "OPTIONS":
            return _cors(Response(status=204))
        params = _oauth_params()
        if params.get("token"):
            PrismOAuthService.revoke_token(params["token"], params.get("client_id"))
        return _oauth_json({})

    @app.route(f"{_URL_PREFIX}/api/oauth/grants", methods=["GET"])
    def api_oauth_grants():
        from services.prism_oauth_service import PrismOAuthService

        return jsonify({"grants": PrismOAuthService.list_grants(g.account.id)})

    @app.route(f"{_URL_PREFIX}/api/oauth/grants/<grant_id>", methods=["DELETE"])
    def api_oauth_grant_revoke(grant_id):
        from services.prism_oauth_service import PrismOAuthService

        if not PrismOAuthService.revoke_grant(g.account.id, grant_id):
            return jsonify({"error": "Connection not found."}), 404
        return jsonify({"result": "success"})

    @app.route(f"{_URL_PREFIX}/atlas/<name>", methods=["GET"])
    def atlas_asset(name):
        """The RFC map's script and data (see _ATLAS_ASSETS). Behind login
        like every other page asset here."""
        return _atlas_asset_response(name, request.headers.get("Accept-Encoding", ""))

    @app.route(f"{_URL_PREFIX}/api/rfc-graph/global", methods=["GET"])
    def api_rfc_graph_global():
        """The whole-corpus obsoletes/updates graph -- the RFC Graph tab's
        default "overall picture" view. Streamed via SSE since a cold build
        takes ~2 minutes; cached at module level (see _global_graph_cache)
        so it only runs once per container lifetime. Registered as a static
        path so Werkzeug matches it before the dynamic
        /api/rfc-graph/<rfc_number> route below, regardless of registration
        order.
        """
        from services.ietf_import_service import IetfImportService

        def work(on_event):
            global _global_graph_cache
            if _global_graph_cache is not None:
                on_event({"stage": "building", "message": "Using cached graph…"})
                return _global_graph_cache
            if _global_graph_lock.locked():
                on_event({"stage": "building", "message": "Another request is already building this — waiting…"})
            with _global_graph_lock:
                if _global_graph_cache is not None:
                    on_event({"stage": "building", "message": "Using cached graph…"})
                    return _global_graph_cache
                result = IetfImportService.get_global_structural_graph(on_event=on_event)
                if not result.get("error"):
                    _global_graph_cache = result
                return result

        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/api/rfc-graph/focus", methods=["GET"])
    def api_rfc_graph_focus():
        """The RFC Graph tab's Focus mode -- an N-hop neighborhood (1-3
        hops, obsoletes/updates/family all included) around one RFC,
        streamed via SSE since a hop-3 expansion on a well-connected RFC can
        take a while (each hop's per-node fetch is itself uncapped in count,
        just bounded in time -- see build_focus_neighborhood). Registered as
        a static path for the same Werkzeug-ordering reason as
        /api/rfc-graph/global above.
        """
        from services.ietf_import_service import IetfImportService

        rfc_number = (request.args.get("rfc") or "").strip()
        if not rfc_number:
            return jsonify({"error": "rfc is required"}), 400
        try:
            max_hops = int(request.args.get("hops", "2"))
        except ValueError:
            max_hops = 2
        max_hops = max(1, min(3, max_hops))

        def work(on_event):
            return IetfImportService.build_focus_neighborhood(rfc_number, max_hops=max_hops, on_event=on_event)

        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/api/rfc-graph/<rfc_number>", methods=["GET"])
    def api_rfc_graph(rfc_number):
        """Consolidated {nodes, edges} graph for the RFC Graph tab's table
        and interactive graph -- read-only, no download/attach, same as
        every other Datatracker-backed lookup in this UI.
        """
        from services.ietf_import_service import IetfImportService

        try:
            result = IetfImportService.build_rfc_relationship_graph(rfc_number)
            if result.get("error"):
                return jsonify(result), 502
            return jsonify(result)
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/rfc-errata/<rfc_number>", methods=["GET"])
    def api_rfc_errata(rfc_number):
        """Errata for one RFC -- node detail, fetched on demand when a
        graph node is clicked, not part of the graph payload itself.
        """
        from services.ietf_import_service import IetfImportService

        try:
            return jsonify({"errata": IetfImportService.get_rfc_errata(rfc_number)})
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    def _make_research_work(
        *,
        tier,
        query,
        draft,
        session_id,
        account,
        max_iterations=None,
        extra_instruction=None,
        model_provider=None,
        model_name=None,
    ):
        """Shared body for /api/research: resumes (or creates) a
        Conversation owned by `account`, splices its prior turns in as
        history, runs the agent, then persists the new turn as a real
        Message -- so a session can be continued across multiple asks, and
        it's the same account on every message.

        `account` is a plain argument, not read from flask.g inside work()
        -- flask.g is request-context-scoped, and work() runs in a
        background thread under a manually-pushed app_context (see
        _sse_stream) that has no request context at all, so g would be
        empty there. Capturing it here, before the thread starts, is what
        makes it available.
        """
        from scripts.agentic_rag.ask_decision_agent import ask as ask_decision_agent
        from services.agentic_rag_session_service import AgenticRagSessionService

        request_id = str(uuid.uuid4())
        cancel_event = threading.Event()
        _ACTIVE_CANCEL_EVENTS[request_id] = cancel_event

        def work(on_event):
            nonlocal session_id
            try:
                # Sent before anything else so a Stop button has the id to
                # cancel against even during the very first LLM call.
                on_event({"stage": "started", "request_id": request_id})

                session = AgenticRagSessionService.get_session(session_id, account=account) if session_id else None
                if session is None:
                    session = AgenticRagSessionService.create_session(title_seed=query, account=account)
                    session_id = session.id
                # Lets the rail's "Recent investigations" list pick this up
                # right away instead of only learning the session_id once
                # the whole run finishes (the "result" event, which can be
                # many minutes away) -- confirmed live that a brand-new
                # investigation was invisible in the rail the entire time it
                # was running, which reads as "my question vanished" rather
                # than "it's still working".
                on_event({"stage": "session_created", "session_id": session_id})
                history = AgenticRagSessionService.get_history_for_prompt(session_id, account=account)

                # Only overrides ask()'s own hardcoded default (google/gemini-2.5-flash
                # via openrouter) when the Research controls' model picker actually sent
                # one -- omitting the kwargs entirely (not passing None through) keeps
                # every other caller (CLI, battery scripts) exactly as it was.
                model_kwargs = {}
                if model_provider and model_name:
                    model_kwargs = {"model_provider": model_provider, "model_name": model_name}

                trace: list[dict] = []
                usage: list[dict] = []
                claim_labels: dict[int, str] = {}
                evidence: list[dict] = []
                verify_status: list[str] = []
                answer = ask_decision_agent(
                    query=query,
                    draft=draft,
                    trace=trace,
                    on_event=on_event,
                    max_iterations=max_iterations,
                    extra_instruction=extra_instruction,
                    history=[{"query": t["query"], "answer": t["answer"]} for t in history],
                    usage=usage,
                    cancel_event=cancel_event,
                    claim_labels=claim_labels,
                    evidence=evidence,
                    viewer_account_id=account.id,
                    verify_status=verify_status,
                    **model_kwargs,
                )
                usage_summary = usage[0] if usage else None
                verify_status_value = verify_status[0] if verify_status else "not_run"
                message_id = AgenticRagSessionService.append_turn(
                    session_id=session_id,
                    account=account,
                    tier=tier,
                    query=query,
                    answer=answer,
                    trace=trace,
                    usage=usage_summary,
                    model_provider=model_provider,
                    model_name=model_name,
                    claim_labels=claim_labels,
                    evidence=evidence,
                    draft=draft,
                    verify_status=verify_status_value,
                )
                # _summarize_usage's total_price is a Decimal -- fine for the
                # DB column above, but the SSE payload below goes through a
                # plain json.dumps (see _sse_stream), which has no Decimal
                # support the way Flask's jsonify does, so it's cast to
                # float here rather than crashing the whole result event.
                usage_for_client = None
                if usage_summary:
                    usage_for_client = {
                        "prompt_tokens": usage_summary.get("prompt_tokens", 0),
                        "completion_tokens": usage_summary.get("completion_tokens", 0),
                        "total_tokens": usage_summary.get("total_tokens", 0),
                        "total_price": float(usage_summary.get("total_price", 0) or 0),
                        "currency": usage_summary.get("currency", "USD"),
                        "latency": usage_summary.get("latency", 0.0),
                    }
                return {
                    "answer": answer,
                    "trace": trace,
                    "session_id": session_id,
                    "message_id": message_id,
                    "usage": usage_for_client,
                    "claim_labels": claim_labels,
                    "evidence": evidence,
                    "verify_status": verify_status_value,
                }
            finally:
                _ACTIVE_CANCEL_EVENTS.pop(request_id, None)

        return work

    @app.route(f"{_URL_PREFIX}/api/research", methods=["GET"])
    def api_research():
        """The single research entry point: always the old Deep Dive/
        Panorama iteration budget, with an addendum that also asks the
        model to decide for itself, early in the run, whether the question
        needs the wider RFC landscape -- no separate tier/endpoint for that
        choice anymore (see _RESEARCH_ADDENDUM in ask_decision_agent.py).
        The old Ask/Investigate single-pass, no-addendum behavior isn't
        gone -- it's just ask()'s own default when max_iterations/
        extra_instruction are omitted, still usable directly from Python
        (eval/battery scripts) as a baseline, just no longer exposed here.
        """
        from scripts.agentic_rag.ask_decision_agent import _RESEARCH_ADDENDUM, _RESEARCH_MAX_ITERATIONS

        query = (request.args.get("query") or "").strip()
        draft = request.args.get("draft") or None
        session_id = request.args.get("session_id") or None
        if not query:
            return jsonify({"error": "query is required"}), 400
        if _RESEARCH_RATE_LIMITER.is_rate_limited(g.account.id):
            return jsonify({"error": "Research rate limit reached -- try again later."}), 429
        _RESEARCH_RATE_LIMITER.increment_rate_limit(g.account.id)

        work = _make_research_work(
            tier="research",
            query=query,
            draft=draft,
            session_id=session_id,
            account=g.account,
            max_iterations=_RESEARCH_MAX_ITERATIONS,
            extra_instruction=_RESEARCH_ADDENDUM,
            model_provider=request.args.get("model_provider") or None,
            model_name=request.args.get("model_name") or None,
        )
        return _sse_stream(app, work)

    @app.route(f"{_URL_PREFIX}/api/sessions", methods=["GET"])
    def api_sessions_list():
        from services.agentic_rag_session_service import AgenticRagSessionService
        from services.errors.conversation import LastConversationNotExistsError

        search_query = request.args.get("q") or None
        if search_query:
            sessions = AgenticRagSessionService.search_sessions(account=g.account, query=search_query)
            return jsonify({"sessions": sessions, "has_more": False})

        last_id = request.args.get("last_id") or None
        try:
            return jsonify(AgenticRagSessionService.list_sessions(account=g.account, last_id=last_id))
        except LastConversationNotExistsError:
            return jsonify({"error": "last_id not found"}), 400

    @app.route(f"{_URL_PREFIX}/api/observability", methods=["GET"])
    def api_observability():
        """Org-wide usage/cost/quality trends -- gated to data admins by
        _require_console_login (see _DATA_ADMIN_ONLY_EXACT_PATHS): the one
        remaining action that reaches beyond what one account owns or has
        been shared, everything else now being covered by real per-source
        ownership instead (see IetfLocalSource, Dataset.created_by).
        """
        from services.agentic_rag_session_service import AgenticRagSessionService

        try:
            days = int(request.args.get("days", 30))
        except ValueError:
            days = 30
        days = max(1, min(90, days))
        stats = AgenticRagSessionService.get_observability_stats(days=days)
        stats["by_account"] = AgenticRagSessionService.get_per_account_observability_stats(days=days)
        stats["by_model"] = AgenticRagSessionService.get_per_model_observability_stats(days=days)
        from services.prism_mcp_usage_service import PrismMcpUsageService

        stats["mcp"] = PrismMcpUsageService.stats(days=days)
        return jsonify(stats)

    @app.route(f"{_URL_PREFIX}/api/admin/announcements", methods=["GET"])
    def api_admin_announcements():
        """Recent announcements plus how many accounts each kind would reach
        right now, for the Users page's compose panel."""
        from services.prism_announcement_service import PrismAnnouncementService

        return jsonify(
            {
                "history": PrismAnnouncementService.list_history(),
                "recipients": PrismAnnouncementService.recipient_counts(),
            }
        )

    @app.route(f"{_URL_PREFIX}/api/admin/announcements", methods=["POST"])
    def api_admin_send_announcement():
        """Send an announcement to every eligible account, or with
        {"test": true} only to the admin sending it. A test is sent right
        away rather than queued, so a mail problem shows up as an error here
        instead of failing quietly in the worker."""
        import logging

        from configs import dify_config
        from extensions.ext_mail import mail
        from libs.email_i18n import get_email_i18n_service
        from services.prism_announcement_service import AnnouncementError, PrismAnnouncementService

        payload = request.get_json(silent=True) or {}
        try:
            draft = PrismAnnouncementService.validate(
                payload.get("kind", ""), payload.get("subject", ""), payload.get("body", "")
            )
        except AnnouncementError as exc:
            return jsonify({"error": str(exc)}), 400
        if not mail.is_inited():
            return jsonify({"error": "Email isn't configured on this server (MAIL_TYPE is not set)."}), 503

        base_url = _public_base_url(_URL_PREFIX, dify_config.CONSOLE_WEB_URL, request.host_url)
        if payload.get("test") is True:
            html_content = PrismAnnouncementService.render_for(
                draft, {"account_id": g.account.id, "email": g.account.email}, base_url
            )
            try:
                get_email_i18n_service().send_raw_email(
                    to=g.account.email, subject=f"[Test] {draft['subject']}", html_content=html_content
                )
            except Exception:
                logging.getLogger(__name__).exception("Test announcement to %s failed", g.account.id)
                return jsonify({"error": "The mail provider rejected the test email. Check the server logs."}), 502
            return jsonify({"result": "success", "test": True, "sent_to": g.account.email})

        try:
            announcement = PrismAnnouncementService.send(draft, g.account, base_url)
        except AnnouncementError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"result": "success", "id": announcement.id, "recipient_count": announcement.recipient_count})

    @app.route(f"{_URL_PREFIX}/unsubscribe", methods=["GET", "POST"])
    def unsubscribe():
        from extensions.ext_database import db
        from models.account import Account
        from services.prism_announcement_service import PrismAnnouncementService

        source = request.form if request.method == "POST" else request.args
        account_id = (source.get("a") or "").strip()
        token = (source.get("t") or "").strip()
        account = (
            db.session.get(Account, account_id)
            if PrismAnnouncementService.verify_unsubscribe_token(account_id, token)
            else None
        )
        headers = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
        if account is None:
            page = _render_unsubscribe_page(email=None, opted_out=False, account_id="", token="")
            return page, 400, headers
        if request.method == "POST":
            action = source.get("action")
            if action in ("unsubscribe", "resubscribe"):
                PrismAnnouncementService.set_opted_out(account.id, action == "unsubscribe")
        opted_out = PrismAnnouncementService.is_opted_out(account.id)
        page = _render_unsubscribe_page(email=account.email, opted_out=opted_out, account_id=account_id, token=token)
        return page, 200, headers

    @app.route(f"{_URL_PREFIX}/api/admin/users", methods=["GET"])
    def api_admin_users():
        """Every registered account -- read-only visibility into who has
        signed up, for the data admin only (see _is_data_admin). Gated via
        _DATA_ADMIN_ONLY_EXACT_PATHS/_require_console_login, the exact same
        mechanism /api/observability already uses; this isn't a new admin
        concept, just a second thing the existing one tenant-membership
        check is allowed to see.

        is_data_admin per account reuses that same check (membership in
        the original/first tenant) rather than inventing a separate
        "admin" flag anywhere -- there's deliberately only one admin
        concept in this app, not two that could drift apart.
        """
        from extensions.ext_database import db
        from models.account import Account, Tenant, TenantAccountJoin
        from services.agentic_rag_session_service import get_data_tenant_id

        admin_tenant_id = get_data_tenant_id()

        accounts = db.session.query(Account).order_by(Account.created_at.desc()).all()
        account_ids = [a.id for a in accounts]

        joins = (
            db.session.query(TenantAccountJoin, Tenant.name)
            .join(Tenant, Tenant.id == TenantAccountJoin.tenant_id)
            .filter(TenantAccountJoin.account_id.in_(account_ids))
            .all()
            if account_ids
            else []
        )
        memberships_by_account: dict[str, list[dict]] = {}
        for join, tenant_name in joins:
            memberships_by_account.setdefault(join.account_id, []).append(
                {
                    "tenant_id": join.tenant_id,
                    "tenant_name": tenant_name,
                    "role": join.role,
                    "is_admin_tenant": join.tenant_id == admin_tenant_id,
                }
            )

        def _iso(dt):
            return dt.isoformat() + "Z" if dt else None

        users = []
        for a in accounts:
            memberships = memberships_by_account.get(a.id, [])
            users.append(
                {
                    "id": a.id,
                    "email": a.email,
                    "name": a.name,
                    "status": a.status,
                    "created_at": _iso(a.created_at),
                    "last_login_at": _iso(a.last_login_at),
                    "last_active_at": _iso(a.last_active_at),
                    "is_data_admin": any(m["is_admin_tenant"] for m in memberships),
                    "is_self": a.id == g.account.id,
                    "tenants": memberships,
                }
            )
        return jsonify({"users": users, "total": len(users)})

    @app.route(f"{_URL_PREFIX}/api/admin/users/<account_id>/status", methods=["POST"])
    def api_admin_user_status(account_id):
        """Ban or unban one account -- the one real lever this gives a data
        admin beyond read-only visibility. AccountStatus.BANNED is Dify's
        own real enum value, already checked on every authenticated request
        by AccountService.load_user (account_service.py) -- Prism's own
        auth (_authenticate_console_request above) goes through that exact
        same function, so flipping this status is immediately,
        infrastructure-wide effective with no new enforcement code needed.
        Confirmed live: nothing in Dify's own shipped product ever sets
        this value outside its test suite, so this route is the actual
        first real place it gets used.

        Only "active"/"banned" are accepted here -- not the full
        AccountStatus enum (pending/uninitialized/closed have different
        meanings this action was never meant to touch). Self-ban is
        refused outright: locking out the one data-admin account with no
        other way back in would be a real, hard-to-reverse mistake, not a
        hypothetical one.
        """
        from extensions.ext_database import db
        from models.account import Account, AccountStatus

        payload = request.get_json(silent=True) or {}
        new_status = (payload.get("status") or "").strip().lower()
        if new_status not in ("active", "banned"):
            return jsonify({"error": "status must be 'active' or 'banned'"}), 400

        target = db.session.query(Account).filter_by(id=account_id).first()
        if not target:
            return jsonify({"error": "Account not found"}), 404
        if target.id == g.account.id and new_status == "banned":
            return jsonify({"error": "You can't ban your own account."}), 400

        target.status = AccountStatus.BANNED if new_status == "banned" else AccountStatus.ACTIVE
        db.session.commit()
        if target.status == AccountStatus.BANNED:
            # A banned account's assistants lose access too, and stay locked
            # out if the account is later reinstated: new tokens are needed.
            from services.prism_access_token_service import PrismAccessTokenService

            from services.prism_oauth_service import PrismOAuthService

            PrismAccessTokenService.revoke_all_for_account(target.id)
            PrismOAuthService.revoke_all_for_account(target.id)
        return jsonify({"result": "success", "id": target.id, "status": target.status})

    @app.route(f"{_URL_PREFIX}/api/admin/users/<account_id>/revoke-shares", methods=["POST"])
    def api_admin_revoke_shares(account_id):
        """Un-share every session and local source this account owns --
        sharing is cross-tenant/global by design (see IetfLocalSource/
        IetfAgenticSessionShare's own docstrings), so banning someone's
        login doesn't retract whatever they'd already made visible to
        everyone else. This revokes that visibility directly rather than
        going through AgenticRagSessionService.set_session_shared/
        IetfImportService.set_local_source_shared, both of which require
        the CALLER to be the owner -- correct for a user managing their
        own sharing, wrong for an admin acting on someone else's.
        """
        from extensions.ext_database import db
        from models.account import Account
        from models.ietf_agentic_session_share import IetfAgenticSessionShare
        from models.ietf_local_source import IetfLocalSource
        from models.model import Conversation
        from services.agentic_rag_session_service import _PRISM_APP_ID

        target = db.session.query(Account).filter_by(id=account_id).first()
        if not target:
            return jsonify({"error": "Account not found"}), 404

        owned_conversation_ids = [
            row[0]
            for row in db.session.query(Conversation.id)
            .filter(Conversation.app_id == _PRISM_APP_ID, Conversation.from_account_id == account_id)
            .all()
        ]
        sessions_unshared = 0
        if owned_conversation_ids:
            sessions_unshared = (
                db.session.query(IetfAgenticSessionShare)
                .filter(
                    IetfAgenticSessionShare.conversation_id.in_(owned_conversation_ids),
                    IetfAgenticSessionShare.shared.is_(True),
                )
                .update({"shared": False}, synchronize_session=False)
            )

        sources_unshared = (
            db.session.query(IetfLocalSource)
            .filter(IetfLocalSource.owner_account_id == account_id, IetfLocalSource.shared.is_(True))
            .update({"shared": False}, synchronize_session=False)
        )
        db.session.commit()
        return jsonify(
            {"result": "success", "sessions_unshared": sessions_unshared, "sources_unshared": sources_unshared}
        )

    @app.route(f"{_URL_PREFIX}/api/admin/users/<account_id>/admin", methods=["POST"])
    def api_admin_set_admin(account_id):
        """Grant or revoke data-admin status for an account -- deliberately
        reuses _is_data_admin's own existing definition (membership in the
        original/first tenant) rather than adding a second "is_admin" flag
        anywhere that could drift out of sync with it. Granting just adds
        a TenantAccountJoin row into that tenant (role is irrelevant here,
        _is_data_admin checks membership only, not role); revoking removes
        it. Neither touches the account's own personal tenant or its
        membership there -- this is purely an additional join, so revoking
        it can never leave an account with zero tenants (the one real
        break AccountService.login's own tenant check guards against).
        """
        from extensions.ext_database import db
        from models.account import Account, TenantAccountJoin
        from services.agentic_rag_session_service import get_data_tenant_id

        payload = request.get_json(silent=True) or {}
        make_admin = payload.get("admin")
        if not isinstance(make_admin, bool):
            return jsonify({"error": "admin must be true or false"}), 400

        target = db.session.query(Account).filter_by(id=account_id).first()
        if not target:
            return jsonify({"error": "Account not found"}), 404
        if target.id == g.account.id and not make_admin:
            return jsonify({"error": "You can't revoke your own admin access."}), 400

        admin_tenant_id = get_data_tenant_id()
        existing = (
            db.session.query(TenantAccountJoin).filter_by(tenant_id=admin_tenant_id, account_id=account_id).first()
        )
        if make_admin:
            if not existing:
                db.session.add(TenantAccountJoin(tenant_id=admin_tenant_id, account_id=account_id, current=False))
                db.session.commit()
        else:
            if existing:
                db.session.delete(existing)
                db.session.commit()
        return jsonify({"result": "success", "id": target.id, "is_data_admin": make_admin})

    @app.route(f"{_URL_PREFIX}/api/admin/users/<account_id>", methods=["DELETE"])
    def api_admin_delete_user(account_id):
        """Remove an account entirely -- harder and less reversible than
        banning (which just blocks login and leaves everything else
        intact). Deliberately does NOT delete the account's local sources
        (IetfLocalSource rows): those point at downloaded drafts/RFCs/mail
        that are now a shared corpus other accounts' research depends on
        (see bulk_pull_all_rfcs.py et al.) -- destroying a person's account
        shouldn't also destroy data everyone else is using. Ownership is
        reassigned to this admin account instead, same "someone has to be
        the steward" reasoning as the rest of this file's ownership model;
        `shared` is left exactly as it was.

        Sessions are different -- those really are personal, so each is
        removed via AgenticRagSessionService.delete_session, the exact
        same proven path a user deleting their own session takes (real
        Conversation row delete + Celery cleanup of its Messages, plus
        this project's own IetfAgenticSessionShare row).
        """
        from extensions.ext_database import db
        from models.account import Account, Tenant, TenantAccountJoin
        from models.ietf_local_source import IetfLocalSource
        from models.model import Conversation
        from services.agentic_rag_session_service import _PRISM_APP_ID, AgenticRagSessionService

        target = db.session.query(Account).filter_by(id=account_id).first()
        if not target:
            return jsonify({"error": "Account not found"}), 404
        if target.id == g.account.id:
            return jsonify({"error": "You can't delete your own account."}), 400

        owned_conversation_ids = [
            row[0]
            for row in db.session.query(Conversation.id)
            .filter(Conversation.app_id == _PRISM_APP_ID, Conversation.from_account_id == account_id)
            .all()
        ]
        sessions_deleted = 0
        for conversation_id in owned_conversation_ids:
            if AgenticRagSessionService.delete_session(conversation_id, account=target):
                sessions_deleted += 1

        sources_reassigned = (
            db.session.query(IetfLocalSource)
            .filter(IetfLocalSource.owner_account_id == account_id)
            .update({"owner_account_id": g.account.id}, synchronize_session=False)
        )

        joins = db.session.query(TenantAccountJoin).filter_by(account_id=account_id).all()
        tenant_ids = {j.tenant_id for j in joins}
        for j in joins:
            db.session.delete(j)
        db.session.flush()
        tenants_deleted = 0
        for tenant_id in tenant_ids:
            remaining_members = db.session.query(TenantAccountJoin).filter_by(tenant_id=tenant_id).count()
            if remaining_members == 0:
                tenant = db.session.query(Tenant).filter_by(id=tenant_id).first()
                if tenant:
                    db.session.delete(tenant)
                    tenants_deleted += 1

        db.session.delete(target)
        db.session.commit()
        return jsonify(
            {
                "result": "success",
                "sessions_deleted": sessions_deleted,
                "sources_reassigned": sources_reassigned,
                "tenants_deleted": tenants_deleted,
            }
        )

    @app.route(f"{_URL_PREFIX}/api/sessions/<session_id>", methods=["GET"])
    def api_sessions_get(session_id):
        from services.agentic_rag_session_service import AgenticRagSessionService

        # Not a session id at all (e.g. an old link to the removed
        # /api/sessions/shared list): a 404, not a database error.
        try:
            uuid.UUID(session_id)
        except ValueError:
            return jsonify({"error": "session not found"}), 404
        # get_session_for_view, not get_session -- lets this account open a
        # session it doesn't own if the owner has shared it, read-only.
        session = AgenticRagSessionService.get_session_for_view(session_id, account=g.account)
        if session is None:
            return jsonify({"error": "session not found"}), 404
        from services.prism_shared_answers_service import PrismSharedAnswersService

        is_owner = session.from_account_id == g.account.id
        turns = AgenticRagSessionService.get_turns(session_id, account=g.account)
        shared = AgenticRagSessionService.get_session_shared(session_id)
        # A shared session names its author by name, never by email.
        owner_name = None if is_owner else PrismSharedAnswersService.author_name(session)
        helpful = (
            PrismSharedAnswersService.helpful_state(account=g.account, conversation_id=session_id) if shared else None
        )
        return jsonify(
            {
                "id": session.id,
                "title": session.name,
                "turns": turns,
                "model_provider": session.model_provider,
                "model_id": session.model_id,
                "is_owner": is_owner,
                "shared": shared,
                "owner_name": owner_name,
                "helpful": helpful,
                # +"Z": naive datetime that's actually UTC -- see
                # AgenticRagSessionService.list_sessions' own note on why.
                "updated_at": session.updated_at.isoformat() + "Z",
                # None when this session has never had a Track phrase run
                # saved against it -- see IetfSessionDecisionThread's own
                # docstring for why it's one slot, not a history.
                "decision_thread": AgenticRagSessionService.get_decision_thread(session_id),
            }
        )

    @app.route(f"{_URL_PREFIX}/api/sessions/<session_id>/share", methods=["POST"])
    def api_sessions_share(session_id):
        from services.agentic_rag_session_service import AgenticRagSessionService

        shared = bool((request.get_json(silent=True) or {}).get("shared"))
        result = AgenticRagSessionService.set_session_shared(session_id, account=g.account, shared=shared)
        if result.get("error"):
            return jsonify(result), 404
        return jsonify(result)

    # -- Shared answers: every shared investigation on one Q&A-style page,
    # instead of in everyone's session sidebar
    # (services/prism_shared_answers_service.py).
    @app.route(f"{_URL_PREFIX}/api/answers", methods=["GET"])
    def api_answers_browse():
        from services.prism_shared_answers_service import PrismSharedAnswersService, SharedAnswerError

        try:
            page = int(request.args.get("page") or 1)
            result = PrismSharedAnswersService.browse(
                account=g.account,
                query=(request.args.get("q") or "")[:200],
                tag=(request.args.get("tag") or "")[:100],
                sort=request.args.get("sort") or "newest",
                page=page,
            )
        except (SharedAnswerError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(result)

    @app.route(f"{_URL_PREFIX}/api/answers/<session_id>/helpful", methods=["POST"])
    def api_answers_helpful(session_id):
        from services.prism_shared_answers_service import PrismSharedAnswersService, SharedAnswerError

        helpful = bool((request.get_json(silent=True) or {}).get("helpful"))
        try:
            state = PrismSharedAnswersService.set_helpful(
                account=g.account, conversation_id=session_id, helpful=helpful
            )
        except SharedAnswerError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(state)

    @app.route(f"{_URL_PREFIX}/api/sessions/<session_id>", methods=["PATCH"])
    def api_sessions_rename(session_id):
        from services.agentic_rag_session_service import AgenticRagSessionService
        from services.errors.conversation import ConversationNotExistsError

        name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
        if not name:
            return jsonify({"error": "name is required"}), 400
        try:
            session = AgenticRagSessionService.rename_session(session_id, account=g.account, name=name[:200])
        except ConversationNotExistsError:
            return jsonify({"error": "session not found"}), 404
        return jsonify({"id": session.id, "title": session.name})

    @app.route(f"{_URL_PREFIX}/api/sessions/<session_id>", methods=["DELETE"])
    def api_sessions_delete(session_id):
        from services.agentic_rag_session_service import AgenticRagSessionService

        if not AgenticRagSessionService.delete_session(session_id, account=g.account):
            return jsonify({"error": "session not found"}), 404
        return jsonify({"ok": True})

    @app.route(f"{_URL_PREFIX}/api/messages/<message_id>/feedback", methods=["POST"])
    def api_message_feedback(message_id):
        from services.agentic_rag_session_service import AgenticRagSessionService
        from services.errors.message import MessageNotExistsError

        body = request.get_json(silent=True) or {}
        rating = body.get("rating")
        if rating not in ("like", "dislike", None):
            return jsonify({"error": "rating must be 'like', 'dislike', or null"}), 400
        try:
            result = AgenticRagSessionService.set_feedback(
                message_id=message_id, account=g.account, rating=rating, content=body.get("content")
            )
        except (MessageNotExistsError, ValueError) as exc:
            return jsonify({"error": str(exc) or "message not found"}), 404
        return jsonify(result)

    @app.route(f"{_URL_PREFIX}/api/research/<request_id>/cancel", methods=["POST"])
    def api_research_cancel(request_id):
        """Sets the cancel_event a Deep Dive/Panorama/Ask run is already
        checking (see ask()'s cancel_event param) -- a real stop, not just
        the client closing its own SSE connection, which doesn't touch the
        background thread the agent loop actually runs in.
        """
        cancel_event = _ACTIVE_CANCEL_EVENTS.get(request_id)
        if cancel_event is None:
            return jsonify({"error": "not found or already finished"}), 404
        cancel_event.set()
        return jsonify({"ok": True})

    def _demo_model_instance():
        """The viewing account's own default model, for topic-discover's
        roadmap detection and the family-search demo -- never the data
        workspace's (see get_own_model_instance). Raises
        OwnModelRequiredError when the account has none.
        """
        from services.agentic_rag_session_service import get_own_model_instance

        return get_own_model_instance(g.account.id)

    @app.route(f"{_URL_PREFIX}/api/family-search-demo/roots", methods=["GET"])
    def api_family_search_demo_roots():
        from services.family_search_demo_service import get_demo_roots

        return jsonify(get_demo_roots())

    @app.route(f"{_URL_PREFIX}/api/family-search-demo/check-root", methods=["GET"])
    def api_family_search_demo_check_root():
        """First hop: check the root's own (fake) mail archive; if empty,
        rank its relatives once and hand back the whole queue, so the
        frontend can walk it one confirmed step at a time without asking
        the backend to re-rank on every hop.
        """
        from services.family_search_demo_service import check_root

        query = (request.args.get("query") or "").strip()
        root = (request.args.get("root") or "").strip()
        if not query or not root:
            return jsonify({"error": "query and root are required"}), 400
        try:
            return jsonify(check_root(query, root, _demo_model_instance()))
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/family-search-demo/check-candidate", methods=["GET"])
    def api_family_search_demo_check_candidate():
        """One more hop, only ever called after the user confirms
        continuing -- checks a single already-ranked candidate's (fake)
        mail archive."""
        from services.family_search_demo_service import check_candidate

        query = (request.args.get("query") or "").strip()
        rfc_id = (request.args.get("rfc_id") or "").strip()
        if not query or not rfc_id:
            return jsonify({"error": "query and rfc_id are required"}), 400
        try:
            return jsonify(check_candidate(query, rfc_id, _demo_model_instance()))
        except Exception as exc:
            traceback.print_exc()
            return jsonify({"error": str(exc)}), 500

    @app.route(f"{_URL_PREFIX}/api/decision-thread", methods=["GET"])
    def api_decision_thread():
        from scripts.agentic_rag.ask_decision_agent import (
            decision_thread,
            resolve_plain_draft_name,
            trace_paragraph_lineage,
        )

        draft = (request.args.get("draft") or "").strip() or None
        query = (request.args.get("query") or "").strip()
        # Comma-separated alternative to query -- used by the automatic
        # post-answer tracking (runAsk's own extracted keyword candidates),
        # never by the manual Track phrase box (which still sends one
        # free-text phrase via query). decision_thread() AND-matches every
        # keyword in the list instead of one exact phrase -- see its own
        # docstring for why ("backoff" + "ECN" together, not either alone).
        keywords = [k.strip() for k in (request.args.get("keywords") or "").split(",") if k.strip()]
        # Set only by the Document viewer's "Track this decision": the
        # exact text a paragraph/line click selected, plus which section
        # it's in. Its presence switches this whole request to
        # trace_paragraph_lineage (paragraph-lineage tracing) instead of
        # decision_thread's own keyword search -- a second, parallel way
        # to run Decision history, not a replacement; manually typing a
        # keyword into the Track phrase box never sends this.
        selected_text = (request.args.get("selected_text") or "").strip() or None
        section_hint = (request.args.get("section") or "").strip() or None
        if not query and not keywords and not selected_text:
            return jsonify({"error": "query or keywords is required"}), 400
        query_arg = keywords if keywords else query
        account_id = g.account.id
        session_id = request.args.get("session_id") or None
        # Same model the user already picked for the main composer -- without
        # this, every Track phrase run silently fell back to decision_thread's
        # own hardcoded default (empty provider/model -> this tenant's system
        # default), ignoring whatever stronger/different model the outside
        # question actually used.
        model_provider = request.args.get("model_provider") or None
        model_name = request.args.get("model_name") or None
        model_kwargs = (
            {"model_provider": model_provider, "model_name": model_name} if model_provider and model_name else {}
        )

        def work(on_event):
            nonlocal session_id
            if selected_text:
                if not draft or not section_hint:
                    raise ValueError("Paragraph tracking needs both a document and the section it's in.")
                result = trace_paragraph_lineage(
                    resolve_plain_draft_name(draft),
                    section_hint,
                    selected_text,
                    on_event=on_event,
                    viewer_account_id=account_id,
                    **model_kwargs,
                )
            else:
                result = decision_thread(
                    draft,
                    query_arg,
                    on_event=on_event,
                    viewer_account_id=account_id,
                    section_hint=section_hint,
                    **model_kwargs,
                )
            # Creates its own session if none was given -- confirmed live
            # this gap was real: a user who opens Decision history and runs
            # Track phrase WITHOUT first asking a main question in that
            # investigation (or whose main question's session_id never
            # made it back to the browser, e.g. they navigated away while
            # it was still streaming) had nothing for this to save against,
            # so it silently stayed unsaved every time. Mirrors
            # _make_research_work's own lazy session creation exactly, so
            # Track phrase is no longer dependent on the main Ask flow
            # having run first.
            from extensions.ext_database import db
            from models.account import Account
            from services.agentic_rag_session_service import AgenticRagSessionService

            account = db.session.query(Account).filter_by(id=account_id).first()
            if account is not None:
                # result["query"] (decision_thread's own display_query) is
                # always a plain string regardless of which input mode was
                # used -- query_arg itself may be the keywords list.
                display_query = result.get("query") or query
                if not session_id:
                    session = AgenticRagSessionService.create_session(
                        title_seed=f"Within: {display_query}", account=account
                    )
                    session_id = session.id
                # result["draft_name"] (both trace_paragraph_lineage and
                # decision_thread always return it) is the real, resolved
                # draft name -- raw `draft` can be an "RFC NNNN" label
                # instead (the Document viewer's poTrackPassageBtn sets
                # poThreadDraftEl.value from currentDocument.doc_id, which
                # is "RFC 9000"-shaped when viewing a published RFC's own
                # text, not a draft). Saving the raw value here meant a
                # reopened session's document picker showed a bare "RFC
                # 3168" with no matching catalog entry at all -- no draft
                # name, no RFC pill either, unlike every other session's
                # picker (see openSession's own poDraftEl restore, which
                # only knows how to match a real draft name).
                AgenticRagSessionService.save_decision_thread(
                    session_id,
                    account=account,
                    draft_hint=result.get("draft_name") or draft or "",
                    query=display_query,
                    model_provider=model_provider or "",
                    model_name=model_name or "",
                    data=result,
                )
            result["session_id"] = session_id
            return result

        return _sse_stream(app, work)

    print(f"Prism spectrum UI running -- open http://0.0.0.0:{_SPECTRUM_PORT}/ in your browser")
    # Same app object, same route table (including every /api/* route) bound
    # to a second port in its own thread -- index() (above) is the only
    # place that forks behavior between the two, by which port the request
    # actually arrived on. This avoids standing up a second process, a
    # second set of route registrations, or any cross-origin/CORS concern
    # between the two pages, since each port serves its own page and APIs
    # from the same origin.
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=_SPECTRUM_PORT, debug=False, threaded=True),
        daemon=True,
    ).start()

    print("Decision Rationale Agent UI running -- open http://0.0.0.0:8765/ in your browser")
    # threaded=True: an open SSE stream (ask/decision-thread) holds its
    # connection for as long as the background work takes -- without this,
    # Werkzeug's dev server would block every other request (even loading
    # the sidebar's /api/tools) until that one stream finished.
    app.run(host="0.0.0.0", port=8765, debug=False, threaded=True)


if __name__ == "__main__":
    main()
