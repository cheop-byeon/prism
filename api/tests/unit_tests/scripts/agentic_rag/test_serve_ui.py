import gzip
from types import SimpleNamespace

import pytest

from scripts.agentic_rag.serve_ui import (
    _ATLAS_DIR,
    _PUBLIC_PATHS,
    _SPECTRUM_PORT,
    IndexPage,
    _atlas_asset_response,
    _enabled_social_logins,
    _is_data_admin_route,
    _load_atlas_assets,
    _public_base_url,
    _render_spectrum_page,
    _render_unsubscribe_page,
    _resolve_index_page,
    _spectrum_home_url,
)


class TestResolveIndexPage:
    @pytest.mark.parametrize("is_data_admin", [True, False])
    def test_spectrum_port_serves_spectrum_to_everyone(self, is_data_admin):
        assert _resolve_index_page(str(_SPECTRUM_PORT), is_data_admin) is IndexPage.SPECTRUM

    def test_classic_port_serves_classic_to_admins(self):
        assert _resolve_index_page("8765", is_data_admin=True) is IndexPage.CLASSIC

    def test_classic_port_refuses_non_admins(self):
        assert _resolve_index_page("8765", is_data_admin=False) is IndexPage.CLASSIC_FORBIDDEN

    def test_missing_port_is_treated_as_classic(self):
        assert _resolve_index_page(None, is_data_admin=False) is IndexPage.CLASSIC_FORBIDDEN


class TestSpectrumHomeUrl:
    def test_behind_nginx_uses_the_public_spectrum_path(self):
        assert _spectrum_home_url("/prism", "https", "prism.uiocloud.no") == "/spectrum/"

    def test_local_dev_points_at_the_spectrum_port(self):
        assert _spectrum_home_url("", "http", "localhost") == f"http://localhost:{_SPECTRUM_PORT}/"


class TestRenderSpectrumPageAdminOnlyChrome:
    _USERS_BUTTON = '<button data-goto="users"'
    _CLASSIC_LINK = '<a class="po-classiclink" id="poClassicLink"'

    @staticmethod
    def _opening_tag(html: str, start: str) -> str:
        begin = html.index(start)
        return html[begin : html.index(">", begin) + 1]

    def _render(self, is_data_admin: bool) -> str:
        account = SimpleNamespace(email="reader@example.org")
        return _render_spectrum_page(account, is_data_admin=is_data_admin)

    def test_non_admin_gets_users_nav_and_classic_link_hidden(self):
        html = self._render(is_data_admin=False)

        assert " hidden" in self._opening_tag(html, self._USERS_BUTTON)
        assert " hidden" in self._opening_tag(html, self._CLASSIC_LINK)
        assert "const IS_DATA_ADMIN = false;" in html

    def test_admin_sees_users_nav_and_classic_link(self):
        html = self._render(is_data_admin=True)

        assert " hidden" not in self._opening_tag(html, self._USERS_BUTTON)
        assert " hidden" not in self._opening_tag(html, self._CLASSIC_LINK)
        assert "const IS_DATA_ADMIN = true;" in html

    @pytest.mark.parametrize("is_data_admin", [True, False])
    def test_no_placeholder_is_left_unfilled(self, is_data_admin):
        html = self._render(is_data_admin=is_data_admin)

        assert "__ADMIN_ONLY_HIDDEN__" not in html
        assert "__IS_DATA_ADMIN__" not in html
        assert "__ATLAS_VERSION__" not in html


class TestRenderSpectrumPageMobileDrawer:
    def test_menu_button_controls_the_rail_drawer(self):
        html = _render_spectrum_page(SimpleNamespace(email="reader@example.org"), is_data_admin=False)

        assert '<aside class="po-rail" id="poRail">' in html
        assert 'id="poMenuBtn" aria-label="Open menu" aria-controls="poRail" aria-expanded="false"' in html
        assert 'id="poRailBackdrop"' in html
        assert "@media (max-width: 860px)" in html


