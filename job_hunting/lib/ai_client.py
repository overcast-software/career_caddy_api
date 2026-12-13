import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

# Module-level cache
_API_KEY = None
_CLIENT = None
_TIMEOUT = None


def _normalize_key(key):
    """Normalize API key by stripping whitespace and returning None if empty."""
    if key is None:
        return None
    key = str(key).strip()
    return key if key else None


def get_api_key(required=False):
    """Get the currently effective API key from cache or environment."""
    global _API_KEY

    if _API_KEY is None:
        _API_KEY = _normalize_key(os.environ.get("OPENAI_API_KEY")) or _normalize_key(
            os.environ.get("OPENAI_API_KEY")
        )

    if _API_KEY is None and required:
        raise RuntimeError("OPENAI_API_KEY not configured")

    return _API_KEY


# ---------------------------------------------------------------------------
# The provider registry.
#
# A provider is DATA, not a branch. Adding one is a `register_provider` call
# and nothing else — no edit to this module's logic, no new `elif`, no second
# place to keep in sync. That is the difference between a factory with a
# switch in it and an interface you can extend from outside, and it is the
# whole point of CC-300's second pass.
#
# Each provider owns three facts and nothing more:
#   name            the prefix a model spec uses, as in "anthropic:..."
#   credential_env  the env var holding its key, or None when it needs none
#   factory         bare model name -> a pydantic-ai model object
#
# The factory imports its SDK lazily, so a provider whose extra is not
# installed costs nothing until something actually selects it.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Provider:
    name: str
    credential_env: Optional[str]
    factory: Callable[[str], Any]


_PROVIDERS: Dict[str, Provider] = {}


def register_provider(provider: Provider) -> None:
    """Make a provider selectable. Safe to call from anywhere, at import time."""
    _PROVIDERS[provider.name] = provider


def supported_providers() -> tuple:
    """Every provider currently registered, in a stable order."""
    return tuple(sorted(_PROVIDERS))


def get_provider(name: str) -> Provider:
    try:
        return _PROVIDERS[name]
    except KeyError:
        raise ValueError(
            f"Unknown provider {name!r}. Supported: "
            f"{', '.join(supported_providers())}."
        ) from None


def _openai_model(bare_name):
    from pydantic_ai.models.openai import OpenAIResponsesModel

    return OpenAIResponsesModel(bare_name)


def _anthropic_model(bare_name):
    from pydantic_ai.models.anthropic import AnthropicModel

    return AnthropicModel(bare_name)


def _ollama_model(bare_name):
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.ollama import OllamaProvider

    return OpenAIChatModel(
        model_name=bare_name,
        provider=OllamaProvider(
            base_url=os.environ.get(
                "OLLAMA_API_BASE", "http://localhost:11434/v1"
            )
        ),
    )


register_provider(Provider("openai", "OPENAI_API_KEY", _openai_model))
register_provider(Provider("anthropic", "ANTHROPIC_API_KEY", _anthropic_model))
# Local. No credential, which is why credential_env is None rather than "".
register_provider(Provider("ollama", None, _ollama_model))

# MEASURED 2026-12-12 against the installed pydantic-ai: these model classes
# are ALREADY in the image, shipped by the pydantic-ai-slim extras in
# uv.lock. Each is one register_provider call away from being selectable.
# They are left unregistered because nobody has verified which env var each
# one reads, and a wrong credential_env produces a confidently wrong "set
# X" message. Verify the env var, then add the line.
#
#   bedrock      BedrockConverseModel   (AWS credentials, likely no single env)
#   cerebras     CerebrasModel
#   cohere       CohereModel
#   google       GoogleModel
#   groq         GroqModel
#   huggingface  HuggingFaceModel
#   openrouter   OpenRouterModel
#   xai          XaiModel
#
# `mistral` is listed as an extra in uv.lock but its module does not import
# in this environment, so it is NOT one line away. Checked, not assumed.


# ---------------------------------------------------------------------------
# The role registry.
#
# Every AI role in the api is a row here, and a row is the ONLY thing that
# decides which model a role runs on. It lived in api/views/admin.py until
# CC-300, which meant the one place that knew all the roles was a view —
# unreachable from the code that actually builds the agents, so each caller
# re-derived its own default and they drifted.
#
# Each row is (role, purpose, env_var, default). Resolution order for any
# role is its own env var, then CADDY_DEFAULT_MODEL, then the row's default.
# ---------------------------------------------------------------------------

GLOBAL_DEFAULT_MODEL = "openai:gpt-4o-mini"


