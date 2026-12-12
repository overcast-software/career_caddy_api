from typing import Union
from jinja2 import Environment, FileSystemLoader
from pydantic_ai import Agent

from job_hunting.lib.ai_client import AiRole
from .schemas import JobMatchRequest, JobMatchResponse
from job_hunting.lib.services.prompt_utils import write_prompt_to_file


class JobScorer:
    def __init__(self, client=None, agent=None, role=None):
        self.client = client
        self.agent = agent
        # The role is a collaborator, injectable for tests. `client` is
        # vestigial — it held a raw OpenAI client before CC-300.
        self.role = role or AiRole.named("job_scorer")
        self.env = Environment(loader=FileSystemLoader("templates"), autoescape=False)  # nosec B701 - text/LLM prompt templates, not HTML

    def get_agent(self) -> Agent:
        """The scoring agent, on whichever provider SCORE_MODEL names.

        Before CC-300 this hardcoded `OpenAIResponsesModel("gpt-5")` with a
        silent Ollama fallback, read no env var, and had no row in the role
        registry — so scoring was the one feature a model setting could not
        reach. The default below is the model it used to hardcode, so this
        change moves no behaviour on its own.
        """
        if self.agent:
            return self.agent
        self.agent = self.role.agent(output_type=JobMatchResponse)
        return self.agent

    def score_job_match(
        self, job_description: Union[str, JobMatchRequest], resume: str = None, injected_prompt: str = None
    ) -> JobMatchResponse:
        # Handle input validation
        if isinstance(job_description, str):
            if resume is None:
                raise ValueError(
                    "resume parameter required when job_description is a string"
                )
            request = JobMatchRequest(job_description=job_description, resume=resume)
        else:
            request = job_description

        template = self.env.get_template("job_scorer_prompt.j2")
        prompt = template.render(
            job_description=request.job_description,
            resume=request.resume,
            injected_prompt=injected_prompt,
        )

        write_prompt_to_file(
            prompt,
            kind="job_scorer",
            identifiers={},
        )

        if self.agent is None:
            self.agent = self.get_agent()

        try:
            result = self.agent.run_sync(prompt)
        except Exception as e:
            raise ValueError(f"Scoring failed: {e}")

        if not hasattr(result, "output") or result.output is None:
            raise ValueError("Scoring failed: no structured output returned")

        # Attach usage data to the output for the caller to record
        output = result.output
        output._usage = result.usage()
        output._model_name = self._get_model_name()
        return output

    def _get_model_name(self) -> str:
        """Return a string name for the current model."""
        if self.agent is None:
            return "unknown"
        model = self.agent.model
        if isinstance(model, str):
            return model
        if hasattr(model, "model_name"):
            name = model.model_name
            return name() if callable(name) else str(name)
        return str(model)
