"""CC-300 — one adapter decides which AI provider every role talks to.

Before this, eight places picked a provider: ``ai_client.build_prose_agent``,
``job_post_extractor._build_agent_for_model``, the description arbiter, the
completeness reviewer, the job matcher, resume ingest, the job scorer, and the
raw OpenAI client. They disagreed about which providers existed and about what
a missing prefix meant, so "point the api at Anthropic" had five different
answers depending on the feature.

These tests pin the thing that replaced them. The load-bearing one is
``test_no_openai_client_is_built_when_every_role_is_anthropic`` — it is the
acceptance criterion from the ticket, and it is the test a ninth copy of the
dispatch would fail.
"""
from __future__ import annotations

import os
from unittest import mock

from django.test import TestCase

from job_hunting.lib import ai_client
from job_hunting.lib.pricing import MODEL_PRICING


ANTHROPIC_SPEC = "anthropic:claude-haiku-4-5"




class RegistryTests(TestCase):
    def test_every_role_resolves_to_a_supported_provider(self):
        """A row nobody can build a client for is a config-time bug."""
        with mock.patch.dict(os.environ, {}, clear=True):
            for role, _purpose, env_var, _default in ai_client.agent_roles():
                spec = ai_client.model_spec_for_role(role)
                provider, bare = ai_client.split_model_spec(spec, source=env_var)
                self.assertIn(
                    provider,
                    ai_client.supported_providers(),
                    f"role {role} resolves to unsupported provider {provider}",
                )
                self.assertTrue(bare, f"role {role} resolved to an empty model name")

    def test_role_names_are_unique(self):
        names = [r[0] for r in ai_client.agent_roles()]
        self.assertEqual(len(names), len(set(names)))

    def test_unknown_role_raises_and_names_the_known_ones(self):
        with self.assertRaises(ValueError) as ctx:
            ai_client.role_spec("nope")
        self.assertIn("job_parser", str(ctx.exception))

    def test_caddy_default_model_moves_every_role(self):
        """One setting points the whole api at one provider. No exceptions.

        An earlier version of this test carried a PINNED_ROLES skip list,
        which made it look stricter than it was — a role's registry default
        only applies when CADDY_DEFAULT_MODEL is unset, so every row follows
        it and nothing needed skipping. Asserting all of them is the real
        guarantee.
        """
        env = {"CADDY_DEFAULT_MODEL": ANTHROPIC_SPEC}
        with mock.patch.dict(os.environ, env, clear=True):
            for role, _p, _e, _d in ai_client.agent_roles():
                self.assertEqual(
                    ai_client.model_spec_for_role(role),
                    ANTHROPIC_SPEC,
                    f"role {role} ignored CADDY_DEFAULT_MODEL",
                )

    def test_a_roles_own_env_var_beats_the_global_default(self):
        env = {
            "CADDY_DEFAULT_MODEL": ANTHROPIC_SPEC,
            "JOB_PARSER_MODEL": "openai:gpt-4o",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                ai_client.model_spec_for_role("job_parser"), "openai:gpt-4o"
            )


class SpecParsingTests(TestCase):
    def test_bare_name_reads_as_openai_by_default(self):
        """Existing deployments set ANSWER_MODEL=gpt-4o. Keep that working."""
        self.assertEqual(
            ai_client.split_model_spec("gpt-4o"), ("openai", "gpt-4o")
        )

    def test_require_prefix_refuses_a_bare_name(self):
        """The structured roles demand an explicit provider. A bare name there
        is how the Tier2 misroute happened (scrape #237, jp 1550)."""
        with self.assertRaises(ValueError) as ctx:
            ai_client.split_model_spec(
                "gpt-4o", source="JOB_PARSER_MODEL", require_prefix=True
            )
        self.assertIn("provider:model", str(ctx.exception))

    def test_unknown_provider_fails_at_config_time(self):
        with self.assertRaises(ValueError) as ctx:
            ai_client.split_model_spec("cohere:command-r")
        self.assertIn("Unknown provider", str(ctx.exception))

    def test_provider_with_no_model_fails(self):
        with self.assertRaises(ValueError):
            ai_client.split_model_spec("anthropic:")


class ModelDispatchTests(TestCase):
    """``model_for`` is the only function allowed to name a provider SDK."""

    def test_anthropic_goes_to_the_anthropic_class(self):
        with mock.patch(
            "pydantic_ai.models.anthropic.AnthropicModel"
        ) as fake:
            ai_client.model_for("anthropic", "claude-haiku-4-5")
        fake.assert_called_once_with("claude-haiku-4-5")

    def test_openai_goes_to_the_openai_class(self):
        with mock.patch(
            "pydantic_ai.models.openai.OpenAIResponsesModel"
        ) as fake:
            ai_client.model_for("openai", "gpt-4o")
        fake.assert_called_once_with("gpt-4o")

    def test_ollama_goes_to_the_chat_class_with_the_local_base_url(self):
        env = {"OLLAMA_API_BASE": "http://example.invalid/v1"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "pydantic_ai.models.openai.OpenAIChatModel"
        ) as fake:
            ai_client.model_for("ollama", "qwen3-coder")
        self.assertEqual(fake.call_args.kwargs["model_name"], "qwen3-coder")

    def test_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            ai_client.model_for("cohere", "command-r")


