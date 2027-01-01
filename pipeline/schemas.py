"""What each pipeline step is allowed to answer.

These schemas are the pipeline's real specification: the provider enforces them (or, with
the handoff provider, they are validated on the way in), so a step cannot quietly return
prose, a missing field or an extra one. Reading this file tells you what the AI is asked
to produce at every stage, which is also what `docs/REWORK.md` § 7 describes in words.

Indices rather than ids: a step is given a numbered list (facts of a passage, cards of a
topic) and answers by index. The model never invents a database id, and a mismatched
index is caught here instead of producing a card bound to the wrong fact.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class PlannedTopic(BaseModel):
    """One node the planner proposes. Shown to the owner before anything is generated."""

    title: str = Field(description="Short, specific: what this topic is about")
    scope: str = Field(
        description="One or two sentences: what belongs to this topic and what does not"
    )
    # Optional only for plans stored before Р69; the prompt always asks for it.
    description: str = Field(
        default="",
        description="One short sentence for the learner, shown under the title: what they "
                    "will understand or be able to do after this topic",
    )
    expected_facts: int = Field(
        description="How many separate facts this topic plausibly holds, from the text"
    )
    parent: str | None = Field(
        default=None,
        description="The title of this topic's parent in this same plan, or null for a root",
    )


class TopicPlan(BaseModel):
    """Step 2 — the tree of topics the material actually contains."""

    language: str = Field(description="Language of the material, as an ISO code: ru, en…")
    topics: list[PlannedTopic]
    dropped: str = Field(
        default="",
        description="What was deliberately left out of the plan, and why. Empty if nothing",
    )


class BlockRange(BaseModel):
    first: int = Field(description="Number of the first block, as marked in the source")
    last: int = Field(description="Number of the last block, included")


class OutlinedTopic(PlannedTopic):
    """A planned topic that also knows which part of the material it is about (Р90)."""

    blocks: list[BlockRange] = Field(
        description="Where in the source this topic's text is. Usually one range. Empty "
                    "for a topic that has subtopics"
    )


class Outline(BaseModel):
    """The contents of a material, shown before anything is generated (Р90)."""

    language: str = Field(description="Language of the material, as an ISO code: ru, en…")
    topics: list[OutlinedTopic]
    dropped: str = Field(
        default="",
        description="What was deliberately left out of the plan, and why. Empty if nothing",
    )


class SameThing(BaseModel):
    """Step 3/5 — the judge, asked only about the grey zone between the thresholds."""

    same: bool
    reason: str = Field(description="One sentence. What decided it")


class PassageDraft(BaseModel):
    heading: str = Field(description="A few words naming this passage")
    text: str = Field(
        description="The passage itself, verbatim from the source where possible. "
                    "Keep code blocks intact"
    )


class PassageSplit(BaseModel):
    """Step 4 — the topic's text as passages, one thought each: all of it, divided, not condensed."""

    passages: list[PassageDraft]
    dropped: str = Field(
        default="", description="Filler removed rather than split. Empty if nothing"
    )


class FactDraft(BaseModel):
    statement: str = Field(
        description="One complete, self-contained statement. No 'this', no 'as above'"
    )
    importance: Literal["core", "detail"] = Field(
        description="core: you cannot claim to know the topic without it. "
                    "detail: fills the topic in"
    )


class FactList(BaseModel):
    """Step 5 — the passage as atomic statements."""

    facts: list[FactDraft]


class CardDraft(BaseModel):
    fact_index: int = Field(description="0-based index of the fact this card asks about")
    question: str = Field(description="Markdown. One question, no hint at the answer")
    answer: str = Field(description="Markdown. Only what the question asks for")


class CardSet(BaseModel):
    """Step 6 — one or two atomic cards per fact."""

    cards: list[CardDraft]


class PointDraft(BaseModel):
    fact_index: int = Field(description="0-based index of the core fact this point covers")
    label: str = Field(
        description="The checklist line the owner grades themselves against. A few words"
    )


class SynthesisDraft(BaseModel):
    """Step 7 — the topic's synthesis card and the checklist it is graded by."""

    question: str = Field(description="Markdown. Asks the owner to tell the whole topic")
    answer: str = Field(description="Markdown. The model answer, structured by points")
    points: list[PointDraft]


class Verdict(BaseModel):
    card_index: int = Field(description="0-based index of the card being judged")
    ok: bool
    problems: list[str] = Field(
        default_factory=list,
        description="Empty when ok. Otherwise short labels: unsupported, ambiguous, "
                    "hint-in-question, not-atomic, duplicate",
    )
    fixed_question: str = Field(
        default="", description="A corrected question, or empty if it cannot be saved"
    )
    fixed_answer: str = Field(
        default="", description="A corrected answer, or empty if it cannot be saved"
    )


class CriticReport(BaseModel):
    """Step 8 — one verdict per card, with a fix where a fix is possible."""

    verdicts: list[Verdict]


class ListCardDraft(BaseModel):
    fact_indexes: list[int] = Field(
        description="0-based indexes of the facts that are the items of one list — "
                    "at least two")
    question: str = Field(
        description="Markdown. Asks for the whole list and says how many items it has")
    answer: str = Field(description="Markdown. The items as a list, one per fact")
    item_labels: list[str] = Field(
        description="One short label per fact in fact_indexes, same order: the item "
                    "as it appears in the answer")


class ListCards(BaseModel):
    """Step 7b (Р27) — uncarded detail facts that are items of one list, as one card
    per list. Facts that are not part of any list are simply left out."""

    cards: list[ListCardDraft] = Field(default_factory=list)


class DuplicateGroup(BaseModel):
    card_indexes: list[int] = Field(
        description="0-based indexes of two or more cards that test the same knowledge")
    keep_index: int = Field(
        description="The one card of the group to keep: the clearest, most self-contained")
    reason: str = Field(description="One short sentence: what they all test")


class DuplicateReport(BaseModel):
    """Step 8b — groups of cards across one material's topics that test the same thing.
    Empty when there are none, which is the usual answer."""

    groups: list[DuplicateGroup] = Field(default_factory=list)


class LinkVerdict(BaseModel):
    pair_index: int = Field(description="0-based index of the pair, as numbered below")
    relation: Literal["strong", "weak", "none"] = Field(
        description="strong: studying one keeps running into the other, and a question "
                    "that connects them is worth asking; weak: the same field, little "
                    "more; none: unrelated")
    reason: str = Field(description="One short sentence: what connects them, or why not")


class LinkReport(BaseModel):
    """Step 9 — the judge's verdict on each candidate pair of topics. One verdict per
    pair; the vector and the shared facts are the other two signals of the weight."""

    verdicts: list[LinkVerdict] = Field(default_factory=list)


class BridgeDraft(BaseModel):
    question: str = Field(
        description="Markdown. Can only be answered by knowing both topics: a contrast, "
                    "a choice between them, or how one uses the other")
    answer: str = Field(description="Markdown. Short; every claim backed by the facts given")


class BridgeCards(BaseModel):
    """Step 9 — one or two cards that connect two strongly related topics. Empty when the
    facts give nothing honest to connect, which is a valid answer."""

    cards: list[BridgeDraft] = Field(default_factory=list, max_length=2)
