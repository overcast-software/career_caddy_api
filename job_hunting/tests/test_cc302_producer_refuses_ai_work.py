"""CC-302 — the producer refuses AI work; callers stop asking whether to.

CC-300 built ``AiRole`` and ``AiUnavailable`` so that nothing outside
``ai_client`` would branch on whether a credential exists. It then left nine
call sites doing exactly that, five of them in the new ``AiRole.named(x)
.credential_missing()`` form, which reads correct and is the same coupling.

The reason it survived is structural and worth stating, because it is what
these tests pin: a view that enqueues AI work NEVER CALLS AN LLM. The worker
does, minutes later, on another service. So the view has nothing to wrap in a
``try`` and no exception to catch — it needed a 503 and the only thing that
could give it one was a question.

The fix moves the refusal to the thing that ACCEPTS the work. ``enqueue``
already validates a kind at the producer; it now also tells that kind's role
to confirm it can work. A view enqueues and catches.
"""
from __future__ import annotations

import os
from unittest import mock

from django.test import TestCase

from job_hunting.lib import ai_client
from job_hunting.lib.ai_client import AiRole, AiUnavailable
from job_hunting.lib.cloud_tasks import enqueue, enqueue_cover_letter
from job_hunting.lib.job_kinds import KIND_AI_ROLES, KIND_REGISTRY


# WHY THESE TESTS USE ANTHROPIC RATHER THAN THE DEFAULT OPENAI ROLES.
#
# provider_credential_missing has two branches. The anthropic one reads
# os.environ directly and is a pure function of the environment. The openai
# one goes through get_client(), which memoizes a module-level client — so
# once ANY test in the process has built one, clearing OPENAI_API_KEY does
# not un-configure it and "this role cannot run" silently becomes false.
#
# That makes an openai-backed assertion order-dependent: it passes alone and
# fails after a test that configured a key. Pointing each role at anthropic
# and withholding ANTHROPIC_API_KEY tests the same branch of the producer
# with a credential state these tests actually control.
ANTHROPIC_SPEC = "anthropic:claude-haiku-4-5"


def _env_without_key(*role_names):
    """Point each role at anthropic, with no ANTHROPIC_API_KEY present."""
    return {AiRole.named(r).env_var: ANTHROPIC_SPEC for r in role_names}


def _env_with_key(*role_names):
    env = _env_without_key(*role_names)
    env["ANTHROPIC_API_KEY"] = "sk-test"
    return env


NO_KEYS: dict[str, str] = {}


class EnsureAvailableTests(TestCase):
    def test_returns_none_when_the_role_can_work(self):
        """A command, not a query — success is silence, so nothing can branch."""
        with mock.patch.dict(os.environ, _env_with_key("job_scorer"), clear=True):
            self.assertIsNone(AiRole.named("job_scorer").ensure_available())

    def test_raises_with_the_role_attached_when_it_cannot(self):
        env = _env_without_key("job_scorer")
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AiUnavailable) as ctx:
                AiRole.named("job_scorer").ensure_available()
        self.assertEqual(ctx.exception.role, "job_scorer")
        self.assertIn("ANTHROPIC_API_KEY", str(ctx.exception))

    def test_agent_routes_through_ensure_available(self):
        """One definition of 'can this role run', not two."""
        role = AiRole.named("job_scorer")
        with mock.patch.object(
            type(role), "ensure_available", side_effect=AiUnavailable("nope")
        ):
            with self.assertRaises(AiUnavailable):
                role.agent()


class EnqueueRefusesWorkItCannotDoTests(TestCase):
    """The producer is the door. It refuses before a row is ever accepted."""

    def test_every_ai_kind_in_the_map_is_a_real_kind(self):
        for kind in KIND_AI_ROLES:
            self.assertIn(kind, KIND_REGISTRY, f"{kind} is not a known job kind")

    def test_every_ai_role_in_the_map_is_a_real_role(self):
        known = {r.name for r in ai_client.agent_roles()}
        for kind, role in KIND_AI_ROLES.items():
            self.assertIn(role, known, f"{kind} maps to unknown role {role!r}")

    def test_enqueue_raises_for_an_ai_kind_with_no_credential(self):
        env = _env_without_key(*KIND_AI_ROLES.values())
        with mock.patch.dict(os.environ, env, clear=True):
            for kind in KIND_AI_ROLES:
                with self.subTest(kind=kind):
                    with self.assertRaises(AiUnavailable):
                        enqueue(kind, some_id=1)

    def test_enqueue_accepts_a_non_ai_kind_with_no_credential(self):
        """Federation has no LLM in it; a missing API key must not block it."""
        with mock.patch.dict(os.environ, NO_KEYS, clear=True):
            with mock.patch(
                "job_hunting.lib.cloud_tasks.cloud_tasks_enabled", return_value=False
            ):
                enqueue("federation_dispatch", activity_id=1)
        from job_hunting.models import Job

        self.assertTrue(Job.objects.filter(kind="federation_dispatch").exists())

    def test_unknown_kind_still_fails_before_the_role_check(self):
        with mock.patch.dict(os.environ, NO_KEYS, clear=True):
            with self.assertRaises(ValueError):
                enqueue("not_a_kind")

    def test_cover_letter_producer_refuses_on_the_gcp_branch_too(self):
        """enqueue_cover_letter bypasses enqueue() on GCP — CC-169's split.

        Without its own check this would be the one AI path that still
        accepted work it could not do, on the deployment that actually runs.
        """
        env = _env_without_key("cover_letter")
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch(
                "job_hunting.lib.cloud_tasks.cloud_tasks_enabled", return_value=True
            ):
                with mock.patch(
                    "job_hunting.lib.cloud_tasks._create_task"
                ) as create_task:
                    with self.assertRaises(AiUnavailable):
                        enqueue_cover_letter(1)
        create_task.assert_not_called()


class NobodyAsksAnymoreTests(TestCase):
    """The regression guard. A new `if role.credential_missing():` fails here.

    Grep-as-a-test is blunt, but this coupling has now been introduced twice —
    once before CC-300 and once by CC-300's own refactor, in a prettier form
    that read as correct. A reviewer will not catch the third one.
    """

    def test_credential_missing_has_no_production_callers(self):
        import pathlib

        root = pathlib.Path(ai_client.__file__).resolve().parent.parent
        offenders = []
        for path in root.rglob("*.py"):
            if "tests" in path.parts or path.name == "ai_client.py":
                continue
            for n, line in enumerate(path.read_text().splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#") or stripped.startswith("*"):
                    continue
                if "credential_missing(" in stripped:
                    offenders.append(f"{path.relative_to(root)}:{n}: {stripped}")

        self.assertEqual(
            offenders,
            [],
            "credential_missing is a report for the admin page, not a gate. "
            "Call ensure_available (accepting work) or agent (running it) and "
            "catch AiUnavailable:\n  " + "\n  ".join(offenders),
        )
