"""Prism's MCP server: protocol handling and the three lookup tools."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.mcp import types as mcp_types
from scripts.agentic_rag import prism_mcp
from scripts.agentic_rag.prism_mcp import handle_message, requirement_level, split_paragraphs
from scripts.agentic_rag.serve_ui import _bearer_token, _token_route

ACCOUNT = SimpleNamespace(id="account-1")


def call(body, header=None, limited=False):
    return handle_message(body, ACCOUNT, header, lambda: limited)


def tool_call(name, arguments, header="2025-06-18", request_id=7):
    return call(
        {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        header,
    )


class TestLoginGateRouting:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [("Bearer prism_pat_x", "prism_pat_x"), ("bearer  abc ", "abc"), ("Basic xyz", ""), (None, ""), ("", "")],
    )
    def test_bearer_token(self, header, expected):
        assert _bearer_token(header) == expected

    def test_mcp_always_goes_through_the_token_check(self):
        assert _token_route("/mcp", "") == "mcp"
        assert _token_route("/mcp", "a-dify-jwt") == "mcp"

    @pytest.mark.parametrize("path", ["/", "/api/research", "/api/tokens", "/api/admin/users"])
    def test_a_token_opens_nothing_but_mcp(self, path):
        assert _token_route(path, "prism_pat_abc") == "token-elsewhere"

    def test_other_requests_use_the_console_login(self):
        assert _token_route("/api/research", "") == "console"


class TestRequirementLevel:
    @pytest.mark.parametrize(
        ("text", "level"),
        [
            ("The Hold Time MUST be either zero or at least three seconds.", "MUST"),
            ("A sender MUST NOT do this, and SHOULD do that.", "MUST NOT"),
            ("Implementations SHALL support it.", "MUST"),
            ("It is NOT RECOMMENDED to send it.", "SHOULD NOT"),
            ("Receivers MAY ignore it; it is OPTIONAL.", "MAY"),
            ("A speaker may ignore it, as it must.", "none stated"),
        ],
    )
    def test_strongest_capitalised_keyword_wins(self, text, level):
        assert requirement_level(text)[0] == level

    def test_keywords_are_listed_in_order(self):
        assert requirement_level("X SHOULD a. Y MUST b. Z SHOULD c.")[1] == ["SHOULD", "MUST"]


def test_split_paragraphs_unwraps_and_drops_contents_lines():
    text = (
        "   This is a wrapped\n   paragraph that is long enough to keep.\n\n"
        "   1.  Introduction ...................................... 4\n\n   short\n"
    )
    assert split_paragraphs(text) == ["This is a wrapped paragraph that is long enough to keep."]


class TestProtocol:
    def test_initialize_echoes_a_supported_version(self):
        status, body = call(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        assert status == 200
        assert body["result"]["protocolVersion"] == "2025-03-26"
        assert body["result"]["serverInfo"]["name"] == "Prism"
        assert "tools" in body["result"]["capabilities"]

    def test_initialize_falls_back_to_the_latest_supported_version(self):
        _, body = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
        assert body["result"]["protocolVersion"] == mcp_types.SERVER_LATEST_PROTOCOL_VERSION

    def test_notifications_are_accepted_without_a_body(self):
        assert call({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)

    def test_tools_list(self):
        _, body = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "2025-06-18")
        names = [t["name"] for t in body["result"]["tools"]]
        assert names[:3] == ["find_requirement", "rfc_status", "search_documents"]
        assert all(t["inputSchema"]["type"] == "object" for t in body["result"]["tools"])

    def test_unsupported_protocol_header_is_refused(self):
        status, body = call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, "1999-01-01")
        assert status == 400
        assert body["error"]["code"] == mcp_types.INVALID_REQUEST

    @pytest.mark.parametrize("body", [None, [], "x", [{"jsonrpc": "2.0", "id": 1, "method": "ping"}]])
    def test_batches_and_garbage_are_refused(self, body):
        status, reply = call(body)
        assert status == 400
        assert reply["error"]["code"] == mcp_types.INVALID_REQUEST

    def test_unknown_method(self):
        _, body = call({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        assert body["error"]["code"] == mcp_types.METHOD_NOT_FOUND

    def test_ping(self):
        assert call({"jsonrpc": "2.0", "id": 4, "method": "ping"}) == (200, {"jsonrpc": "2.0", "id": 4, "result": {}})

    def test_unknown_tool(self):
        _, body = tool_call("delete_everything", {})
        assert body["error"]["code"] == mcp_types.INVALID_PARAMS

    def test_rate_limit_applies_to_tool_calls(self):
        _, body = call(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "rfc_status", "arguments": {}}},
            limited=True,
        )
        assert "Rate limit" in body["error"]["message"]

    def test_bad_arguments_are_a_tool_error_not_a_crash(self):
        _, body = tool_call("rfc_status", {"rfc": "not-a-number"})
        assert body["result"]["isError"] is True
        assert "isn't a known RFC" in body["result"]["content"][0]["text"]


class TestRfcStatusTool:
    def test_structured_and_text_results(self):
        _, body = tool_call("rfc_status", {"rfc": "2616"})
        result = body["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["replaced_by"] == ["RFC9110", "RFC9111", "RFC9112"]
        assert "Obsolete. Current replacement: RFC9110, RFC9111, RFC9112" in result["content"][0]["text"]

    def test_older_clients_get_text_only(self):
        _, body = tool_call("rfc_status", {"rfc": "2616"}, header="2025-03-26")
        assert "structuredContent" not in body["result"]


_BGP_SECTIONS = [
    {
        "number": "1",
        "title": "Introduction",
        "text": "This document defines BGP, an inter-Autonomous System routing protocol.",
    },
    {
        "number": "4.2",
        "title": "OPEN Message Format",
        "text": (
            "   Hold Time:\n      This 2-octet unsigned integer indicates the number of seconds\n"
            "      the sender proposes for the value of the Hold Timer.\n\n"
            "      The Hold Time MUST be either zero or at least three seconds.  An\n"
            "      implementation MAY reject connections on the basis of the Hold Time."
        ),
    },
]


class TestFindRequirementTool:
    def test_quotes_the_passage_with_link_level_and_status(self):
        with (
            patch.object(prism_mcp, "_fused_rfc_candidates", return_value=["RFC4271"]),
            patch.object(prism_mcp, "_rfc_sections", return_value=_BGP_SECTIONS),
        ):
            _, body = tool_call("find_requirement", {"topic": "minimum hold time seconds"})
        passages = body["result"]["structuredContent"]["passages"]
        top = passages[0]
        assert top["source"] == "RFC 4271"
        assert top["section"] == "4.2"
        assert top["url"] == "https://www.rfc-editor.org/rfc/rfc4271#section-4.2"
        assert top["text"].startswith("The Hold Time MUST be either zero or at least three seconds.")
        assert top["level"] == "MUST"
        assert top["warning"].startswith("updated by ")
        assert "RFC 4271 section 4.2 (MUST)" in body["result"]["content"][0]["text"]

    def test_named_rfc_skips_the_corpus_search(self):
        with (
            patch.object(prism_mcp, "_fused_rfc_candidates") as search,
            patch.object(prism_mcp, "_rfc_sections", return_value=_BGP_SECTIONS),
        ):
            tool_call("find_requirement", {"topic": "hold time", "rfc": "4271"})
        search.assert_not_called()

    def test_nothing_found_says_so_instead_of_guessing(self):
        with (
            patch.object(prism_mcp, "_fused_rfc_candidates", return_value=["RFC4271"]),
            patch.object(prism_mcp, "_rfc_sections", return_value=_BGP_SECTIONS),
        ):
            _, body = tool_call("find_requirement", {"topic": "quantum teleportation"})
        assert body["result"]["structuredContent"]["passages"] == []
        assert "Nothing in the searched documents" in body["result"]["content"][0]["text"]

    def test_drafts_are_labelled_as_not_yet_standards(self):
        with patch.object(prism_mcp, "_draft_sections", return_value=("03", _BGP_SECTIONS)):
            _, body = tool_call("find_requirement", {"topic": "hold time", "draft": "draft-ietf-idr-example"})
        top = body["result"]["structuredContent"]["passages"][0]
        assert top["kind"] == "draft"
        assert top["url"].startswith("https://datatracker.ietf.org/doc/html/draft-ietf-idr-example-03#section-")
        assert "not yet a standard" in top["warning"]

    @pytest.mark.parametrize("draft", ["../etc/passwd", "rfc4271", "draft-UPPER CASE"])
    def test_draft_names_are_validated(self, draft):
        _, body = tool_call("find_requirement", {"topic": "x", "draft": draft})
        assert body["result"]["isError"] is True


class TestSearchDocumentsTool:
    def test_a_draft_the_user_cannot_see_is_refused(self):
        with patch(
            "services.ietf_import_service.IetfImportService.list_local_source_names", return_value=["draft-mine"]
        ) as visible:
            _, body = tool_call("search_documents", {"query": "x", "kinds": ["mail"], "draft": "draft-someone-private"})
        visible.assert_called_once_with("account-1")
        assert body["result"]["isError"] is True

    def test_rfc_hits_carry_status(self):
        with (
            patch.object(prism_mcp, "_fused_rfc_candidates", return_value=["RFC2616", "RFC9110"]),
            patch("services.ietf_import_service.IetfImportService.list_local_source_names", return_value=[]),
        ):
            _, body = tool_call("search_documents", {"query": "http semantics", "kinds": ["rfc"]})
        hits = body["result"]["structuredContent"]["results"]
        assert [h["id"] for h in hits] == ["RFC 2616", "RFC 9110"]
        assert hits[0]["current"] is False
        assert hits[1]["current"] is True

    def test_unknown_kind_is_refused(self):
        _, body = tool_call("search_documents", {"query": "x", "kinds": ["video"]})
        assert body["result"]["isError"] is True


class TestSectionHeadings:
    """Section links depend on finding headings in each RFC style."""

    def test_modern_two_space_headings(self):
        from scripts.agentic_rag.ask_decision_agent import _segment_document_text

        text = "4.2.  OPEN Message Format\n\n   Body text here.\n"
        assert [(s["number"], s["title"]) for s in _segment_document_text(text)] == [("4.2", "OPEN Message Format")]

    def test_older_one_space_headings_with_a_dot(self):
        from scripts.agentic_rag.ask_decision_agent import _segment_document_text

        text = "3.2.1. Format\n\n   TTL is a 32 bit integer.\n\n1.1 Purpose\n\n   Why this exists.\n"
        assert [s["number"] for s in _segment_document_text(text)] == ["3.2.1", "1.1"]

    def test_a_date_is_not_a_heading(self):
        from scripts.agentic_rag.ask_decision_agent import _segment_document_text

        text = "28 Aug 1980\n\n   User Datagram Protocol\n"
        assert _segment_document_text(text)[0]["number"] == ""

    def test_change_logs_are_not_quoted_as_requirements(self):
        sections = [
            {
                "number": "5",
                "title": "Packet Size Issues",
                "text": "   IPv6 requires an MTU of 1280 octets or greater on every link here.",
            },
            {
                "number": "11.2",
                "title": "Changes since RFC 2460",
                "text": "   Added text to define the IPv6 minimum link MTU of 1280 octets again.",
            },
        ]
        doc = {"id": "RFC 8200", "kind": "rfc", "title": "IPv6", "url": "u", "sections": sections, "boost": 1.0}
        assert [p["section"] for p in prism_mcp._rank_passages("minimum MTU 1280", [doc], 5)] == ["5"]


class TestBaseSpecExpansion:
    """Narrow extensions match the query's words; the base spec they update
    usually holds the requirement."""

    def test_the_spec_an_extension_updates_is_searched_too(self):
        from services.rfc_atlas_data import get_atlas

        # RFC 9687 (Send Hold Timer) updates RFC 4271 (BGP-4).
        assert prism_mcp._with_base_specs(["RFC9687"], get_atlas()) == ["RFC9687", "RFC4271"]

    def test_obsolete_specs_are_not_added(self):
        from services.rfc_atlas_data import get_atlas

        # RFC 2817 updates only RFC 2616, which RFC 9110-9112 replaced.
        assert prism_mcp._with_base_specs(["RFC2817"], get_atlas()) == ["RFC2817"]

    def test_the_list_is_capped(self):
        from services.rfc_atlas_data import get_atlas

        candidates = ["RFC9687", "RFC8538", "RFC9110", "RFC9000", "RFC8446"]
        assert len(prism_mcp._with_base_specs(candidates, get_atlas(), cap=6)) == 6

    def test_unsearched_indexes_drop_out_of_the_fusion(self):
        from services.rfc_corpus_index_service import RfcCorpusIndexService as R

        def bm25(_query, scope="title_abstract", **_kwargs):
            if scope == "title_abstract":
                return {"results": [{"rfc": "RFC1"}, {"rfc": "RFC2"}]}
            return {"error": "not built"}

        with (
            patch.object(R, "search_bm25", side_effect=bm25),
            patch.object(R, "search_semantic", return_value={"error": "not built"}),
        ):
            assert prism_mcp._fused_rfc_candidates("x", top_k=5) == ["RFC1", "RFC2"]