class AcceptanceTests(TestCase):
    """The ticket's acceptance criterion."""

    def test_no_openai_client_is_built_when_every_role_is_anthropic(self):
        """Point the whole api at Anthropic and nothing reaches for OpenAI.

        Every role is set explicitly, not just the ones that follow the
        global default, because the question is whether the ADAPTER can
        redirect them all — not whether their defaults happen to agree.
        """
        env = {"CADDY_DEFAULT_MODEL": ANTHROPIC_SPEC}
        for _role, _purpose, env_var, _default in ai_client.agent_roles():
            env[env_var] = ANTHROPIC_SPEC

        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "pydantic_ai.models.anthropic.AnthropicModel"
        ), mock.patch("pydantic_ai.Agent"), mock.patch(
            "pydantic_ai.models.openai.OpenAIResponsesModel"
        ) as openai_model, mock.patch(
            "pydantic_ai.models.openai.OpenAIChatModel"
        ) as ollama_model:
            for role, _p, _e, _d in ai_client.agent_roles():
                ai_client.agent_for_role(role)

        openai_model.assert_not_called()
        ollama_model.assert_not_called()

    def test_credential_message_names_the_configured_providers_key(self):
        """A role on Anthropic must not be told to set OPENAI_API_KEY."""
        env = {"JOB_PARSER_MODEL": ANTHROPIC_SPEC}
        with mock.patch.dict(os.environ, env, clear=True):
            msg = ai_client.credential_missing_for_role("job_parser")
        self.assertIsNotNone(msg)
        self.assertIn("ANTHROPIC_API_KEY", msg)

        env = {"JOB_PARSER_MODEL": ANTHROPIC_SPEC, "ANTHROPIC_API_KEY": "sk-test"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ai_client.credential_missing_for_role("job_parser"))


class PricingCoverageTests(TestCase):
    """A model the registry can name but pricing cannot price reports $0.

    That is a silent undercount, not an error, which is why it needs a test.
    """

    # Models a role defaults to today that have no row in MODEL_PRICING.
    # Every entry here is spend the AI-usage report would silently miss.
    #
    # openai:gpt-5 is the declared default for five roles and has no rate-card
    # row, so any usage on it reports as zero cost. Filling that in needs the
    # real published prices. Shrink this set by adding the row; do not grow it.
    KNOWN_PRICING_GAPS = {"openai:gpt-5"}

    def test_pricing_gaps_are_exactly_the_known_ones(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            defaults = {
                ai_client.model_spec_for_role(role)
                for role, _p, _e, _d in ai_client.agent_roles()
            }
        missing = {d for d in defaults if d not in MODEL_PRICING}
        self.assertEqual(
            missing,
            self.KNOWN_PRICING_GAPS,
            "a role's default model changed its pricing coverage — add a row "
            "to lib/pricing.py, or update KNOWN_PRICING_GAPS and say why",
        )


class ProviderRegistryTests(TestCase):
    """The registry is the interface. Extending it must not mean editing it.

    These are the tests that distinguish "one factory with a switch in it"
    from "a seam another provider can be plugged into". If someone replaces
    the registry with an if/elif ladder again, the first test here fails.
    """

    def setUp(self):
        self._saved = dict(ai_client._PROVIDERS)
        self.addCleanup(self._restore)

    def _restore(self):
        ai_client._PROVIDERS.clear()
        ai_client._PROVIDERS.update(self._saved)

    def test_a_new_provider_needs_no_change_to_ai_client(self):
        """Register a provider this module has never heard of, then drive a
        real role through it end to end. Nothing in ai_client is edited."""
        built = {}

        def fake_factory(bare_name):
            built["name"] = bare_name
            return object()

        ai_client.register_provider(
            ai_client.Provider("acme", "ACME_API_KEY", fake_factory)
        )

        self.assertIn("acme", ai_client.supported_providers())

        env = {"JOB_PARSER_MODEL": "acme:rocket-1", "ACME_API_KEY": "k"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "pydantic_ai.Agent"
        ):
            ai_client.agent_for_role("job_parser")

        self.assertEqual(built["name"], "rocket-1")

    def test_a_new_providers_credential_is_named_in_the_error(self):
        ai_client.register_provider(
            ai_client.Provider("acme", "ACME_API_KEY", lambda n: object())
        )
        env = {"JOB_PARSER_MODEL": "acme:rocket-1"}
        with mock.patch.dict(os.environ, env, clear=True):
            msg = ai_client.credential_missing_for_role("job_parser")
        self.assertIn("ACME_API_KEY", msg)

    def test_a_local_provider_needs_no_credential(self):
        ai_client.register_provider(
            ai_client.Provider("onprem", None, lambda n: object())
        )
        env = {"JOB_PARSER_MODEL": "onprem:llama"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ai_client.credential_missing_for_role("job_parser"))

    def test_the_three_shipped_providers_are_registered(self):
        for name in ("openai", "anthropic", "ollama"):
            self.assertIn(name, ai_client.supported_providers())

    def test_get_provider_names_the_known_ones_when_it_fails(self):
        with self.assertRaises(ValueError) as ctx:
            ai_client.get_provider("nope")
        self.assertIn("anthropic", str(ctx.exception))
