"""Prism's research tools and research_decision prompt over MCP: that they
mirror the agent's tools, stay read-only, and never search what the
account may not see or spend anyone's model credits."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.mcp import types as mcp_types
from scripts.agentic_rag import prism_mcp_research as research
from scripts.agentic_rag.prism_mcp import handle_message

ACCOUNT = SimpleNamespace(id="account-1")
CATALOG = [
    {"draft_name": "draft-ietf-x", "evolution_dataset_id": "evo-mine", "mailarchive_dataset_id": "mail-mine"},
]


def rpc(body, header="2025-06-18", record=None):
    return handle_message(body, ACCOUNT, header, lambda: False, record)


def tool_call(name, arguments, record=None):
    return rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        record=record,
    )


def dataset(**kwargs):
    values = {
        "id": "evo-mine",
        "indexing_technique": "high_quality",
        "embedding_model_provider": "langgenius/ollama/ollama",
        "retrieval_model": {},
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


class TestToolList:
    def test_research_tools_mirror_the_agents_own(self):
        from scripts.agentic_rag.ask_decision_agent import _build_tools

        agent = {t.name: t for t in _build_tools()}
        for tool in research.research_tools():
            assert tool.description == agent[tool.name].description
            assert tool.inputSchema == agent[tool.name].parameters
            assert tool.annotations.readOnlyHint is True

    def test_model_calls_and_writes_are_not_offered(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in body["result"]["tools"]}
        assert {"find_requirement", "rfc_status", "search_documents"} <= names
        assert set(research.RESEARCH_TOOL_NAMES) <= names
        assert "verify_answer" not in names
        assert "add_local_source" not in names
        assert len(names) == 18

    def test_older_clients_get_no_annotations(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, header="2025-03-26")
        assert all("annotations" not in t and "title" not in t for t in body["result"]["tools"])

    def test_initialize_offers_prompts(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        assert "prompts" in body["result"]["capabilities"]


class TestDatasetAccess:
    @pytest.fixture(autouse=True)
    def catalog(self):
        with patch("scripts.agentic_rag.ask_decision_agent._list_available_corpora", return_value=("", CATALOG)) as c:
            yield c

    def test_a_dataset_outside_the_accounts_catalog_is_refused(self, catalog):
        _, body = tool_call("search_ietf_evolution_dataset", {"dataset_id": "evo-someone-else", "query": "x"})
        assert body["result"]["isError"] is True
        assert "list_available_ietf_corpora" in body["result"]["content"][0]["text"]
        assert catalog.call_args.args[0] == "account-1"

    def test_an_evolution_id_cannot_be_used_as_a_mail_id(self):
        _, body = tool_call("search_ietf_mailarchive_dataset", {"dataset_id": "evo-mine", "query": "x"})
        assert body["result"]["isError"] is True

    def test_a_visible_dataset_on_a_free_model_is_searched(self):
        with (
            patch("extensions.ext_database.db.session.get", return_value=dataset()),
            patch("scripts.agentic_rag.ask_decision_agent._retrieve", return_value=["hit text"]) as retrieve,
        ):
            _, body = tool_call("search_ietf_evolution_dataset", {"dataset_id": "evo-mine", "query": "hold time"})
        assert body["result"]["isError"] is False
        assert retrieve.call_args.args[1] == "hold time"

    @pytest.mark.parametrize(
        "ds",
        [
            dataset(embedding_model_provider="langgenius/openai/openai"),
            dataset(
                retrieval_model={
                    "reranking_enable": True,
                    "reranking_model": {"reranking_provider_name": "langgenius/cohere/cohere"},
                }
            ),
        ],
    )
    def test_a_dataset_on_a_paid_model_is_never_searched(self, ds):
        with (
            patch("extensions.ext_database.db.session.get", return_value=ds),
            patch("scripts.agentic_rag.ask_decision_agent._retrieve") as retrieve,
        ):
            _, body = tool_call("search_ietf_evolution_dataset", {"dataset_id": "evo-mine", "query": "x"})
        retrieve.assert_not_called()
        assert body["result"]["isError"] is True
        assert "owner's credits" in body["result"]["content"][0]["text"]

    def test_keyword_only_datasets_cost_nothing(self):
        assert research._embedding_is_free(dataset(indexing_technique="economy", embedding_model_provider=None))


class TestLocalSourceAccess:
    def test_an_invisible_local_source_is_refused(self):
        with (
            patch(
                "services.ietf_import_service.IetfImportService.list_local_source_names", return_value=["draft-mine"]
            ),
            patch("scripts.agentic_rag.ask_decision_agent._search_local_source") as search,
        ):
            _, body = tool_call("search_local_mailarchive", {"draft_name": "draft-private", "query": "x"})
        search.assert_not_called()
        assert body["result"]["isError"] is True

    def test_an_rfc_number_is_resolved_before_the_check(self):
        with (
            patch(
                "services.ietf_import_service.IetfImportService.list_local_source_names", return_value=["draft-mine"]
            ),
            patch(
                "services.ietf_import_service.IetfImportService.resolve_draft_name_for_rfc", return_value="draft-mine"
            ),
            patch("scripts.agentic_rag.ask_decision_agent._search_local_source", return_value=("found", [])) as search,
        ):
            _, body = tool_call("search_local_drafts_rfc", {"draft_name": "RFC 9999", "query": "x"})
        assert body["result"]["isError"] is False
        assert search.call_args.kwargs["scope"] == "content"


class TestPublicDataTools:
    def test_rfc_fetch_runs_the_agents_helper(self):
        with patch("scripts.agentic_rag.ask_decision_agent._fetch_rfc_text", return_value="RFC text") as fetch:
            _, body = tool_call("fetch_ietf_rfc_text", {"rfc_number": "4271", "query": "Hold Time"})
        fetch.assert_called_once_with("4271", "Hold Time")
        assert body["result"]["content"][0]["text"] == "RFC text"

    def test_result_sizes_are_capped(self):
        with patch("scripts.agentic_rag.ask_decision_agent._search_rfc_corpus_bm25", return_value="") as bm25:
            tool_call("search_rfc_corpus_bm25", {"query": "x", "top_k": 5000})
        assert bm25.call_args.args[2] == 25


class TestCallLog:
    def test_each_call_is_recorded_without_its_arguments(self):
        recorded = []
        with patch("scripts.agentic_rag.ask_decision_agent._get_rfc_relations", return_value="relations"):
            tool_call("get_rfc_relations", {"rfc_number": "4271"}, record=lambda *a: recorded.append(a))
        assert len(recorded) == 1
        tool, duration_ms, failed = recorded[0]
        assert (tool, failed) == ("get_rfc_relations", False)
        assert duration_ms >= 0

    def test_refusals_are_recorded_as_failures(self):
        recorded = []
        with patch("scripts.agentic_rag.ask_decision_agent._list_available_corpora", return_value=("", [])):
            tool_call(
                "search_ietf_evolution_dataset",
                {"dataset_id": "x", "query": "y"},
                record=lambda *a: recorded.append(a),
            )
        assert recorded[0][2] is True

    def test_a_failing_log_never_breaks_the_answer(self):
        def broken(*_args):
            raise RuntimeError("db down")

        with patch("scripts.agentic_rag.ask_decision_agent._get_rfc_relations", return_value="relations"):
            _, body = tool_call("get_rfc_relations", {"rfc_number": "4271"}, record=broken)
        assert body["result"]["content"][0]["text"] == "relations"


class TestResearchPrompt:
    def test_listed(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "prompts/list"})
        (prompt,) = body["result"]["prompts"]
        assert prompt["name"] == "research_decision"
        assert [a["name"] for a in prompt["arguments"]] == ["question", "draft"]

    def test_carries_the_method_and_fact_check_rules(self):
        _, body = rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "prompts/get",
                "params": {
                    "name": "research_decision",
                    "arguments": {"question": "Why is the hold time negotiable?", "draft": "RFC 4271"},
                },
            }
        )
        text = body["result"]["messages"][0]["content"]["text"]
        assert "The question (about RFC 4271): Why is the hold time negotiable?" in text
        assert "**Rationale**" in text  # from agent_skill.md
        assert "VERDICT: issues found" in text  # from verify_skill.md
        assert "There is no `verify_answer` tool" in text

    def test_needs_a_question(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": "research_decision"}})
        assert body["error"]["code"] == mcp_types.INVALID_PARAMS

    def test_unknown_prompt(self):
        _, body = rpc({"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": "nope"}})
        assert body["error"]["code"] == mcp_types.INVALID_PARAMS