def global_default_model():
    """The model a role falls back to when it has no opinion of its own."""
    return os.environ.get("CADDY_DEFAULT_MODEL") or GLOBAL_DEFAULT_MODEL


def global_default_source():
    return "env" if os.environ.get("CADDY_DEFAULT_MODEL") else "default"


def _agent_role_rows():
    """Every AI role as an AiRole. Use AiRole.all()."""
    g = global_default_model()
    caddy_default_set = bool(os.environ.get("CADDY_DEFAULT_MODEL"))
    return [
        # agents/ side — these route through agent_factory.get_model() in the
        # agents submodule, not through build_agent here. Listed so the admin
        # page shows the whole surface.
        AiRole("caddy", "Career Caddy CRUD agent", "CADDY_MODEL", g),
        AiRole("chat", "In-app chat sidebar", "CHAT_MODEL", g),
        AiRole("chat_smart", "Smarter-mode chat override (per-turn opt-in)", "CHAT_SMART_MODEL", "anthropic:claude-sonnet-4-6"),
        AiRole("job_extractor", "Structured extraction from job text", "JOB_EXTRACTOR_MODEL", g),
        AiRole("browser_scraper", "Browser-driven scrape agent", "BROWSER_SCRAPER_MODEL", g),
        # api side — every one of these resolves through build_agent below.
        AiRole("resume_ingest", "Parses uploaded resume into structured records", "RESUME_INGEST_MODEL", g if caddy_default_set else "openai:gpt-4o"),
        AiRole("job_parser", "Extracts JobPost fields from scraped HTML", "JOB_PARSER_MODEL", g if caddy_default_set else "openai:gpt-4o"),
        AiRole("hint_generator", "Suggests scrape selectors / tier-0 hints", "HINT_GENERATOR_MODEL", "openai:gpt-4o-mini"),
        AiRole("description_arbiter", "Picks between two job descriptions when scrapes disagree", "DESCRIPTION_ARBITER_MODEL", "openai:gpt-4o-mini"),
        AiRole("completeness_reviewer", "Final gate: does an extracted post read like a real job posting", "COMPLETENESS_REVIEWER_MODEL", "anthropic:claude-haiku-4-5"),
        AiRole("answer", "Answers an application question from career data", "ANSWER_MODEL", "openai:gpt-5"),
        AiRole("cover_letter", "Writes a cover letter for a job post", "COVER_LETTER_MODEL", "openai:gpt-5"),
        AiRole("summary", "Summarises a job post for the list view", "SUMMARY_MODEL", "openai:gpt-5"),
        AiRole("job_matcher", "Picks the job post an application page belongs to", "JOB_MATCHER_MODEL", "openai:gpt-5"),
        AiRole("job_scorer", "Scores how well a job post matches the user's profile", "SCORE_MODEL", "openai:gpt-5"),
    ]


# NOTE 2026-12-12 on the five "openai:gpt-5" rows below. A probe of the live
# OpenAI API with the project's own key that day returned
# 404 "The model `gpt-5` has been deprecated" — gpt-5 is not currently an
# option on this account. The default stays gpt-5 by decision: it states what
# these roles are meant to run on, and turning the option back on is an
# account change rather than a code change.
#
# What that costs, so nobody rediscovers it: a role left on this default
# fails at call time with a 404 naming the model, not with anything about
# configuration. Point the role at a model the account serves — any provider
# — and it works. An Anthropic model chosen to match the role's intent is a
# valid substitute; that choice is config, which is the whole point of the
# registry.


def agent_roles():
    """Every AI role. Kept as a function because the admin page renders the
    whole list; a caller after ONE role wants AiRole.named()."""
    return _agent_role_rows()


class AiUnavailable(RuntimeError):
    """A role was asked to work and cannot, because its provider has no key.

    Carries the sentence a person should read. Whoever is translating to a
    response catches it — a view returns 503, a background job marks its row
    failed — and neither has to know what a provider or a credential is.

    This exists so callers stop ASKING. Before it, six views and jobs called
    a "is a credential present?" helper before delegating, which put the AI
    layer's business inside an HTTP layer's method. Send the message; let the
    role object answer for itself.
    """

    def __init__(self, message, role=None):
        super().__init__(message)
        self.role = role