class TestIsDataAdminRoute:
    def test_observability_is_the_only_admin_only_route(self):
        # Every other former admin-only action (mail-sync, draft-download,
        # local-sync, local-index, topic-pull, sources/.../download) is now
        # gated by real per-source ownership instead (IetfLocalSource.
        # owner_account_id / Dataset.created_by) -- /api/observability is
        # org-wide across every account, not one account's own data, so it's
        # the one route still restricted here.
        assert _is_data_admin_route("/api/observability") is True

    @pytest.mark.parametrize(
        "path",
        [
            "/api/corpora",
            "/api/corpora/freshness",
            "/api/corpora/rfc-suggestions",
            "/api/corpora/mailing-lists",
            "/api/corpora/wg-documents",
            "/api/corpora/topic-discover",
            "/api/corpora/mail-sync",
            "/api/corpora/draft-download",
            "/api/corpora/draft-download-all",
            "/api/corpora/local-sync",
            "/api/corpora/local-index",
            "/api/corpora/local-embedding-index",
            "/api/corpora/local-share",
            "/api/corpora/topic-pull",
            "/api/sources/types",
            "/api/sources/dnsop/agenda",
            "/api/sources/dnsop/agenda/download",
            "/api/ask",
            "/api/deep-dive",
            "/api/panorama",
            "/api/sessions",
            "/api/models",
            "/",
            "/login",
        ],
    )
    def test_everything_else_stays_open(self, path):
        # A visitor's own personal Dify tenant (from self-service sign-up)
        # must never gate these -- any logged-in account may pull/register
        # its own sources now, own what it pulls, and choose to share it;
        # Research/Sessions/Feedback and read-only browsing were already
        # open to any logged-in account by design.
        assert _is_data_admin_route(path) is False


class TestPublicBaseUrl:
    def test_behind_nginx_uses_console_web_url_plus_prefix(self):
        assert (
            _public_base_url("/prism", "https://prism.uiocloud.no/", "http://10.0.0.5:8766/")
            == "https://prism.uiocloud.no/prism"
        )

    def test_local_dev_uses_the_requests_own_host(self):
        assert _public_base_url("", "http://localhost:3000", "http://localhost:8766/") == "http://localhost:8766"


class TestAnnouncementRoutesAccess:
    def test_announcement_api_is_admin_only(self):
        assert _is_data_admin_route("/api/admin/announcements")

    def test_unsubscribe_page_is_reachable_without_logging_in(self):
        assert "/unsubscribe" in _PUBLIC_PATHS
        assert not _is_data_admin_route("/unsubscribe")

    def test_privacy_page_is_public_and_names_the_operator(self):
        from scripts.agentic_rag.serve_ui import _PRIVACY_PAGE_HTML

        assert "/privacy" in _PUBLIC_PATHS
        assert not _is_data_admin_route("/privacy")
        assert "Jie Bian" in _PRIVACY_PAGE_HTML
        assert "mailto:jiebi@uio.no" in _PRIVACY_PAGE_HTML
        assert "[" not in _PRIVACY_PAGE_HTML  # no unfilled placeholders


class TestRenderUnsubscribePage:
    def test_subscribed_account_gets_an_unsubscribe_button(self):
        html = _render_unsubscribe_page(email="a@example.org", opted_out=False, account_id="acct", token="tok")

        assert 'name="action" value="unsubscribe"' in html
        assert '<form method="post">' in html
        assert "a@example.org" in html

    def test_unsubscribed_account_can_resubscribe(self):
        html = _render_unsubscribe_page(email="a@example.org", opted_out=True, account_id="acct", token="tok")

        assert 'name="action" value="resubscribe"' in html
        assert "You&#x27;re unsubscribed" in html or "You're unsubscribed" in html

    def test_invalid_link_shows_no_form(self):
        html = _render_unsubscribe_page(email=None, opted_out=False, account_id="", token="")

        assert "<form" not in html
        assert "isn't valid" in html

    def test_escapes_values_from_the_link(self):
        html = _render_unsubscribe_page(
            email="<b>x</b>@example.org", opted_out=False, account_id='"><script>', token="t"
        )

        assert "<script>" not in html
        assert "<b>x</b>" not in html


