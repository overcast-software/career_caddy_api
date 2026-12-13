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
            for role in ai_client.AiRole.all():
                self.assertIn(
                    role.provider.name,
                    ai_client.supported_providers(),
                    f"role {role.name} resolves to an unsupported provider",
                )
                self.assertTrue(
                    role.model_name, f"role {role.name} resolved to an empty model"
                )

    def test_role_names_are_unique(self):
        names = [r.name for r in ai_client.AiRole.all()]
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
            for role in ai_client.AiRole.all():
                self.assertEqual(
                    role.model_spec,
                    ANTHROPIC_SPEC,
                    f"role {role.name} ignored CADDY_DEFAULT_MODEL",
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
        # A credential, because a role now REFUSES to build an agent
        # without one rather than handing back something unusable.
        env = {"CADDY_DEFAULT_MODEL": ANTHROPIC_SPEC,
               "ANTHROPIC_API_KEY": "sk-test"}
        for role in ai_client.AiRole.all():
            env[role.env_var] = ANTHROPIC_SPEC

        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "pydantic_ai.models.anthropic.AnthropicModel"
        ), mock.patch("pydantic_ai.Agent"), mock.patch(
            "pydantic_ai.models.openai.OpenAIResponsesModel"
        ) as openai_model, mock.patch(
            "pydantic_ai.models.openai.OpenAIChatModel"
        ) as ollama_model:
            for role in ai_client.AiRole.all():
                role.agent()

        openai_model.assert_not_called()
        ollama_model.assert_not_called()

    def test_credential_message_names_the_configured_providers_key(self):
        """A role on Anthropic must not be told to set OPENAI_API_KEY."""
        env = {"JOB_PARSER_MODEL": ANTHROPIC_SPEC}
        with mock.patch.dict(os.environ, env, clear=True):
            msg = ai_client.AiRole.named("job_parser").credential_missing()
        self.assertIsNotNone(msg)
        self.assertIn("ANTHROPIC_API_KEY", msg)

        env = {"JOB_PARSER_MODEL": ANTHROPIC_SPEC, "ANTHROPIC_API_KEY": "sk-test"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ai_client.AiRole.named("job_parser").credential_missing())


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
            defaults = {role.model_spec for role in ai_client.AiRole.all()}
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
            msg = ai_client.AiRole.named("job_parser").credential_missing()
        self.assertIn("ACME_API_KEY", msg)

    def test_a_local_provider_needs_no_credential(self):
        ai_client.register_provider(
            ai_client.Provider("onprem", None, lambda n: object())
        )
        env = {"JOB_PARSER_MODEL": "onprem:llama"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ai_client.AiRole.named("job_parser").credential_missing())

    def test_the_three_shipped_providers_are_registered(self):
        for name in ("openai", "anthropic", "ollama"):
            self.assertIn(name, ai_client.supported_providers())

    def test_get_provider_names_the_known_ones_when_it_fails(self):
        with self.assertRaises(ValueError) as ctx:
            ai_client.get_provider("nope")
        self.assertIn("anthropic", str(ctx.exception))


class RoleAsCollaboratorTests(TestCase):
    """A role is an object you hand to a service, not a string you look up.

    The point of these two tests is what they DO NOT do. Neither patches
    `pydantic_ai`, an SDK model class, or a module path. A test that has to
    reach into a third-party library to make the subject testable is telling
    you the subject has no seam; these inject a double instead, which is only
    possible because the collaborator arrives through the constructor.
    """

    class FakeAgent:
        def __init__(self, output):
            self._output = output
            self.prompts = []

        def run_sync(self, prompt):
            self.prompts.append(prompt)
            return type("Result", (), {"output": self._output})()

    class FakeRole:
        """Responds to `agent`. That is the whole contract."""

        def __init__(self, agent=None, unavailable=None):
            self._agent = agent
            self._unavailable = unavailable
            self.kwargs = None

        def agent(self, **kwargs):
            self.kwargs = kwargs
            if self._unavailable:
                raise ai_client.AiUnavailable(self._unavailable, role="fake")
            return self._agent

    def test_a_service_uses_the_role_it_was_given(self):
        from job_hunting.lib.services.summary_service import SummaryService

        agent = self.FakeAgent("a summary")
        role = self.FakeRole(agent=agent)
        svc = SummaryService(job=None, resume_markdown="resume md", role=role)
        svc.job = type("J", (), {"description": "a job", "id": "jp1"})()

        self.assertEqual(svc.generate_content(), "a summary")
        self.assertIn("system_prompt", role.kwargs)
        self.assertEqual(len(agent.prompts), 1)

    def test_a_role_that_cannot_run_raises_rather_than_returning_none(self):
        """Every caller that got a None had to invent its own error message
        for the same condition. One exception carries the sentence."""
        role = self.FakeRole(unavailable="AI client not configured. Set ACME_KEY.")
        with self.assertRaises(ai_client.AiUnavailable) as ctx:
            role.agent()
        self.assertIn("ACME_KEY", str(ctx.exception))


class AiRoleTests(TestCase):
    def test_agent_raises_when_the_provider_has_no_credential(self):
        env = {"JOB_PARSER_MODEL": ANTHROPIC_SPEC}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ai_client.AiUnavailable) as ctx:
                ai_client.AiRole.named("job_parser").agent()
        self.assertIn("ANTHROPIC_API_KEY", str(ctx.exception))
        self.assertEqual(ctx.exception.role, "job_parser")

    def test_a_role_knows_its_provider_and_bare_model_name(self):
        env = {"JOB_PARSER_MODEL": "anthropic:claude-haiku-4-5"}
        with mock.patch.dict(os.environ, env, clear=True):
            role = ai_client.AiRole.named("job_parser")
            self.assertEqual(role.provider.name, "anthropic")
            self.assertEqual(role.model_name, "claude-haiku-4-5")
            self.assertEqual(role.source, "env")

    def test_source_says_default_when_no_env_var_is_set(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ai_client.AiRole.named("job_parser").source, "default")

    def test_an_unknown_role_names_the_known_ones(self):
        with self.assertRaises(ValueError) as ctx:
            ai_client.AiRole.named("nope")
        self.assertIn("job_parser", str(ctx.exception))