@dataclass(frozen=True)
class AiRole:
    """One AI role, and everything that decides how it runs.

    A role is not a string. It knows which env var configures it, what it
    falls back to, which provider that resolves to, and whether that provider
    has a credential. Ask it for an agent and it either hands one over or
    raises AiUnavailable. Nothing outside this module needs to take it apart.

    Services take a role as a collaborator, so a test hands over a fake that
    responds to `agent` instead of reaching into pydantic-ai's internals.
    """

    name: str
    purpose: str
    env_var: str
    default: str

    @classmethod
    def all(cls):
        return _agent_role_rows()

    @classmethod
    def named(cls, name):
        for role in _agent_role_rows():
            if role.name == name:
                return role
        raise ValueError(
            f"Unknown AI role {name!r}. Known roles: "
            f"{', '.join(r.name for r in _agent_role_rows())}."
        )

    @property
    def model_spec(self):
        """The 'provider:model' string this role resolves to right now."""
        return _raw_model_setting(self.env_var, self.default)

    @property
    def source(self):
        """Where that came from, for the admin page. 'env' or 'default'."""
        return "env" if os.environ.get(self.env_var) else "default"

    @property
    def provider(self):
        provider_name, _bare = split_model_spec(self.model_spec, source=self.env_var)
        return get_provider(provider_name)

    @property
    def model_name(self):
        _provider, bare = split_model_spec(self.model_spec, source=self.env_var)
        return bare

    def credential_missing(self):
        """The sentence naming the missing key, or None. A REPORT, not a gate.

        Its one production caller is the admin page, which renders a table of
        roles it is NOT running and needs the sentence as a cell. Anything
        about to USE a role calls `agent`; anything about to ACCEPT WORK for
        one calls `ensure_available`. Both raise.

        If you are writing `if role.credential_missing():` then you are asking
        a question whose only answer is "so do not proceed" — which is what
        the exception already says, once, in words a person can read. That
        branch is the coupling CC-300 set out to remove and CC-302 finished.
        """
        return provider_credential_missing(self.env_var, self.default)

    def ensure_available(self):
        """Confirm this role can work. Returns nothing; raises AiUnavailable.

        A COMMAND, not a query. It returns None on success precisely so that
        a caller cannot branch on it and cannot invent its own sentence for a
        condition this object already describes.

        It exists for the one caller that genuinely cannot "just use it and
        catch": a producer ACCEPTING work it will not run itself. A view that
        enqueues a score never calls an LLM — Cloud Tasks does, minutes later
        — so the view has no call to wrap. Checking at the producer lets the
        door refuse the work while the view stays ignorant of credentials: it
        enqueues, and catches AiUnavailable if the door is shut.
        """
        missing = self.credential_missing()
        if missing:
            raise AiUnavailable(missing, role=self.name)

    def agent(self, **kwargs):
        """An Agent bound to this role's model, or AiUnavailable.

        Raises rather than returning None, because there is no sensible
        half-working agent and every caller that got a None had to invent its
        own error message for the same condition.
        """
        self.ensure_available()
        return build_agent(self.env_var, self.default, **kwargs)


def role_spec(role):
    """The (env_var, default) pair for one role. Raises on an unknown role."""
    r = AiRole.named(role)
    return r.env_var, r.default


def model_spec_for_role(role):
    """The resolved 'provider:model' string this role will run on."""
    return AiRole.named(role).model_spec


def agent_for_role(role, **kwargs):
    """Shorthand for AiRole.named(role).agent(...). Raises AiUnavailable."""
    return AiRole.named(role).agent(**kwargs)


def _raw_model_setting(env_var, default):
    """The role's configured model string, before any parsing.

    Precedence is the one api/views/admin.py _agent_role_specs documents:
    the role's own env var, then CADDY_DEFAULT_MODEL, then the caller's
    built-in default.
    """
    raw = os.environ.get(env_var) or os.environ.get("CADDY_DEFAULT_MODEL") or default
    return str(raw).strip() or str(default).strip()


def split_model_spec(spec, source="model", require_prefix=False):
    """Split a model setting into (provider, bare_name).

    A value with no prefix is read as OpenAI — that is what every bare id in
    this codebase has always meant, and existing deployments set
    ANSWER_MODEL=gpt-4o.

    `require_prefix=True` refuses a bare name instead. The structured roles
    (the extractor, the arbiter, the reviewer, the matcher) have always
    demanded an explicit provider, because a bare name there is how the Tier2
    misroute happened. Their callers keep that strictness; the prose roles
    keep the lenient default so an existing ANSWER_MODEL=gpt-4o still works.

    An UNKNOWN provider raises here, at config time, rather than surfacing
    later as a baffling model_not_found from whichever SDK happened to get
    the string. That is the same guard, for the same reason, as
    job_post_extractor._build_agent_for_model — added after the Tier2
    misroute (scrape #237 / jp 1550, 2026-04-30).
    """
    spec = str(spec).strip()
    if ":" not in spec:
        if require_prefix:
            raise ValueError(
                f"{source}={spec!r} must use 'provider:model' form "
                "(e.g. 'openai:gpt-4o', 'anthropic:claude-haiku-4-5')."
            )
        return "openai", spec
    provider, bare = spec.split(":", 1)
    provider, bare = provider.strip().lower(), bare.strip()
    if provider not in _PROVIDERS:
        raise ValueError(
            f"Unknown provider {provider!r} in {source}={spec!r}. "
            f"Supported: {', '.join(supported_providers())}."
        )
    if not bare:
        raise ValueError(f"{source}={spec!r} names provider {provider!r} with no model.")
    return provider, bare


