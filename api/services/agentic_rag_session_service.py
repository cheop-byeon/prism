import contextlib
import json
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import or_
from sqlalchemy import text as sa_text

from core.app.entities.app_invoke_entities import InvokeFrom
from extensions.ext_database import db
from libs.datetime_utils import naive_utc_now
from libs.infinite_scroll_pagination import InfiniteScrollPagination
from models import Account, Tenant
from models.account import TenantAccountJoin, TenantAccountRole
from models.enums import ConversationFromSource, CreatorUserRole, FeedbackRating
from models.model import App, AppMode, Conversation, Message, MessageAgentThought, MessageFeedback
from services import agentic_rag_conversations as conversations
from services.conversation_service import ConversationService
from services.errors.conversation import ConversationNotExistsError

# Prism has no real per-invocation surface of its own (WEB_APP/SERVICE_API
# don't apply -- it's neither Dify's web app nor an API caller); DEBUGGER is
# the closest fit for "an internal console tool", and since every Prism
# Conversation leaves invoke_from unset (None), the session list query's own
# `Conversation.invoke_from.is_(None) OR == invoke_from` filter matches
# regardless of which value is passed here -- this is mostly documentation.
_INVOKE_FROM = InvokeFrom.DEBUGGER

# Not a real `apps` row -- Conversation/Message.app_id has no DB-level FK
# constraint (confirmed in models/model.py), and ask_decision_agent.py's own
# module docstring explains why Prism can never be a normal Studio-configured
# app: Dify's real agent runner (core/agent/fc_agent_runner.py) has no
# tool_choice/forced-tool concept at all, which is exactly the reliability
# gap Prism's safety nets (forced mailarchive search, forced verify_answer,
# forced discovery) exist to close -- routing through that runner would
# silently reintroduce the fabricated-source bug this whole effort fixed.
# So this fixed id anchors every Prism Conversation/Message under one stable
# identity (for cost/token columns, real auth-scoped ownership, etc.)
# without pretending it's a real, Studio-visible App.
_PRISM_APP_ID = "8f21c3f0-6b0a-4b8e-9b2b-6f6a8f6e6c3a"
_PRISM_APP_NAME = "Prism"

# FIFO cap on turns fed back into a prompt as history -- mirrors the
# row-count half of Dify's own TokenBufferMemory; kept simple since Prism's
# turns run far longer than a normal chat message, so a token-precise budget
# would need a live model_instance this service doesn't have.
_HISTORY_TURN_LIMIT = 12


def _prism_app(tenant_id: str = "") -> App:
    """A transient (never persisted) App instance. ConversationService's
    methods only ever read .id/.name/.tenant_id off the app_model they're
    given -- never query the `apps` table through it -- so it doesn't need
    a real row; tenant_id only matters for the auto-naming LLM call.
    """
    return App(
        id=_PRISM_APP_ID,
        tenant_id=tenant_id,
        name=_PRISM_APP_NAME,
        mode=AppMode.AGENT_CHAT,
        enable_site=False,
        enable_api=False,
    )


def get_owned_tenant_id(account: Account) -> str | None:
    """The tenant this account itself owns, if any -- their real, personal
    Dify workspace (every self-service sign-up gets exactly one, as the
    owner: see RegisterService.register -> TenantService.create_tenant).
    None for an account that only ever joined other tenants (e.g. invited
    into the shared admin tenant as a normal member without ever
    self-registering their own) -- there's no personal workspace to point
    bring-your-own-key at in that case.

    Deliberately filters on role == owner, not "any tenant this account
    belongs to" -- an account can belong to several (their own, plus any
    they were invited into), and only the one they own is truly theirs to
    configure model credentials for. The admin account's own tenant (the
    one with all the real IETF data) is not special-cased here: it comes
    back the same way, since the admin owns it too, and using their own
    tenant for BYOK is exactly correct for them as well.
    """
    join = (
        db.session.query(TenantAccountJoin)
        .filter(TenantAccountJoin.account_id == account.id, TenantAccountJoin.role == TenantAccountRole.OWNER)
        .first()
    )
    return join.tenant_id if join else None


class OwnModelRequiredError(Exception):
    """An account asked Prism to run a model, but has no model of its own.

    Prism never runs a model on another account's credentials -- not the
    data workspace's, not an invited workspace's -- so this is raised
    instead of falling back. The message is shown to the user as-is.
    """

    def __init__(self, detail: str = ""):
        message = (
            "Prism needs your own model to run this. In Settings > Model Provider, add your own API key "
            "(for example OpenRouter) or your institution's model access (for example UiO GPT). "
            "Prism never uses another account's keys."
        )
        super().__init__(f"{message} ({detail})" if detail else message)


