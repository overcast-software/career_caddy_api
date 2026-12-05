"""
CC-293: the demo seeders must write the same terminal status the task layer
writes (``completed``), not ``complete``.

The SPA's pollable service treats a row as in flight unless its status is in
its TERMINAL set. ``seed_guest`` and ``seed_demo_pipeline`` wrote ``complete``
for every Score / CoverLetter / Summary / Answer, so on prod the demo user's
cover letters polled as "Generating…" forever. Pin the vocabulary here so a
seeder edit cannot drift it again.
"""
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from job_hunting.models import Answer, CoverLetter, Score, Summary

TERMINAL = {"completed", "failed"}


class SeedDemoStatusVocabularyTests(TestCase):
    def test_seed_guest_writes_task_layer_statuses(self):
        call_command("seed_guest", stdout=StringIO())

        statuses = set()
        for model in (Score, CoverLetter, Summary, Answer):
            statuses |= set(model.objects.values_list("status", flat=True))

        self.assertTrue(statuses, "seed_guest created no AI rows")
        self.assertLessEqual(statuses, TERMINAL, statuses)

    def test_seed_demo_pipeline_scores_are_terminal(self):
        call_command("seed_guest", stdout=StringIO())
        call_command("seed_demo_pipeline", stdout=StringIO())

        statuses = set(Score.objects.values_list("status", flat=True))
        self.assertIn("completed", statuses)
        self.assertLessEqual(statuses, TERMINAL, statuses)