def resolve_model_spec(env_var, default):
    """Resolve a per-role model to (provider, bare_name), prefix PRESERVED.

    This is the entry point for a role that can run on more than one
    provider. `resolve_model` below is the narrower OpenAI-only sibling, kept
    for callers that hand the id straight to the raw OpenAI SDK.
    """
    return split_model_spec(_raw_model_setting(env_var, default), source=env_var)


def resolve_model(env_var, default):
    """Resolve a per-role model id for the RAW OpenAI SDK.

    Same precedence as resolve_model_spec, but returns a BARE id — the shape
    client.chat.completions.create(model=...) needs — and RAISES on any
    non-openai provider, because get_client() builds an OpenAI client and
    nothing else.

    Use this only where the call really is the raw OpenAI SDK. A role that
    should follow its configured provider wants resolve_model_spec +
    build_prose_agent instead (see AnswerService / CoverLetterService).
    """
    provider, bare = resolve_model_spec(env_var, default)
    if provider != "openai":
        raise ValueError(
            f"{env_var} names provider {provider!r}, but this call site "
            "runs on the OpenAI client only (job_hunting.lib.ai_client."
            "get_client). Use an 'openai:' model here, or move the call site "
            "onto the pydantic-ai path (ai_client.build_prose_agent)."
        )
    return bare


def model_for(provider, bare_name):
    """Build the pydantic-ai model object for one provider.

    A lookup, deliberately. Before CC-300 eight places carried an if/elif
    ladder over provider names; the first pass collapsed them to one ladder,
    which was still a closed set — extending it meant editing it. Now the set
    lives in `_PROVIDERS` and this function has no opinion about which
    providers exist.
    """
    return get_provider(provider).factory(bare_name)


def build_agent(
    env_var,
    default,
    *,
    system_prompt=None,
    output_type=None,
    temperature=None,
    timeout=None,
    model_spec=None,
    require_prefix=False,
    **agent_kwargs,
):
    """A pydantic-ai Agent for one role, on whichever provider it is set to.

    This is the adapter every AI role goes through. A caller names its ROLE
    (by the env var that configures it) and says what shape it wants back.
    It never names a provider, an SDK or a model id.

    `output_type` is the only thing that separates a structured role from a
    prose one. Pass a pydantic model for structured extraction; leave it
    None for text.

    `model_spec` overrides the env lookup entirely — used by the scrape
    graph's tiers, which escalate to a specific model without disturbing the
    role's configured default.
    """
    spec = model_spec or _raw_model_setting(env_var, default)
    provider, bare = split_model_spec(
        spec, source=env_var, require_prefix=require_prefix
    )
    model = model_for(provider, bare)

    settings = {}
    if temperature is not None:
        settings["temperature"] = temperature
    if timeout is not None:
        settings["timeout"] = timeout

    from pydantic_ai import Agent

    kwargs = {"model_settings": settings or None}
    if system_prompt is not None:
        kwargs["system_prompt"] = system_prompt
    if output_type is not None:
        kwargs["output_type"] = output_type
    # Anything else the role needs on the Agent itself — `retries`, for one,
    # which the job matcher spends on a self-contradiction.
    kwargs.update(agent_kwargs)
    return Agent(model, **kwargs)


def build_prose_agent(provider, bare_name, system_prompt, temperature=None, timeout=None):
    """A str-output Agent for a prose role, bound to an already-split spec.

    Kept because AnswerService and CoverLetterService resolve the provider
    themselves — they branch on it for the raw-OpenAI path — so they arrive
    here with (provider, bare_name) rather than an env var. `build_agent` is
    the entry point for everything else.
    """
    from pydantic_ai import Agent

    model = model_for(provider, bare_name)

    settings = {}
    if temperature is not None:
        settings["temperature"] = temperature
    if timeout is not None:
        settings["timeout"] = timeout

    return Agent(
        model,
        system_prompt=system_prompt,
        model_settings=settings or None,
    )


