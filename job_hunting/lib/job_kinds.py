"""Kind registry — the single source mapping a Job ``kind`` to its worker fn.

Both async transports consult this ONE dict so they can never drift:

- the Cloud Tasks handler (``/tasks/run-job/``, GCP) dispatches by ``kind``
- the self-host runner (``manage.py run_jobs``) dispatches by ``kind``

Mirrors the ``COVER_LETTER_TASK`` const pattern from CC-169 (a single dotted
path both transports shared), generalized to N kinds. Worker fns live in
``job_hunting.lib.tasks`` and already take PKs + re-fetch, so they are
transport-agnostic and safe to run synchronously from either side.

To migrate a path: add its ``kind`` here, then flip the call site from
``async_task("...", ...)`` to ``enqueue("<kind>", **payload)``. The registry
is the only place the kind→fn mapping is written.
"""

from __future__ import annotations

from importlib import import_module

# kind -> dotted path of the lib/tasks.py worker fn. Import is lazy (resolved
# in resolve_kind) so importing this module stays cheap and doesn't drag in
# the AI/scoring dependency graph at Django startup.
KIND_REGISTRY: dict[str, str] = {
    # CC-214 validation slice: the first migrated path.
    "score": "job_hunting.lib.tasks.score_job",
    # CC-202 — summary generation (summaries.py SummaryViewSet.create).
    "summary": "job_hunting.lib.tasks.summary_job",
    # CC-203 — question/answer generation (questions.py answer-create path).
    "answer": "job_hunting.lib.tasks.answer_job",
    # CC-205 — JobApplication match (jobs.py JA match-trigger create path).
    "job_application_match": "job_hunting.lib.tasks.job_application_match_job",
    # CC-206 — ActivityPub outbound dispatch (fire-now + run_after delay). The
    # retry state machine (FederationActivity.retry_count/next_attempt_at +
    # sweep_pending_dispatches, migrated to the GCP clock by CC-213) is
    # unchanged; this is only the enqueue seam.
    "federation_dispatch": "job_hunting.lib.federation_dispatch.dispatch_one",
    # CC-206 — ActivityPub inbound verify+process. The raw request body rides
    # the JSON payload base64-encoded (AP bodies are small); the task wrapper
    # base64-decodes before calling process_inbound_activity.
    "federation_inbox": "job_hunting.lib.federation_inbox.run_inbound_activity_task",
    # CC-204 — resume ingest. The uploaded blob is persisted to Resume.file
    # (default_storage) by the ingest view; the payload carries only resume_id,
    # and the worker reads the bytes back from storage.
    "resume_ingest": "job_hunting.lib.tasks.resume_parse_job",
    # CC-207b — browser-less scrape TEXT parse (extension-direct + from-text +
    # the parse_scrape sync=False re-entry). NOT the scrape_runner claim path
    # (that's status='hold' browser captures) — this is a text-already-captured
    # LLM parse, re-read by scrape_id. Payload carries scrape_id + scalars only.
    "parse_scrape": "job_hunting.lib.tasks.parse_scrape_job",
    # CC-207b — staff ScrapeProfile sharpen request (light DB write).
    "sharpen_scrape_profile": "job_hunting.lib.tasks.sharpen_scrape_profile",
    # CC-208 — cover-letter generation. The LAST path to join the registry,
    # and it joins for the SELF-HOST side only: CC-169 shipped cover-letter
    # before the unified design, so on GCP it still has its own producer and
    # its own /tasks/cover-letter/ handler (see cloud_tasks.enqueue_cover_letter).
    # Registering it here is what gives the non-GCP branch a transport now that
    # django-q2 is gone — without this, retiring the qcluster would have left
    # self-host cover letters with nowhere to go.
    "cover_letter": "job_hunting.lib.tasks.cover_letter_job",
}


# kind -> the AI role its worker will run on, for the kinds whose producer
# must refuse work it already knows cannot be done (CC-302).
#
# WHY THIS LIVES BESIDE KIND_REGISTRY: a view that enqueues AI work never
# calls an LLM — the worker does, minutes later, on another service — so the
# view has nothing to wrap in a try/except and used to ask a credential
# helper instead, which put the AI layer's business inside an HTTP method.
# `enqueue` is the one place that already knows a kind's identity, so it is
# where the role gets TOLD to confirm it can work. The view then simply
# enqueues and catches AiUnavailable.
#
# DELIBERATELY ONLY THESE FOUR. They are exactly the kinds whose producers
# already guarded before CC-302, so this map changes WHERE the refusal
# happens, not WHICH work gets refused. The other AI-backed kinds
# (resume_ingest, parse_scrape, job_application_match) accept work today and
# fail in the worker; moving them here would be a new behaviour change and
# belongs in its own ticket.
KIND_AI_ROLES: dict[str, str] = {
    "score": "job_scorer",
    "summary": "summary",
    "answer": "answer",
    "cover_letter": "cover_letter",
}


# Worker verdicts that mean "the job did NOT produce its result row" (as
# opposed to a healthy completion). Both transports (the Cloud Tasks
# /tasks/run-job/ handler and the self-host run_jobs runner) log these at
# WARNING so a job that terminates without doing its work is VISIBLE — the
# CC-214 slice was a total blackout where exactly this class of silent
# terminal verdict returned a clean success with no app-level log line.
NON_COMPLETED_VERDICTS = frozenset(
    {"missing", "failed", "source_missing", "unknown_kind"}
)


def job_ref(payload: dict) -> str:
    """A compact 'k=v' id string for the record a job payload targets.

    The generic dispatch layer doesn't know a kind's schema, so we surface
    every ``*_id`` scalar in the payload (score_id, cover_letter_id,
    scrape_id, …). This is what makes a processing log line greppable back to
    the row a job acted on. Shared by both transports so their logs match.
    """
    if not isinstance(payload, dict):
        return "(no id in payload)"
    ids = {
        k: v
        for k, v in payload.items()
        if k.endswith("_id") and isinstance(v, (str, int))
    }
    return " ".join(f"{k}={v}" for k, v in ids.items()) or "(no id in payload)"


class UnknownKind(KeyError):
    """Raised when a Job/handler references a kind not in the registry."""


def resolve_kind(kind: str):
    """Return the callable worker fn registered for ``kind``.

    Raises ``UnknownKind`` if the kind isn't registered — the caller decides
    whether that's a terminal 200 (handler: a bad task never becomes good) or
    a failed Job (runner). Never dispatches an arbitrary importable: only the
    fixed set of dotted paths in ``KIND_REGISTRY`` is reachable.
    """
    dotted = KIND_REGISTRY.get(kind)
    if dotted is None:
        raise UnknownKind(kind)
    module_path, _, attr = dotted.rpartition(".")
    module = import_module(module_path)
    return getattr(module, attr)
