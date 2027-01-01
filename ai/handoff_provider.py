"""A provider with no API behind it: requests are written out and answered by hand.

The pipeline's quality has to be judged before any money is spent on it, and an API quota
is finite. Under this provider a step builds exactly the prompt it would have sent, and
instead of calling a vendor it writes the request to a file and stops. Whoever is driving
the pipeline — a Claude Code session, or the owner in an editor — writes the answer back
as JSON, and the provider validates it against the very same Pydantic schema the API path
uses. Same steps, same prompts, same contract; only the transport differs.

How a run works:

1. the step calls :meth:`HandoffProvider.ask`; the request lands in ``<root>/pending/``
   and :class:`ai.llm.AnswerPending` is raised, carrying the file's path;
2. the caller catches it and carries on with the other items, so one pass produces every
   unanswered request rather than stopping at the first;
3. the driver answers each one in ``<root>/answers/``;
4. the same command is run again. Answers already on disk are returned straight away, so
   a run resumes where it stopped and nothing is asked twice.

Request ids are content-addressed — a hash of role, schema, system, instruction and
source — which is what makes step 4 work: an identical request is an answer already
given, and changing a prompt by one word asks a genuinely new question.

The answers directory doubles as a record of the run: it is a readable, re-playable
transcript of every decision the pipeline made, which is the thing stage 2 has to judge.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from pydantic import ValidationError

from .llm import (
    ROLE_TIERS,
    AnswerPending,
    DEFAULT_SYSTEM,
    LlmError,
    T,
    check_role,
    estimate_tokens,
)

DEFAULT_ROOT = Path("var/llm")

# What the dry run is compared against when projecting a cost. The handoff provider has
# no usage numbers of its own, so it estimates tokens and prices them as if the run had
# gone to the model the Claude adapter would have used for that tier.
REFERENCE_PROVIDER = "anthropic"


class HandoffProvider:
    """Writes requests to disk; reads answers back and validates them."""

    name = "handoff"

    def __init__(self, root: str | Path | None = None) -> None:
        root = root or os.environ.get("LLM_HANDOFF_DIR", "") or DEFAULT_ROOT
        self.root = Path(root)
        self.pending_dir = self.root / "pending"
        self.answers_dir = self.root / "answers"
        self.usage: list[dict[str, object]] = []
        # What *this* run asked and has not got back. The queue on disk is a different
        # thing: content-addressed ids mean an edited prompt leaves its old request
        # there forever, and a resumed run does not re-ask what it reads from cache.
        self.asked: list[Path] = []

    @property
    def configured(self) -> bool:
        """Always ready: it needs a writable directory, not a credential."""
        try:
            self.pending_dir.mkdir(parents=True, exist_ok=True)
            self.answers_dir.mkdir(parents=True, exist_ok=True)
            return True
        except OSError:
            return False

    def model_for(self, role: str) -> str:
        return f"handoff:{check_role(role)}"

    # ------------------------------------------------------------------ paths

    @staticmethod
    def request_id(role: str, schema_name: str, system: str, instruction: str,
                   source: str) -> str:
        digest = hashlib.sha256(
            "\x00".join([role, schema_name, system, instruction, source]).encode("utf-8")
        ).hexdigest()
        return digest[:16]

    def request_path(self, role: str, request_id: str) -> Path:
        return self.pending_dir / f"{role}-{request_id}.md"

    def answer_path(self, role: str, request_id: str) -> Path:
        return self.answers_dir / f"{role}-{request_id}.json"

    def asked_pending(self) -> list[Path]:
        """What this run is actually waiting for, in the order it asked.

        A step can write several requests — a passage asks the judge about each of its
        statements — while the exception that stops it carries one path, so the run's own
        list names one per step and understates the round. This is the full set, and
        unlike :meth:`pending` it holds nothing abandoned by an earlier prompt.
        """
        return [path for path in self.asked
                if not (self.answers_dir / f"{path.stem}.json").exists()]

    def answered(self, stems: list[str]) -> bool:
        """Has any of these requests (by file stem, ``role-id``) been answered?

        The jobs worker parks a waiting run with the stems it asked and calls this on
        every tick: the moment the driver writes one answer, the run goes back in the
        queue and the next round of requests appears without anyone re-running it.
        """
        return any((self.answers_dir / f"{stem}.json").exists() for stem in stems)

    def pending(self) -> list[Path]:
        """Every request in the queue still waiting for an answer, oldest first.

        Includes requests **abandoned** by an edited prompt: ids are content-addressed,
        so changing one word leaves the old request on disk for good. For what a run is
        waiting on right now, use :meth:`asked_pending`.
        """
        if not self.pending_dir.exists():
            return []
        waiting = [
            path for path in sorted(self.pending_dir.glob("*.md"))
            if not (self.answers_dir / f"{path.stem}.json").exists()
        ]
        return waiting

    # -------------------------------------------------------------------- ask

    def ask(self, role: str, schema: type[T], instruction: str, *,
            source: str | None = None, system: str | None = None,
            effort: str | None = None, max_tokens: int = 16000) -> T:
        tier = check_role(role)
        system = system or DEFAULT_SYSTEM
        source = source or ""
        request_id = self.request_id(role, schema.__name__, system, instruction, source)

        if not self.configured:
            raise LlmError(f"handoff directory {self.root} is not writable")

        answer_file = self.answer_path(role, request_id)
        if answer_file.exists():
            return self._load(answer_file, role, schema, tier, instruction, source)

        request_file = self.request_path(role, request_id)
        if request_file not in self.asked:
            self.asked.append(request_file)
        request_file.write_text(
            self._render_request(role, tier, schema, system, instruction, source,
                                 request_id, answer_file, effort, max_tokens),
            encoding="utf-8",
        )
        raise AnswerPending(request_file, role)

    def _load(self, answer_file: Path, role: str, schema: type[T], tier: str,
              instruction: str, source: str) -> T:
        raw = answer_file.read_text(encoding="utf-8").strip()
        # Be forgiving about a fenced block: the answer is usually written by a model.
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1]
            if raw.rstrip().endswith("```"):
                raw = raw.rstrip()[: -3]
        try:
            parsed = schema.model_validate_json(raw)
        except ValidationError as error:
            raise LlmError(
                f"{role}: the answer in {answer_file} does not match "
                f"{schema.__name__}:\n{error}"
            ) from error
        except json.JSONDecodeError as error:
            raise LlmError(f"{role}: {answer_file} is not valid JSON: {error}") from error

        self.usage.append(self._usage_row(role, tier, instruction, source, raw))
        return parsed

    def _usage_row(self, role: str, tier: str, instruction: str, source: str,
                   answer: str) -> dict[str, object]:
        """Estimated tokens, and what the same call would have cost on the API."""
        from .anthropic_provider import MODELS, PRICES

        input_tokens = estimate_tokens(instruction) + estimate_tokens(source)
        output_tokens = estimate_tokens(answer)
        model = MODELS[tier]
        per_in, per_out, _ = PRICES.get(model, (0.0, 0.0, 0.0))
        return {
            "role": role,
            "model": self.model_for(role),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "estimated": True,
            "projected_model": model,
            "projected_usd": round(
                (input_tokens * per_in + output_tokens * per_out) / 1_000_000, 6
            ),
        }

    # ---------------------------------------------------------------- request

    def _render_request(self, role: str, tier: str, schema: type[T], system: str,
                        instruction: str, source: str, request_id: str,
                        answer_file: Path, effort: str | None,
                        max_tokens: int) -> str:
        """The request as a file a person (or a session) can answer without guessing."""
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, indent=2)
        parts = [
            f"# LLM request `{role}` · `{request_id}`",
            "",
            "Answer this by writing **only** the JSON described under "
            "“expected answer” to:",
            "",
            f"    {answer_file}",
            "",
            "No prose, no fences, no commentary — the file is parsed and validated "
            f"against `{schema.__name__}`. Then re-run the same command: answers "
            "already on disk are reused, so nothing is asked twice.",
            "",
            "| | |",
            "|---|---|",
            f"| role | `{role}` |",
            f"| tier | `{tier}` |",
            f"| schema | `{schema.__name__}` |",
            f"| effort | `{effort or 'default'}` |",
            f"| max tokens | {max_tokens} |",
            "",
            "## system",
            "",
            system,
            "",
            "## instruction",
            "",
            instruction,
            "",
        ]
        if source:
            parts += ["## source", "", source, ""]
        parts += [
            "## expected answer",
            "",
            f"JSON matching this schema (`{schema.__name__}`):",
            "",
            "```json",
            schema_json,
            "```",
            "",
        ]
        return "\n".join(parts)

    def cost_report(self) -> list[dict[str, object]]:
        return list(self.usage)

    def queue_cost(self) -> list[dict[str, object]]:
        """Price the whole queue on disk, not just this process's calls.

        ``cost_report`` only knows the calls one process made, and a resumed run makes
        almost none: every step returns early from its own guard. But the question
        stage 2 has to answer — what would this run have cost against the API — is
        answerable from the files themselves, which are the run's lasting artefact.

        Input is measured from the request file, because that is what the API would
        receive: system prompt, instruction, source and the schema (sent as the output
        format, and charged). Output is measured from the answer.
        """
        from .anthropic_provider import MODELS, PRICES

        rows: list[dict[str, object]] = []
        for request in sorted(self.pending_dir.glob("*.md")):
            answer_file = self.answers_dir / f"{request.stem}.json"
            if not answer_file.exists():
                continue   # abandoned or still waiting: nothing was ever answered
            role = request.stem.rsplit("-", 1)[0]
            tier = ROLE_TIERS.get(role)
            if tier is None:
                continue
            model = MODELS[tier]
            per_in, per_out, _ = PRICES.get(model, (0.0, 0.0, 0.0))
            input_tokens = estimate_tokens(request.read_text(encoding="utf-8"))
            output_tokens = estimate_tokens(answer_file.read_text(encoding="utf-8"))
            rows.append({
                "role": role,
                "model": f"handoff:{tier}",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "estimated": True,
                "projected_model": model,
                "projected_usd": round(
                    (input_tokens * per_in + output_tokens * per_out) / 1_000_000, 6),
            })
        return rows