class TestAtlasAssets:
    def test_vendored_files_load_and_get_a_content_version(self):
        assets, version = _load_atlas_assets(_ATLAS_DIR)

        assert set(assets) == {"atlas-embed.js", "atlas-data.json"}
        assert len(version) == 12
        assert version != "missing"

    def test_missing_files_give_no_assets_instead_of_failing(self, tmp_path):
        assert _load_atlas_assets(tmp_path) == ({}, "missing")

    def test_version_changes_when_the_data_changes(self, tmp_path):
        (tmp_path / "atlas-embed.js").write_bytes(b"export {}")
        (tmp_path / "atlas-data.json.gz").write_bytes(gzip.compress(b'{"format":1}'))
        _, first = _load_atlas_assets(tmp_path)
        (tmp_path / "atlas-data.json.gz").write_bytes(gzip.compress(b'{"format":1,"x":[]}'))
        _, second = _load_atlas_assets(tmp_path)

        assert first != second

    def test_gzip_capable_clients_get_the_compressed_bytes(self):
        body, status, headers = _atlas_asset_response("atlas-data.json", "gzip, deflate, br")

        assert status == 200
        assert headers["Content-Encoding"] == "gzip"
        assert headers["Vary"] == "Accept-Encoding"
        assert gzip.decompress(body).startswith(b'{"format":1')

    def test_other_clients_get_plain_bytes(self):
        body, status, headers = _atlas_asset_response("atlas-embed.js", "")

        assert status == 200
        assert "Content-Encoding" not in headers
        assert headers["Content-Type"].startswith("text/javascript")
        assert b"AtlasMap" in body or b"sigma" in body.lower()

    def test_unknown_names_are_not_found(self):
        _, status, _ = _atlas_asset_response("../serve_ui.py", "gzip")

        assert status == 404


class TestSocialLogins:
    @staticmethod
    def _config(**overrides):
        values = {
            "ENABLE_SOCIAL_OAUTH_LOGIN": True,
            "GITHUB_CLIENT_ID": "gh-id",
            "GITHUB_CLIENT_SECRET": "gh-secret",
            "GOOGLE_CLIENT_ID": None,
            "GOOGLE_CLIENT_SECRET": None,
            "OIDC_ISSUER": None,
            "OIDC_CLIENT_ID": None,
            "OIDC_CLIENT_SECRET": None,
            "OIDC_LABEL": "Feide",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_github_shown_when_configured(self):
        assert [p for p, _, _ in _enabled_social_logins(self._config())] == ["github"]

    def test_nothing_shown_while_social_sign_in_is_off(self):
        # Dify answers 403 then, so a button would only lead to an error page.
        assert _enabled_social_logins(self._config(ENABLE_SOCIAL_OAUTH_LOGIN=False)) == []

    def test_half_configured_provider_is_hidden(self):
        assert _enabled_social_logins(self._config(GITHUB_CLIENT_SECRET=None)) == []

    def test_github_comes_before_google(self):
        config = self._config(GOOGLE_CLIENT_ID="g-id", GOOGLE_CLIENT_SECRET="g-secret")
        assert [p for p, _, _ in _enabled_social_logins(config)] == ["github", "google"]

    def test_feide_comes_first_with_its_label(self):
        config = self._config(OIDC_ISSUER="https://auth.dataporten.no", OIDC_CLIENT_ID="a", OIDC_CLIENT_SECRET="b")
        assert [(p, label) for p, label, _ in _enabled_social_logins(config)][:2] == [
            ("oidc", "Feide"),
            ("github", "GitHub"),
        ]

    def test_label_is_escaped(self):
        config = self._config(
            OIDC_ISSUER="https://idp.example", OIDC_CLIENT_ID="a", OIDC_CLIENT_SECRET="b", OIDC_LABEL="<b>x</b>"
        )
        assert _enabled_social_logins(config)[0][1] == "&lt;b&gt;x&lt;/b&gt;"
