"""Prism runs models only on the asking account's own workspace and key.

get_own_model_instance is the one door every web-facing Prism model call
goes through; these tests pin that it never resolves another workspace
(the data workspace included) and never falls back when the account's own
model is missing.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.errors.error import ProviderTokenNotInitError
from services import agentic_rag_session_service as svc
from services.agentic_rag_session_service import OwnModelRequiredError, get_own_model_instance

_OWN = "own-tenant"


@pytest.fixture
def env():
    """Patch the DB lookup, the owned-tenant lookup and Dify's model layer."""
    account = SimpleNamespace(id="account-1")
    manager = MagicMock()
    provider_manager = MagicMock()
    with (
        patch.object(svc, "db") as db,
        patch.object(svc, "get_owned_tenant_id", return_value=_OWN) as owned,
        patch("core.model_manager.ModelManager.for_tenant", return_value=manager) as for_tenant,
        patch("core.plugin.impl.model_runtime_factory.create_plugin_provider_manager", return_value=provider_manager),
    ):
        db.session.get.return_value = account
        yield SimpleNamespace(
            account=account, manager=manager, provider_manager=provider_manager, owned=owned, for_tenant=for_tenant
        )


def test_named_model_resolves_against_own_workspace_with_own_key_only(env):
    result = get_own_model_instance("account-1", "langgenius/openrouter/openrouter", "some-model")

    assert result is env.manager.get_model_instance.return_value
    env.for_tenant.assert_called_once_with(tenant_id=_OWN)
    kwargs = env.manager.get_model_instance.call_args.kwargs
    assert kwargs["tenant_id"] == _OWN
    assert kwargs["provider"] == "langgenius/openrouter/openrouter"
    assert kwargs["model"] == "some-model"
    assert kwargs["require_custom_credentials"] is True


def test_no_model_named_uses_own_workspace_default(env):
    env.provider_manager.get_default_model.return_value = SimpleNamespace(
        provider=SimpleNamespace(provider="uio/gpt"), model="gpt-x"
    )

    get_own_model_instance("account-1")

    env.provider_manager.get_default_model.assert_called_once()
    assert env.provider_manager.get_default_model.call_args.kwargs["tenant_id"] == _OWN
    kwargs = env.manager.get_model_instance.call_args.kwargs
    assert (kwargs["provider"], kwargs["model"], kwargs["require_custom_credentials"]) == ("uio/gpt", "gpt-x", True)


def test_no_default_model_is_refused(env):
    env.provider_manager.get_default_model.return_value = None

    with pytest.raises(OwnModelRequiredError):
        get_own_model_instance("account-1")
    env.for_tenant.assert_not_called()


def test_missing_own_key_is_refused_not_retried_elsewhere(env):
    env.manager.get_model_instance.side_effect = ProviderTokenNotInitError("not initialized")

    with pytest.raises(OwnModelRequiredError, match="Prism never uses another account's keys"):
        get_own_model_instance("account-1", "langgenius/openrouter/openrouter", "some-model")
    env.for_tenant.assert_called_once_with(tenant_id=_OWN)


def test_account_without_own_workspace_is_refused(env):
    env.owned.return_value = None

    with pytest.raises(OwnModelRequiredError):
        get_own_model_instance("account-1", "p", "m")
    env.for_tenant.assert_not_called()


@pytest.mark.parametrize("account_id", [None, ""])
def test_no_account_is_refused(env, account_id):
    with pytest.raises(OwnModelRequiredError):
        get_own_model_instance(account_id, "p", "m")
    env.for_tenant.assert_not_called()


def test_unknown_account_is_refused(env):
    with patch.object(svc, "db") as db:
        db.session.get.return_value = None
        with pytest.raises(OwnModelRequiredError):
            get_own_model_instance("ghost", "p", "m")
    env.for_tenant.assert_not_called()


class TestAgentModelChoice:
    """ask_decision_agent._model_instance_for: a viewer means their own model only."""

    def test_viewer_gets_own_model_and_dataset_tenant_is_ignored(self):
        from scripts.agentic_rag import ask_decision_agent

        with (
            patch.object(svc, "get_own_model_instance", return_value="own-instance") as own,
            patch("core.model_manager.ModelManager.for_tenant") as for_tenant,
        ):
            result = ask_decision_agent._model_instance_for("account-1", "data-tenant", "p", "m")

        assert result == "own-instance"
        own.assert_called_once_with("account-1", "p", "m")
        for_tenant.assert_not_called()

    def test_viewer_without_model_gets_the_refusal(self):
        from scripts.agentic_rag import ask_decision_agent

        with (
            patch.object(svc, "get_own_model_instance", side_effect=OwnModelRequiredError()),
            patch("core.model_manager.ModelManager.for_tenant") as for_tenant,
        ):
            with pytest.raises(OwnModelRequiredError):
                ask_decision_agent._model_instance_for("account-1", "data-tenant", "p", "m")
        for_tenant.assert_not_called()

    def test_operator_script_without_viewer_uses_the_given_tenant(self):
        from scripts.agentic_rag import ask_decision_agent

        with patch("core.model_manager.ModelManager.for_tenant") as for_tenant:
            ask_decision_agent._model_instance_for(None, "data-tenant", "p", "m")
        for_tenant.assert_called_once_with(tenant_id="data-tenant")