def provider_credential_missing(env_var, default):
    """Message naming the missing credential for a role's provider, or None.

    The callers that gate an AI feature on `get_client() is None` were really
    asking "can this role run?", and the answer stopped being "is
    OPENAI_API_KEY set?" once a role could be pointed at Anthropic. Returns
    the same wording those gates already used, so an OpenAI-configured
    deployment sees exactly the response it saw before.
    """
    provider, _ = resolve_model_spec(env_var, default)
    if provider == "openai":
        # Kept distinct because the three prose services still build a raw
        # OpenAI client, and this must stay true to whether THAT succeeds.
        if get_client(required=False) is None:
            return "AI client not configured. Set OPENAI_API_KEY."
        return None
    key_env = get_provider(provider).credential_env
    if key_env and not _normalize_key(os.environ.get(key_env)):
        return f"AI client not configured. Set {key_env}."
    return None


# Models observed at RUNTIME to reject an explicit `temperature`. Learned from
# the API's own 400 rather than hardcoded, so it can't rot when OpenAI ships
# the next model — but cached, so the wasted round-trip happens at most once
# per model per process instead of on every single generation.
#
# VERIFIED 2026-08-12 against the live API: gpt-5 returns
#   400 "Unsupported value: 'temperature' does not support 0.7 with this
#        model. Only the default (1) value is supported."
# and the same request without `temperature` returns 200.
_NO_TEMPERATURE_MODELS = set()


def rejects_temperature(model):
    """True if this model has already 400'd on an explicit temperature."""
    return model in _NO_TEMPERATURE_MODELS


def note_temperature_rejected(model):
    """Record that `model` rejects an explicit temperature."""
    _NO_TEMPERATURE_MODELS.add(model)


def is_temperature_error(exc):
    """Whether an exception is the API complaining about `temperature`.

    Matched on the error text, not a model allowlist — the set of models with
    this restriction changes with every release, but the message does not.
    """
    return "temperature" in str(exc).lower()


def _read_timeout_env():
    """Read OpenAI HTTP timeout (in seconds) from environment without caching."""
    val = os.environ.get("OPENAI_TIMEOUT_SECONDS") or os.environ.get("OPENAI_TIMEOUT_SECS") or os.environ.get("OPENAI_HTTP_TIMEOUT")
    try:
        t = float(val) if val is not None else 900.0
    except Exception:
        t = 900.0
    if t and t > 0:
        return t
    return 900.0


def get_client(required=False):
    """Get a cached OpenAI client, creating one if needed."""
    global _CLIENT, _API_KEY, _TIMEOUT

    current_timeout = _read_timeout_env()

    # If we have a cached client and key and timeout hasn't changed, return it
    if _CLIENT is not None and _API_KEY is not None and _TIMEOUT == current_timeout:
        return _CLIENT

    # Try to get/refresh the API key
    current_key = get_api_key(required=False)
    if current_key is None:
        if required:
            raise RuntimeError("OPENAI_API_KEY not configured")
        return None

    # Import OpenAI only when we need to create a client
    try:
        from openai import OpenAI
    except ImportError:
        raise ImportError(
            "OpenAI package is required but not installed. Install with: pip install openai"
        )

    # Create and cache the client with configured timeout
    _API_KEY = current_key
    _TIMEOUT = current_timeout
    _CLIENT = OpenAI(api_key=_API_KEY, timeout=_TIMEOUT)
    return _CLIENT


def set_api_key(key):
    """Set the API key and rebuild the cached client."""
    global _API_KEY, _CLIENT, _TIMEOUT

    normalized_key = _normalize_key(key)
    if normalized_key is None:
        raise ValueError("OPENAI_API_KEY must be a non-empty string")

    # Update environment and cache
    os.environ["OPENAI_API_KEY"] = normalized_key
    _API_KEY = normalized_key

    # Import OpenAI only when we need to create a client
    try:
        from openai import OpenAI
    except ImportError:
        raise ImportError(
            "OpenAI package is required but not installed. Install with: pip install openai"
        )

    # Rebuild and cache the client with configured timeout
    current_timeout = _read_timeout_env()
    _TIMEOUT = current_timeout
    _CLIENT = OpenAI(api_key=_API_KEY, timeout=_TIMEOUT)


# Initialize the API key from environment on module load (but don't create client)
_API_KEY = _normalize_key(os.environ.get("OPENAI_API_KEY")) or _normalize_key(
    os.environ.get("OPENAI_API_KEY")
)
# Initialize timeout from environment (seconds)
_TIMEOUT = (_read_timeout_env())
