"""Known answers from the vendored rfc-atlas data (the same file the map uses)."""

import pytest

from services.rfc_atlas_data import get_atlas, norm


@pytest.fixture(scope="module")
def atlas():
    return get_atlas()


@pytest.mark.parametrize(
    ("text", "expected"),
    [("2616", "RFC2616"), ("RFC 0791", "RFC791"), ("rfc8446", "RFC8446"), (791, "RFC791"), ("draft-x", None)],
)
def test_norm(text, expected):
    assert norm(text) == expected


def test_http_1_1_is_obsolete_and_replaced_by_the_2022_trio(atlas):
    status = atlas.status("2616")
    assert status["current"] is False
    assert status["replaced_by"] == ["RFC9110", "RFC9111", "RFC9112"]
    assert "obsolete: replaced by RFC 9110, RFC 9111, RFC 9112" in atlas.warning("2616")


def test_bgp_4_is_current_and_updated(atlas):
    status = atlas.status("4271")
    assert status["current"] is True
    assert status["replaced_by"] == []
    assert any(u["rfc"] == "RFC6793" for u in status["updated_by"])
    assert atlas.warning("4271").startswith("updated by ")


def test_status_carries_links_and_the_data_date(atlas):
    status = atlas.status("791")
    assert status["url"] == "https://www.rfc-editor.org/rfc/rfc791"
    assert status["data_as_of"] == atlas.built
    if status["has_errata"]:
        assert status["errata_url"] == "https://www.rfc-editor.org/errata/rfc791"


def test_unknown_rfc_gives_none(atlas):
    assert atlas.status("999999") is None
    assert atlas.warning("999999") is None
    assert atlas.doc("not an rfc") is None


def test_family_is_symmetric(atlas):
    i = atlas.index["RFC2616"]
    family = {atlas.ids[j] for j in atlas.obsoletes_family(i)}
    assert {"RFC2068", "RFC2616", "RFC9110"} <= family
    j = atlas.index["RFC9110"]
    assert {atlas.ids[k] for k in atlas.obsoletes_family(j)} == family