def get_own_model_instance(account_id: str | None, model_provider: str | None = None, model_name: str | None = None):
    """The ModelInstance for a Prism model call made on behalf of
    `account_id`, resolved ONLY against the workspace that account owns
    and ONLY with credentials saved in that workspace.

    - No owned workspace -> OwnModelRequiredError (never the data tenant).
    - No provider given -> that workspace's own default LLM; none set ->
      OwnModelRequiredError.
    - require_custom_credentials=True: the workspace's own saved key, never
      a hosted/system credential, and no fallback when it is missing.

    Every web-facing model call in Prism goes through here; callers must
    not build a ModelManager for any other tenant on a user's behalf.
    """
    from core.errors.error import ProviderTokenNotInitError
    from core.model_manager import ModelManager
    from core.plugin.impl.model_runtime_factory import create_plugin_provider_manager
    from graphon.model_runtime.entities.model_entities import ModelType

    if not account_id:
        raise OwnModelRequiredError("no account")
    account = db.session.get(Account, account_id)
    tenant_id = get_owned_tenant_id(account) if account is not None else None
    if not tenant_id:
        raise OwnModelRequiredError("no workspace of your own")

    provider = model_provider or ""
    model = model_name or ""
    if not provider or not model:
        default = create_plugin_provider_manager(tenant_id=tenant_id).get_default_model(
            tenant_id=tenant_id, model_type=ModelType.LLM
        )
        if default is None:
            raise OwnModelRequiredError("no default model set")
        provider, model = default.provider.provider, default.model

    try:
        return ModelManager.for_tenant(tenant_id=tenant_id).get_model_instance(
            tenant_id=tenant_id,
            provider=provider,
            model_type=ModelType.LLM,
            model=model,
            require_custom_credentials=True,
        )
    except ProviderTokenNotInitError as exc:
        raise OwnModelRequiredError(f"no key saved for {provider}") from exc


def get_data_tenant_id() -> str:
    """The tenant holding the real IETF datasets: the one Dify's own
    /install setup created, behind INIT_PASSWORD. Its members are Prism's
    data admins; self-service sign-ups each get a separate personal tenant.

    Identified as the oldest tenant -- every console route (sign-up
    included) is gated on setup_required, so no other tenant can exist
    before setup's. Replaces a bare, unordered Tenant.first(), which
    Postgres may answer with any row once sign-ups add more tenants.
    """
    tenant = db.session.query(Tenant).order_by(Tenant.created_at.asc(), Tenant.id.asc()).first()
    if tenant is None:
        raise RuntimeError("No tenant exists yet -- complete Dify's /install setup first.")
    return tenant.id


class AgenticRagSessionService:
    """CRUD and history assembly for Prism's conversations -- backed by
    Dify's real Conversation/Message tables instead of a bespoke pair, so
    sessions inherit cost/token columns, real auth-scoped ownership, and
    whatever else already consumes Message rows. Prism's own agent loop
    (ask_decision_agent.ask()) is untouched; see _PRISM_APP_ID above for why
    this can't instead become a normal Studio-configured app.
    """

    @staticmethod
    def create_session(*, title_seed: str, account: Account) -> Conversation:
        first_line = title_seed.strip().splitlines()[0] if title_seed.strip() else "Untitled"
        conversation = Conversation(
            app_id=_PRISM_APP_ID,
            mode=AppMode.AGENT_CHAT.value,
            name=first_line[:200],
            _inputs={},
            introduction="",
            system_instruction="",
            system_instruction_tokens=0,
            status="normal",
            from_source=ConversationFromSource.CONSOLE,
            from_end_user_id=None,
            from_account_id=account.id,
        )
        db.session.add(conversation)
        db.session.commit()
        return conversation

    @staticmethod
    def get_session(session_id: str, *, account: Account) -> Conversation | None:
        try:
            return ConversationService.get_conversation(_prism_app(), session_id, account, session=db.session())
        except ConversationNotExistsError:
            return None

    @staticmethod
    def get_session_for_view(session_id: str, *, account: Account) -> Conversation | None:
        """Like get_session, but also returns a session this account does
        NOT own if its owner has explicitly marked it shared -- read-only:
        only used for viewing (get_turns), never by rename/delete/share
        itself, which all stay on get_session's strict ownership check.
        """
        owned = AgenticRagSessionService.get_session(session_id, account=account)
        if owned is not None:
            return owned
        if not AgenticRagSessionService.get_session_shared(session_id):
            return None
        return (
            db.session.query(Conversation)
            .filter(
                Conversation.id == session_id,
                Conversation.app_id == _PRISM_APP_ID,
                Conversation.from_source == ConversationFromSource.CONSOLE,
                Conversation.is_deleted.is_(False),
            )
            .first()
        )

    @staticmethod
    def get_session_shared(session_id: str) -> bool:
        from models.ietf_agentic_session_share import IetfAgenticSessionShare

        row = db.session.query(IetfAgenticSessionShare).filter_by(conversation_id=session_id).first()
        return bool(row and row.shared)

    @staticmethod
    def _shared_map(conversation_ids: list[str]) -> dict[str, bool]:
        from models.ietf_agentic_session_share import IetfAgenticSessionShare

        if not conversation_ids:
            return {}
        rows = (
            db.session.query(IetfAgenticSessionShare.conversation_id, IetfAgenticSessionShare.shared)
            .filter(IetfAgenticSessionShare.conversation_id.in_(conversation_ids))
            .all()
        )
        return {row[0]: row[1] for row in rows}

    @staticmethod
    def set_session_shared(session_id: str, *, account: Account, shared: bool) -> dict:
        """Only the owning account may flip this -- same convention as
        IetfImportService.set_local_source_shared: an {"error": ...} dict
        for a caller-facing failure rather than raising, so the route can
        jsonify it directly.
        """
        from models.ietf_agentic_session_share import IetfAgenticSessionShare

        conversation = AgenticRagSessionService.get_session(session_id, account=account)
        if conversation is None:
            return {"error": "session not found"}
        row = db.session.query(IetfAgenticSessionShare).filter_by(conversation_id=session_id).first()
        if row is None:
            row = IetfAgenticSessionShare(conversation_id=session_id, shared=shared)
            db.session.add(row)
        else:
            row.shared = shared
        db.session.commit()
        return {"session_id": session_id, "shared": shared}

    @staticmethod
    def save_decision_thread(
        session_id: str,
        *,
        account: Account,
        draft_hint: str,
        query: str,
        model_provider: str,
        model_name: str,
        data: dict,
    ) -> None:
        """Upserts this session's one Decision history slot (see
        IetfSessionDecisionThread's own docstring for why it's a single
        slot, not a history). Owner-only, same convention as
        set_session_shared -- a no-op (not an error) for anyone else, so a
        non-owner running Track phrase on a shared session still sees
        their own live result without silently overwriting the owner's
        saved one.
        """
        from models.ietf_session_decision_thread import IetfSessionDecisionThread

        conversation = AgenticRagSessionService.get_session(session_id, account=account)
        if conversation is None:
            return
        row = db.session.query(IetfSessionDecisionThread).filter_by(conversation_id=session_id).first()
        if row is None:
            row = IetfSessionDecisionThread(conversation_id=session_id)
            db.session.add(row)
        row.draft_hint = draft_hint or ""
        row.query = query
        row.model_provider = model_provider or ""
        row.model_name = model_name or ""
        row.data = json.dumps(data)
        # Mirrors append_turn's own Conversation.model_provider/model_id
        # update -- same "remembers whichever model a session last
        # actually used" semantics, just for a Track-phrase/paragraph-trace
        # run instead of a main Ask() turn. Without this, a session whose
        # ONLY activity was ever a Decision history run (the lazy
        # session-creation path above, or more generally any session a
        # Track phrase run touched most recently) left Conversation's own
        # columns untouched: the frontend's session-reopen code reads only
        # those columns to restore the model picker, so it either kept
        # whatever model happened to still be sitting in the picker from
        # whichever OTHER session was open before (looks like the wrong
        # session's model got "cached") or, on a fresh page load with no
        # leftover picker state, fell back to the picker's own blank/first
        # option -- confirmed live as "reverted to default provider and
        # default model after refresh".
        if model_provider and model_name:
            conversation.model_provider = model_provider
            conversation.model_id = model_name
        db.session.commit()

    @staticmethod
    def get_decision_thread(session_id: str) -> dict | None:
        """Read-only -- no ownership check here, same reasoning as
        get_turns: callers already resolved session_id through
        get_session_for_view, so a shared session's tracked phrase is
        visible read-only to whoever it was shared with too.
        """
        from models.ietf_session_decision_thread import IetfSessionDecisionThread

        row = db.session.query(IetfSessionDecisionThread).filter_by(conversation_id=session_id).first()
        if row is None:
            return None
        return {
            "draft_hint": row.draft_hint,
            "query": row.query,
            "model_provider": row.model_provider,
            "model_name": row.model_name,
            "data": json.loads(row.data),
        }

    @staticmethod
    def list_sessions(*, account: Account, last_id: str | None = None, limit: int = 30) -> dict:
        """Real cursor pagination (the same query a normal Dify app's conversation
        list used before 1.19) instead
        of a flat limit=200 query that silently dropped anything older.
        """
        pagination: InfiniteScrollPagination = conversations.paginate(
            session=db.session(),
            app_model=_prism_app(),
            account=account,
            last_id=last_id,
            limit=limit,
            invoke_from=_INVOKE_FROM,
        )
        shared_map = AgenticRagSessionService._shared_map([row.id for row in pagination.data])
        return {
            "sessions": [
                {
                    "id": row.id,
                    "title": row.name,
                    # +"Z": row.updated_at is a naive datetime (no tzinfo)
                    # that's actually always UTC -- without an explicit
                    # marker, JS's `new Date(...)` parses a timezone-less
                    # ISO string as LOCAL time instead, confirmed live to
                    # show "2h ago" for a session updated seconds earlier
                    # on a UTC+2 browser (Oslo, October/CEST).
                    "updated_at": row.updated_at.isoformat() + "Z",
                    "model_provider": row.model_provider,
                    "model_id": row.model_id,
                    "is_owner": True,
                    "shared": shared_map.get(row.id, False),
                }
                for row in pagination.data
            ],
            "has_more": pagination.has_more,
        }

    @staticmethod
    def search_sessions(*, account: Account, query: str, limit: int = 30) -> list[dict]:
        """Searches session titles AND the actual query/answer text of every
        turn within them -- not just titles, since the point of searching
        past sessions is finding a conversation by what was actually
        discussed (a phrase from an answer, a draft name mentioned mid-turn),
        not just whatever auto-generated title it happened to get. Scoped to
        this account's own sessions only, same as list_sessions. Not cursor-
        paginated (unlike list_sessions) -- a capped, most-recent-first list
        is the right shape for a search result, not something you page
        through indefinitely.
        """
        term = query.strip()
        if not term:
            return []
        like_term = f"%{term}%"

        # Match on conversation id only (not the full Conversation.distinct(),
        # which Postgres rejects -- it has no equality operator for the
        # json-typed inputs/override_model_configs columns), then fetch the
        # full rows in a second pass.
        matching_ids = (
            db.session.query(Conversation.id)
            .outerjoin(Message, Message.conversation_id == Conversation.id)
            .filter(
                Conversation.app_id == _PRISM_APP_ID,
                Conversation.from_source == ConversationFromSource.CONSOLE,
                Conversation.from_account_id == account.id,
                Conversation.is_deleted.is_(False),
                or_(
                    Conversation.name.ilike(like_term),
                    Message.query.ilike(like_term),
                    Message.answer.ilike(like_term),
                ),
            )
            .distinct()
        )
        rows = (
            db.session.query(Conversation)
            .filter(Conversation.id.in_(matching_ids))
            .order_by(Conversation.updated_at.desc())
            .limit(limit)
            .all()
        )
        shared_map = AgenticRagSessionService._shared_map([row.id for row in rows])
        return [
            {
                "id": row.id,
                "title": row.name,
                "updated_at": row.updated_at.isoformat() + "Z",  # see list_sessions' own note
                "model_provider": row.model_provider,
                "model_id": row.model_id,
                "is_owner": True,
                "shared": shared_map.get(row.id, False),
            }
            for row in rows
        ]

    @staticmethod
    def delete_session(session_id: str, *, account: Account) -> bool:
        from models.ietf_agentic_session_share import IetfAgenticSessionShare

        try:
            conversations.delete(
                session=db.session(),
                app_model=_prism_app(get_data_tenant_id()),
                conversation_id=session_id,
                account=account,
            )
        except ConversationNotExistsError:
            return False
        # IetfAgenticSessionShare is this project's own table, not part of
        # Dify's core delete_conversation_related_data cleanup -- deleted
        # synchronously here (a single row by its unique conversation_id,
        # not worth a background task) rather than left behind pointing at
        # a conversation_id that no longer exists.
        db.session.query(IetfAgenticSessionShare).filter_by(conversation_id=session_id).delete()
        db.session.commit()
        return True

    @staticmethod
    def get_turns(session_id: str, *, account: Account) -> list[dict]:
        # get_session_for_view, not get_session -- viewing (unlike rename/
        # delete/share) is allowed for a session someone else owns if
        # they've shared it.
        conversation = AgenticRagSessionService.get_session_for_view(session_id, account=account)
        if conversation is None:
            return []
        rows = (
            db.session.query(Message)
            .filter(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc())
            .all()
        )
        turns = []
        for row in rows:
            meta = json.loads(row.message_metadata) if row.message_metadata else {}
            # Not Message.admin_feedback -- that property matches on
            # from_source alone (at most one "admin" in a normal Dify app),
            # which would show one Prism user another's feedback on a
            # shared message. Scoped to this account explicitly instead.
            feedback_row = (
                db.session.query(MessageFeedback)
                .filter(MessageFeedback.message_id == row.id, MessageFeedback.from_account_id == account.id)
                .first()
            )
            thought_rows = (
                db.session.query(MessageAgentThought)
                .filter(MessageAgentThought.message_id == row.id)
                .order_by(MessageAgentThought.position.asc())
                .all()
            )
            trace = [
                {
                    "tool": thought.tool,
                    "args": json.loads(thought.tool_input) if thought.tool_input else {},
                    "iteration": thought.position,
                    "forced": json.loads(thought.tool_meta_str or "{}").get("forced", False),
                    "observation_preview": thought.observation,
                }
                for thought in thought_rows
            ]
            turns.append(
                {
                    "message_id": row.id,
                    "tier": meta.get("tier", "ask"),
                    "query": row.query,
                    "answer": row.answer,
                    "trace": trace,
                    "claim_labels": meta.get("claim_labels", {}),
                    "evidence": meta.get("evidence", []),
                    "draft": meta.get("draft"),
                    # Older turns saved before this field existed have no
                    # key for it at all -- "ok" (not "not_run") is the
                    # right default for those, so a pre-existing session
                    # doesn't suddenly show an unverified banner it never
                    # had; only a turn that actually recorded a status
                    # shows one.
                    "verify_status": meta.get("verify_status", "ok"),
                    "created_at": row.created_at.isoformat() + "Z",  # see list_sessions' own note
                    "feedback": feedback_row.rating.value if feedback_row else None,
                    "usage": {
                        "prompt_tokens": row.message_tokens,
                        "completion_tokens": row.answer_tokens,
                        "total_tokens": row.message_tokens + row.answer_tokens,
                        "total_price": float(row.total_price) if row.total_price is not None else 0.0,
                        "currency": row.currency,
                        "latency": row.provider_response_latency,
                    },
                }
            )
        return turns

    @staticmethod
    def get_history_for_prompt(session_id: str, *, account: Account, limit: int = _HISTORY_TURN_LIMIT) -> list[dict]:
        return AgenticRagSessionService.get_turns(session_id, account=account)[-limit:]

    @staticmethod
    def append_turn(
        *,
        session_id: str,
        account: Account,
        tier: str,
        query: str,
        answer: str,
        trace: list | None,
        usage: dict | None,
        model_provider: str | None = None,
        model_name: str | None = None,
        claim_labels: dict | None = None,
        evidence: list | None = None,
        draft: str | None = None,
        verify_status: str | None = None,
    ) -> str:
        usage = usage or {}
        message = Message(
            app_id=_PRISM_APP_ID,
            conversation_id=session_id,
            _inputs={},
            query=query,
            message="",
            message_tokens=usage.get("prompt_tokens", 0),
            message_unit_price=0,
            message_price_unit=0,
            answer=answer,
            answer_tokens=usage.get("completion_tokens", 0),
            answer_unit_price=0,
            answer_price_unit=0,
            provider_response_latency=usage.get("latency", 0.0),
            total_price=usage.get("total_price", Decimal(0)),
            currency=usage.get("currency", "USD"),
            from_source=ConversationFromSource.CONSOLE,
            from_end_user_id=None,
            from_account_id=account.id,
            app_mode=AppMode.AGENT_CHAT,
            # claim_labels/evidence: same rationale as tier above -- a JSON
            # blob here rather than real columns/tables, since (unlike
            # trace's tool calls) these aren't queried or joined on, just
            # replayed back to the frontend as-is when a session reopens.
            # JSON object keys are always strings, so claim_labels'
            # {citation_number: status} round-trips as string keys after
            # this -- already true of the live (non-reloaded) SSE path too,
            # via jsonify, so both paths hand the frontend the same shape.
            message_metadata=json.dumps(
                {
                    "tier": tier,
                    "claim_labels": claim_labels or {},
                    "evidence": evidence or [],
                    "draft": draft,
                    # "ok" / "failed" / "not_run" -- see ask_decision_agent.py's
                    # own verify_status docstring. Distinct from claim_labels
                    # being empty: that alone can't tell a reader "the
                    # verifier rejected every citation" apart from "the
                    # verifier never got to run at all" (confirmed live,
                    # twice: an iteration-budget exhaustion and a gpt.uio.no
                    # timeout that both left claim_labels at {} with no
                    # signal of which happened), so the frontend reads this
                    # instead of trying to infer it from an empty dict.
                    "verify_status": verify_status or "not_run",
                }
            ),
        )
        db.session.add(message)
        db.session.flush()  # populate message.id before the thoughts below reference it

        # One real MessageAgentThought row per tool call, not a JSON blob in
        # message_metadata -- tool/tool_input/observation map directly onto
        # what ask_decision_agent.py's trace entries already carry, and this
        # is the same table/shape Dify's own message_fields.py already knows
        # how to serialize for agent-thought rendering elsewhere.
        for position, entry in enumerate(trace or []):
            db.session.add(
                MessageAgentThought(
                    message_id=message.id,
                    position=position,
                    created_by_role=CreatorUserRole.ACCOUNT,
                    created_by=account.id,
                    tool=entry.get("tool"),
                    tool_input=json.dumps(entry.get("args") or {}),
                    observation=entry.get("observation_preview"),
                    tool_meta_str=json.dumps({"forced": entry.get("forced", False)}),
                )
            )

        conversation = db.session.query(Conversation).filter(Conversation.id == session_id).first()
        is_first_turn = False
        if conversation is not None:
            conversation.updated_at = naive_utc_now()
            conversation.dialogue_count = (conversation.dialogue_count or 0) + 1
            is_first_turn = conversation.dialogue_count == 1
            # Conversation.model_provider/model_id are real, otherwise-unused
            # columns on this same row -- remembers whichever model a
            # session last actually used, so reopening it can pre-select the
            # same one instead of every session silently reverting to
            # ask()'s hardcoded default.
            if model_provider and model_name:
                conversation.model_provider = model_provider
                conversation.model_id = model_name
        db.session.commit()

        if is_first_turn and conversation is not None:
            # Reuses Dify's own conversation-naming LLM call -- the same one
            # a real chat app gets -- instead of hand-rolling a second title
            # generator now that this is a real Conversation row. Runs on
            # the asking account's OWN workspace default model, never the
            # data workspace's: with no workspace of its own, the session
            # simply keeps its first-line title.
            tenant_id = get_owned_tenant_id(account)
            if tenant_id:
                with contextlib.suppress(Exception):
                    conversations.auto_generate_name(
                        session=db.session(), app_model=_prism_app(tenant_id), conversation=conversation
                    )

        return message.id

    @staticmethod
    def set_feedback(*, message_id: str, account: Account, rating: str | None, content: str | None = None) -> dict:
        """Thumbs up/down on one answer -- toggles/clears/updates the account's
        MessageFeedback row (the behaviour of Dify's pre-1.19 create_feedback);
        rating=None clears existing feedback, matching that method's own
        contract. Real per-answer quality signal to query later, where Prism
        previously had none at all.
        """
        parsed_rating = FeedbackRating(rating) if rating else None
        feedback = conversations.set_feedback(
            session=db.session(),
            app_model=_prism_app(),
            message_id=message_id,
            account=account,
            rating=parsed_rating,
            content=content,
        )
        if parsed_rating is None or feedback is None:
            return {"rating": None, "content": None}
        return {"rating": feedback.rating.value, "content": feedback.content}

    @staticmethod
    def rename_session(session_id: str, *, account: Account, name: str) -> Conversation:
        """Looks the conversation up through ConversationService.get_conversation --
        looking the conversation up scoped to this account (raises
        ConversationNotExistsError otherwise) and committing the change.
        """
        return conversations.rename(
            session=db.session(), app_model=_prism_app(), conversation_id=session_id, account=account, name=name
        )

    @staticmethod
    def get_observability_stats(*, days: int = 30) -> dict:
        """Org-wide usage/cost/quality trends across every Prism account --
        not one account's own sessions, so this is for the data-admin gate,
        not every logged-in account.

        Adapted from controllers/console/app/statistic.py's own daily-
        messages/token-costs/average-response-time/user-satisfaction-rate
        queries (same tables, same idea: bucket by day, cheap SQL, no
        external tracing service) rather than reusing those routes
        directly -- they're wired to a real, persisted App row via
        @get_app_model, and _PRISM_APP_ID is deliberately a transient one
        (see _prism_app's docstring). Two deliberate simplifications since
        Prism has exactly one deployment, not many tenants: dates are
        grouped in UTC (Dify's version converts to each viewing account's
        own timezone) and there's no invoke_from filter (Prism never sets
        it -- there's no "debugger" concept here to exclude).

        Tool-call frequency has no Dify equivalent to adapt -- Dify's own
        stats don't know Prism's agent makes tool calls at all -- so it's
        built from scratch from MessageAgentThought, the same table
        append_turn already writes one row per tool call into.
        """
        since = naive_utc_now() - timedelta(days=days)

        daily_metrics = (
            db.session.execute(
                sa_text("""
                SELECT
                    DATE(created_at) AS date,
                    COUNT(*) AS turns,
                    COALESCE(SUM(message_tokens) + SUM(answer_tokens), 0) AS tokens,
                    COALESCE(SUM(total_price), 0) AS cost,
                    COALESCE(AVG(provider_response_latency), 0) AS avg_latency
                FROM messages
                WHERE app_id = :app_id AND created_at >= :since
                GROUP BY date
                ORDER BY date
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .all()
        )

        daily_satisfaction = (
            db.session.execute(
                sa_text("""
                SELECT
                    DATE(m.created_at) AS date,
                    COUNT(m.id) AS message_count,
                    COUNT(mf.id) AS like_count
                FROM messages m
                LEFT JOIN message_feedbacks mf ON mf.message_id = m.id AND mf.rating = 'like'
                WHERE m.app_id = :app_id AND m.created_at >= :since
                GROUP BY date
                ORDER BY date
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .all()
        )
        satisfaction_by_date = {
            row["date"]: (row["like_count"] / row["message_count"] * 100) if row["message_count"] else 0.0
            for row in daily_satisfaction
        }

        daily = [
            {
                "date": str(row["date"]),
                "turns": row["turns"],
                "tokens": row["tokens"],
                "cost": float(row["cost"]),
                "avg_latency": round(float(row["avg_latency"]), 2),
                "satisfaction_pct": round(satisfaction_by_date.get(row["date"], 0.0), 1),
            }
            for row in daily_metrics
        ]

        tool_usage_rows = (
            db.session.execute(
                sa_text("""
                SELECT mat.tool AS tool, COUNT(*) AS calls
                FROM message_agent_thoughts mat
                JOIN messages m ON m.id = mat.message_id
                WHERE m.app_id = :app_id AND m.created_at >= :since AND mat.tool IS NOT NULL AND mat.tool != ''
                GROUP BY mat.tool
                ORDER BY calls DESC
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .all()
        )
        tool_usage = [{"tool": row["tool"], "calls": row["calls"]} for row in tool_usage_rows]

        totals_row = (
            db.session.execute(
                sa_text("""
                SELECT
                    COUNT(*) AS turns,
                    COALESCE(SUM(message_tokens) + SUM(answer_tokens), 0) AS tokens,
                    COALESCE(SUM(total_price), 0) AS cost,
                    COALESCE(AVG(provider_response_latency), 0) AS avg_latency,
                    COUNT(DISTINCT conversation_id) AS sessions,
                    COUNT(DISTINCT from_account_id) AS accounts
                FROM messages
                WHERE app_id = :app_id AND created_at >= :since
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .one()
        )
        totals_satisfaction_row = (
            db.session.execute(
                sa_text("""
                SELECT COUNT(m.id) AS message_count, COUNT(mf.id) AS like_count
                FROM messages m
                LEFT JOIN message_feedbacks mf ON mf.message_id = m.id AND mf.rating = 'like'
                WHERE m.app_id = :app_id AND m.created_at >= :since
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .one()
        )
        totals_satisfaction_pct = (
            (totals_satisfaction_row["like_count"] / totals_satisfaction_row["message_count"] * 100)
            if totals_satisfaction_row["message_count"]
            else 0.0
        )

        return {
            "days": days,
            "daily": daily,
            "tool_usage": tool_usage,
            "totals": {
                "turns": totals_row["turns"],
                "tokens": totals_row["tokens"],
                "cost": float(totals_row["cost"]),
                "avg_latency": round(float(totals_row["avg_latency"]), 2),
                "sessions": totals_row["sessions"],
                "accounts": totals_row["accounts"],
                "satisfaction_pct": round(totals_satisfaction_pct, 1),
            },
        }

    @staticmethod
    def get_per_account_observability_stats(*, days: int = 30) -> list[dict]:
        """Same window/cost/token fields as get_observability_stats' own
        totals, just grouped by from_account_id instead of collapsed into
        one org-wide row -- lets a data admin spot one account running up
        unusual usage rather than only ever seeing the aggregate. Messages.
        from_account_id is already the real author (set once per turn by
        append_turn), so this needs no join through Conversation at all.
        """
        since = naive_utc_now() - timedelta(days=days)

        rows = (
            db.session.execute(
                sa_text("""
                SELECT
                    m.from_account_id AS account_id,
                    a.email AS email,
                    COUNT(*) AS turns,
                    COALESCE(SUM(m.message_tokens) + SUM(m.answer_tokens), 0) AS tokens,
                    COALESCE(SUM(m.total_price), 0) AS cost,
                    COUNT(DISTINCT m.conversation_id) AS sessions
                FROM messages m
                JOIN accounts a ON a.id = m.from_account_id
                WHERE m.app_id = :app_id AND m.created_at >= :since
                GROUP BY m.from_account_id, a.email
                ORDER BY cost DESC
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .all()
        )
        return [
            {
                "account_id": row["account_id"],
                "email": row["email"],
                "turns": row["turns"],
                "tokens": row["tokens"],
                "cost": float(row["cost"]),
                "sessions": row["sessions"],
            }
            for row in rows
        ]

    @staticmethod
    def get_per_model_observability_stats(*, days: int = 30) -> list[dict]:
        """Tokens/latency/steps per turn, averaged and with sample standard
        deviation, grouped by the model a turn's session actually used
        (Conversation.model_provider/model_id -- see append_turn's own
        comment on why those columns, not Message's, hold it).

        "Steps" means one turn's tool-call count (COUNT of its own
        MessageAgentThought rows, the same source tool_usage already
        reads) -- a session with no tool calls at all (same-turn answer,
        or an old turn from before model_provider/model_id were recorded)
        still counts as zero steps, not excluded, so a flaky/quick model
        isn't survivorship-biased out of its own average.

        Sample (not population) standard deviation, since this is always a
        subset of all turns Prism could ever run, not the full population
        -- matches stddev_samp's own default in Postgres. A group of one
        turn has no meaningful spread, so its *_stddev stays None rather
        than the 0.0 a population formula would give.
        """
        since = naive_utc_now() - timedelta(days=days)

        rows = (
            db.session.execute(
                sa_text("""
                WITH turn_steps AS (
                    SELECT
                        m.id AS message_id,
                        m.conversation_id,
                        m.message_tokens + m.answer_tokens AS tokens,
                        m.provider_response_latency AS latency,
                        COUNT(mat.id) AS steps
                    FROM messages m
                    LEFT JOIN message_agent_thoughts mat ON mat.message_id = m.id
                    WHERE m.app_id = :app_id AND m.created_at >= :since
                        AND (m.message_tokens + m.answer_tokens) > 0
                    GROUP BY m.id, m.conversation_id, m.message_tokens, m.answer_tokens,
                        m.provider_response_latency
                )
                SELECT
                    COALESCE(c.model_provider, '') AS model_provider,
                    COALESCE(c.model_id, '') AS model_id,
                    COUNT(*) AS n,
                    AVG(ts.tokens) AS avg_tokens,
                    STDDEV_SAMP(ts.tokens) AS stddev_tokens,
                    AVG(ts.latency) AS avg_latency,
                    STDDEV_SAMP(ts.latency) AS stddev_latency,
                    AVG(ts.steps) AS avg_steps,
                    STDDEV_SAMP(ts.steps) AS stddev_steps
                FROM turn_steps ts
                JOIN conversations c ON c.id = ts.conversation_id
                GROUP BY 1, 2
                ORDER BY n DESC
            """),
                {"app_id": _PRISM_APP_ID, "since": since},
            )
            .mappings()
            .all()
        )

        def _round(value, digits=1):
            return None if value is None else round(float(value), digits)

        return [
            {
                "model_provider": row["model_provider"] or None,
                "model_id": row["model_id"] or None,
                "n": row["n"],
                "avg_tokens": _round(row["avg_tokens"], 0),
                "stddev_tokens": _round(row["stddev_tokens"], 0),
                "avg_latency": _round(row["avg_latency"]),
                "stddev_latency": _round(row["stddev_latency"]),
                "avg_steps": _round(row["avg_steps"]),
                "stddev_steps": _round(row["stddev_steps"]),
            }
            for row in rows
        ]
