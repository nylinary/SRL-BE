"""The pipeline itself: material in, atoms and a synthesis card out.

One function per step of `docs/REWORK.md` § 7. Two properties matter more than brevity
here, and both are deliberate:

**Resumability comes from the data, not from a bookmark.** Every step first asks whether
its output already exists — a topic that has passages has been split, a passage that has
facts has been read. So a run can stop anywhere (an unanswered handoff request, a crash,
a quota) and the same command picks it up. The ``jobs`` table records what happened; it
is a log, not the resume point. That way a corrupted or hand-edited log cannot cause
double work, and the state you can see in the database is the state that counts.

**A stop is not a failure.** Under the handoff provider a step raises ``AnswerPending``
instead of answering. :class:`Run` catches that per item and keeps going, so one pass
produces *every* request that is currently answerable rather than stopping at the first.
That is what makes a handoff run take five rounds instead of fifty.

Deduplication is two-tier throughout: the embedder decides the easy cases by cosine
distance, and the LLM judge is asked only about the grey band between the thresholds —
the expensive opinion is bought only where it changes the outcome.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sqlmodel import Session, select

from ai import (AnswerPending, LlmError, LlmProvider, cosine, get_embedder,
                get_llm)
from content import CardRepository, doc_to_markdown, doc_to_text, markdown_to_doc
from gitbook.graph import jaccard, link_weight, ordered, setting
from gitbook.knowledge import CardPoint, Fact, FactTopic, Passage, Topic, TopicEdge
from gitbook.knowledge_store import (
    SIMILARITY_REUSE,
    FactRepository,
    GraphRepository,
    JobRepository,
    PassageRepository,
    SourceRepository,
    TopicRepository,
)
from gitbook.models import Card, Review, make_engine

from . import prompts
from .schemas import (
    BridgeCards,
    CriticReport,
    CardSet,
    DuplicateReport,
    ListCards,
    LinkReport,
    FactList,
    PassageSplit,
    SameThing,
    SynthesisDraft,
    TopicPlan,
)

# Below this, two things are different and nothing is asked. Above it the judge is asked,
# closest candidate first. The embedder's job ends at "these are worth comparing".
#
# Measured, not guessed (docs/REWORK.md §§ 11a, 11b). Two findings set this floor low and
# ``SIMILARITY_REUSE`` out of practical reach:
#
# - on the owner's own facts the weakest true duplicate scored 0.68 and the strongest
#   deliberately-distinct pair 0.85, so the two populations overlap and no threshold
#   splits them;
# - five facts that differ only in the identifier they name (`__name__`, `__module__`,
#   `__qualname__` …) score 0.87 to 0.98 — an embedding of a sentence barely carries the
#   identifier, which here is the entire content. Half of them sat above the old 0.92 and
#   would have been merged without anyone being asked.
#
# So the only question is which way to err, and the judge is the cheap tier: asking about
# every fact of a card costs about $0.004 against $0.45 to extract them. A false merge
# loses knowledge with no trace; a false split costs a duplicate card the owner can see.
SIMILARITY_GREY = 0.65

# How many neighbours the judge may be shown, closest first, stopping at the first "yes".
# One is not enough: two statements about the same mechanism can out-score the real
# duplicate, and then a top-1 search asks about the wrong pair and keeps both.
JUDGE_CANDIDATES = 3


@dataclass
class Context:
    """Everything a step needs: who owns the data, what answers prompts, where it goes."""

    user_id: str
    llm: LlmProvider
    embedder: object
    engine: object
    sources: SourceRepository
    topics: TopicRepository
    passages: PassageRepository
    facts: FactRepository
    graph: GraphRepository
    jobs: JobRepository
    cards: CardRepository
    # Which embedder and transport produced what is in the database: the CLI reports it,
    # because a vector only means something next to vectors from the same model.
    settings: object = None

    def embed(self, text: str) -> list[float] | None:
        """One vector, or ``None`` if embeddings are unavailable.

        A missing embedder degrades reuse to exact-title matching rather than stopping
        the run: the pipeline's job is to produce cards, and dedup is an optimisation
        over doing that twice.
        """
        try:
            vectors = self.embedder.embed([text])
        except Exception:  # model not installed, download failed, out of memory
            return None
        return vectors[0] if vectors else None


def build_context(settings, user_id: str, *, engine=None) -> Context:
    engine = engine or make_engine(settings.database_url)
    return Context(
        user_id=user_id,
        llm=get_llm(settings),
        embedder=get_embedder(settings.embeddings_provider, settings.embeddings_model),
        engine=engine,
        sources=SourceRepository(engine),
        topics=TopicRepository(engine),
        passages=PassageRepository(engine),
        facts=FactRepository(engine),
        graph=GraphRepository(engine),
        jobs=JobRepository(engine),
        cards=CardRepository(engine),
        settings=settings,
    )


@dataclass
class Run:
    """One pass over the pipeline: what it produced, what it is waiting for."""

    ctx: Context
    pending: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # What the critic decided about the cards this pass: ok / fixed / archived.
    judged: dict[str, int] = field(default_factory=dict)

    def step(self, kind: str, payload: dict, call):
        """Run one step, turning its two expected outcomes into recorded state.

        Returns the step's result, or ``None`` when it is waiting for an answer or
        failed — callers treat ``None`` as "not yet" and move on to their siblings.
        """
        try:
            result = call()
        except AnswerPending as pending:
            self.pending.append(pending.request_path)
            self.ctx.jobs.record(self.ctx.user_id, kind=kind,
                                 status=JobRepository.WAITING, payload=payload)
            return None
        except LlmError as error:
            message = f"{kind}: {error}"
            self.errors.append(message)
            self.ctx.jobs.record(self.ctx.user_id, kind=kind,
                                 status=JobRepository.FAILED, payload=payload,
                                 error=str(error))
            return None
        self.done.append(kind)
        # Record a finished step once. A later pass calls the same step again and it
        # returns early from its own guard; logging that as another "done" would make
        # the run report grow with every re-run and say more work happened than did.
        key, value = next(iter(payload.items()))
        if not self.ctx.jobs.has_done(self.ctx.user_id, kind, key, value):
            self.ctx.jobs.record(self.ctx.user_id, kind=kind,
                                 status=JobRepository.DONE, payload=payload)
        return result

    def skip(self, kind: str) -> None:
        self.skipped.append(kind)

    @property
    def waiting(self) -> int:
        return len(self.pending)


# ------------------------------------------------------------------ step 1: ingest


def ingest_card(ctx: Context, card_id: str) -> object:
    """Step 1 — an existing card becomes a source. Idempotent per card.

    The card's answer is converted to Markdown rather than plain text on purpose: plain
    text collapses whitespace and would hand the model unreadable code (see
    :func:`content.doc_to_markdown`).
    """
    with Session(ctx.engine) as session:
        card = session.get(Card, card_id)
    if card is None or card.user_id != ctx.user_id:
        raise ValueError(f"card {card_id} not found for this owner")

    for existing in ctx.sources.list(ctx.user_id):
        if (existing.meta or {}).get("card_id") == card_id:
            return existing

    title = doc_to_text(card.question).strip() or "(без вопроса)"
    body = doc_to_markdown(card.answer).strip()
    if not body:
        raise ValueError(f"card {card_id} has no answer to split")
    return ctx.sources.create(
        ctx.user_id, kind="legacy_card", title=title, text=body,
        meta={"card_id": card_id, "theme": card.theme, "subtheme": card.subtheme},
    )


def ingest_text(ctx: Context, title: str, text: str, *, kind: str = "text") -> object:
    """Step 1 — pasted text or a file becomes a source."""
    if not text.strip():
        raise ValueError("nothing to ingest: the text is empty")
    return ctx.sources.create(ctx.user_id, kind=kind, title=title, text=text)


# -------------------------------------------------------------------- step 2: plan


def plan_topics(ctx: Context, source) -> TopicPlan:
    """Step 2 — the material's tree of topics. Asked once per source, then remembered.

    The plan is the one answer in the pipeline with no table of its own: its *effects*
    are topics and edges, which is not enough to reconstruct it. So it is parked on the
    source's ``meta``. Without that, every resume would re-ask the most expensive step
    in the pipeline and pay for it again.
    """
    # Re-read: the caller may hold the Source as it was before an earlier pass parked
    # the plan on it, and a stale object here would mean paying for the plan twice.
    fresh = ctx.sources.get(ctx.user_id, source.id) or source
    stored = (fresh.meta or {}).get("plan")
    if stored:
        return TopicPlan.model_validate(stored)
    plan = ctx.llm.ask("plan", TopicPlan, prompts.plan(source.title),
                       source=source.text)
    ctx.sources.merge_meta(ctx.user_id, source.id, {"plan": plan.model_dump()})
    return plan


# ------------------------------------------------------------------- step 3: reuse


def reuse_topics(ctx: Context, source, plan: TopicPlan) -> list[Topic]:
    """Step 3 — map the plan onto the owner's existing topics, creating what is new.

    Nesting is recorded as ``part_of`` edges rather than a parent column, because a
    topic may legitimately sit under more than one parent. Parents are resolved by the
    title the plan itself used, so a plan can nest topics it created in the same pass.
    """
    by_title: dict[str, Topic] = {}
    order = _in_parent_order(plan)

    for planned in order:
        embedding = ctx.embed(f"{planned.title}. {planned.scope}")
        topic = _reuse_or_judge(ctx, planned, embedding, plan.language, source.id)
        if planned.description and not topic.description:
            # A topic from before Р69: its own words stay, an empty place is filled.
            topic = ctx.topics.update(ctx.user_id, topic.id,
                                      {"description": planned.description}) or topic
        by_title[planned.title] = topic

    for planned in order:
        if not planned.parent:
            continue
        child, parent = by_title.get(planned.title), by_title.get(planned.parent)
        if child is None or parent is None or child.id == parent.id:
            continue
        ctx.graph.upsert_edge(ctx.user_id, from_topic_id=child.id,
                              to_topic_id=parent.id, kind="part_of", weight=1.0,
                              signals={"source": "plan", "source_id": source.id})
    return [by_title[p.title] for p in order]


def _in_parent_order(plan: TopicPlan):
    """Roots first, so a child never looks for a parent that does not exist yet."""
    titles = {t.title for t in plan.topics}
    roots = [t for t in plan.topics if not t.parent or t.parent not in titles]
    rest = [t for t in plan.topics if t not in roots]
    return roots + rest


def _reuse_or_judge(ctx: Context, planned, embedding, language: str,
                    source_id: str, *, trust_title: bool = True) -> Topic:
    """Reuse an existing topic, ask the judge about the grey band, or create a new one.

    ``trust_title=False`` asks the judge about a namesake too: two books can both have a
    "Basics", and the learner would be shown the other book's text (Р90)."""
    exact = ctx.topics.by_title(ctx.user_id, planned.title)
    if exact is not None and (trust_title or ctx.llm.ask(
            "judge", SameThing,
            prompts.judge_same_topic(planned.title, planned.scope,
                                     exact.title, exact.scope)).same):
        return exact

    if embedding is not None:
        near = ctx.topics.find_similar(ctx.user_id, embedding,
                                       limit=JUDGE_CANDIDATES,
                                       min_similarity=SIMILARITY_GREY)
        for candidate, score in near:
            if exact is not None and candidate.id == exact.id:
                continue    # asked about above
            if score >= SIMILARITY_REUSE and trust_title:
                return candidate
            verdict = ctx.llm.ask(
                "judge", SameThing,
                prompts.judge_same_topic(planned.title, planned.scope,
                                         candidate.title, candidate.scope),
            )
            if verdict.same:
                return candidate

    return ctx.topics.create(
        ctx.user_id, title=planned.title, scope=planned.scope,
        description=planned.description, language=language, embedding=embedding, source_id=source_id,
        depth_status="open",
    )


# ------------------------------------------------------------------- step 4: split


def split_topic(ctx: Context, topic: Topic, source,
                text: str | None = None) -> list[Passage]:
    """Step 4 — the topic's text as passages. Skips a topic that already has them.

    ``text`` is the part of the material to read; the whole of it unless given."""
    existing = ctx.passages.list_for_topic(ctx.user_id, topic.id)
    if existing:
        return existing
    instruction = prompts.split(topic.title, topic.scope)
    material = text or source.text
    answer = ctx.llm.ask("split", PassageSplit, instruction, source=material)
    if any(_dangling(d.text) for d in answer.passages):
        # A passage that stops on "There are three ways:" announces what it does not
        # hold — the reader sees a heading, one line and nothing after it. Asked once
        # more with the problem named; under handoff this is one more round.
        headings = [d.heading for d in answer.passages if _dangling(d.text)]
        answer = ctx.llm.ask("split", PassageSplit,
                             instruction + prompts.split_dangling(headings),
                             source=material)
    rows = []
    for index, draft in enumerate(_join_dangling(answer.passages)):
        body = draft.text.strip()
        if not body:
            continue
        rows.append(ctx.passages.create(
            ctx.user_id, topic_id=topic.id, text=body, source_id=source.id,
            source_span={"heading": draft.heading}, position=float(index),
        ))
    return rows


def _dangling(text: str) -> bool:
    """Whether a passage ends on a line that announces more ("три способа:")."""
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return bool(lines) and lines[-1].rstrip().endswith(":")


def _join_dangling(drafts: list) -> list:
    """A passage that still ends on an announcement takes the next one into itself.

    The second answer can repeat the mistake; joining keeps what the announcement was
    about on the same screen rather than one heading later. The last passage has nothing
    to join and is kept as it is."""
    out: list = []
    for draft in drafts:
        if out and _dangling(out[-1].text):
            prev = out[-1]
            out[-1] = prev.model_copy(update={"text": f"{prev.text.rstrip()}\n\n{draft.text.strip()}"})
        else:
            out.append(draft)
    return out


# ------------------------------------------------------------------- step 5: facts


def extract_facts(ctx: Context, topic: Topic, passage: Passage) -> list[Fact]:
    """Step 5 — the passage's atomic statements, deduplicated against what is known.

    Guarded two ways, because either guard alone has a blind spot. Facts rows prove the
    passage was read — unless **every** statement in it turned out to be a duplicate of
    a fact owned by an earlier passage, in which case this passage owns no rows at all
    and would be re-read on every later pass, paid for every time. The log covers that
    case; the rows cover a log that was never written or has been cleared.
    """
    existing = ctx.facts.list_for_passage(ctx.user_id, passage.id)
    if existing:
        return existing
    if ctx.jobs.has_done(ctx.user_id, "facts", "passage_id", passage.id):
        # Read before, and everything in it was already known: the topic's facts are
        # the result, this passage simply contributed nothing new.
        return ctx.facts.list_for_topic(ctx.user_id, topic.id)

    heading = (passage.source_span or {}).get("heading", "")
    answer = ctx.llm.ask("facts", FactList, prompts.facts(topic.title, heading),
                         source=passage.text)

    drafts = [(d.statement.strip(), d.importance) for d in answer.facts
              if d.statement.strip()]
    vectors = {statement: ctx.embed(statement) for statement, _ in drafts}

    # Decide every statement's fate before a single row is written, and ask every judge
    # question the passage needs in one round.
    #
    # Both halves were learned from runs. Asking as we write spends one round per
    # statement under a transport that cannot answer inline (the handoff provider), and
    # — far worse — commits the statements settled so far while the step reports itself
    # as waiting: the next pass sees rows for this passage, returns from its own guard,
    # and the rest are lost. A read-only pass over the stored facts is not enough either,
    # because a statement can duplicate one earlier in this same batch, which no stored
    # fact knows about yet; that is why the plan carries in-batch candidates too.
    plan = _plan_facts(ctx, drafts, vectors)

    rows: list[Fact] = []
    created: dict[int, Fact] = {}
    for index, (statement, importance) in enumerate(drafts):
        known, sibling = plan[index]
        if known is not None:
            # Known elsewhere: it gains this topic rather than being copied, and that
            # shared membership is the overlap the topic graph is later built from.
            ctx.facts.attach_topics(known.id, [topic.id])
            rows.append(known)
        elif sibling is not None:
            rows.append(created[sibling])
        else:
            fact = ctx.facts.create(
                ctx.user_id, statement=statement, topic_ids=[topic.id],
                passage_id=passage.id, embedding=vectors[statement],
                importance=importance,
            )
            created[index] = fact
            rows.append(fact)
    return rows


def _plan_facts(ctx: Context, drafts: list[tuple[str, str]],
                vectors: dict[str, list[float] | None],
                ) -> list[tuple[Fact | None, int | None]]:
    """For each statement: the stored fact it restates, the earlier draft it restates,
    or neither. Writes nothing; raises :class:`AnswerPending` if any answer is missing.

    A statement whose own question is still unanswered is assumed to be new while the
    later ones are planned. That can ask a question that turns out unnecessary — a tenth
    of a cent, cached — but it never skips one, and the step raises before writing either
    way, so no half-decided passage reaches the database.
    """
    decisions: list[tuple[Fact | None, int | None]] = []
    deferred: AnswerPending | None = None

    for index, (statement, _) in enumerate(drafts):
        known: Fact | None = None
        sibling: int | None = None
        try:
            for score, candidate in _candidates(ctx, index, drafts, vectors, decisions):
                other = candidate.statement if isinstance(candidate, Fact) \
                    else drafts[candidate][0]
                same = score >= SIMILARITY_REUSE or ctx.llm.ask(
                    "judge", SameThing,
                    prompts.judge_same_fact(statement, other)).same
                if same:
                    if isinstance(candidate, Fact):
                        known = candidate
                    else:
                        sibling = candidate
                    break
        except AnswerPending as pending:
            deferred = deferred or pending
        decisions.append((known, sibling))

    if deferred is not None:
        raise deferred
    return decisions


def _candidates(ctx: Context, index: int, drafts: list[tuple[str, str]],
                vectors: dict[str, list[float] | None],
                decisions: list[tuple[Fact | None, int | None]],
                ) -> list[tuple[float, Fact | int]]:
    """The nearest things this statement might be a restatement of, closest first.

    Stored facts and the drafts already planned into their own fact, together: an
    earlier draft of the same passage is as real a duplicate as a row in the table, and
    ranking them apart would hide the closer one behind the farther.
    """
    statement = drafts[index][0]
    embedding = vectors[statement]
    if embedding is None:
        return []

    found: list[tuple[float, Fact | int]] = [
        (score, fact) for fact, score in ctx.facts.find_similar(
            ctx.user_id, embedding, limit=JUDGE_CANDIDATES,
            min_similarity=SIMILARITY_GREY)
    ]
    for earlier in range(index):
        if decisions[earlier] != (None, None):
            continue  # that draft is not a fact of its own: its own candidate stands in
        other = vectors[drafts[earlier][0]]
        if other is None:
            continue
        score = cosine(embedding, other)
        if score >= SIMILARITY_GREY:
            found.append((score, earlier))

    found.sort(key=lambda row: -row[0])
    return found[:JUDGE_CANDIDATES]


# ------------------------------------------------------------------- step 6: cards


def write_cards(ctx: Context, topic: Topic, passage: Passage,
                facts: list[Fact]) -> list[Card]:
    """Step 6 — one or two atomic cards per fact. Skips facts that already have one.

    Returns **every** live card of these facts, not only the new ones: the critic runs
    after this step, and a run that stopped between the two would otherwise leave those
    cards unjudged for good.

    Two things count as "already attempted", and both were found by the first real run,
    each of which otherwise re-asked this step on every pass — paid for every time on a
    real API:

    - a fact whose only card the critic **archived**. Otherwise the two steps loop: this
      one sees a fact with no live card and writes one, the critic archives it again, and
      the next pass asks once more. The journal's rule is one regeneration, which the
      critic's own correction already is;
    - a fact the step **declined to card at all**. The prompt says so explicitly — a
      fact that cannot make a card satisfying the atomicity rules should be skipped
      rather than turned into a bad card — so a skip leaves no row behind, and the log
      is the only place it is written down.

    Either way the fact ends up without a card, which the run report shows instead of
    the pipeline retrying it forever.
    """
    all_cards = ctx.cards.for_facts(ctx.user_id, [f.id for f in facts])
    existing = [c for c in all_cards if not c.archived]
    attempted = {c.fact_id for c in all_cards}
    missing = [f for f in facts if f.id not in attempted]
    if not missing:
        return existing
    if ctx.jobs.has_done(ctx.user_id, "cards", "passage_id", passage.id):
        return existing

    heading = (passage.source_span or {}).get("heading", "")
    numbered = _numbered([f.statement for f in missing])
    answer = ctx.llm.ask("cards", CardSet, prompts.cards(topic.title, heading),
                         source=f"{passage.text}\n\n### Facts\n{numbered}")

    created = list(existing)
    for draft in answer.cards:
        if not 0 <= draft.fact_index < len(missing):
            continue  # an index the model invented: the fact it meant is unknowable
        fact = missing[draft.fact_index]
        created.append(ctx.cards.create(ctx.user_id, {
            "question": markdown_to_doc(draft.question),
            "answer": markdown_to_doc(draft.answer),
            "kind": "atomic",
            "topic_id": topic.id,
            "fact_id": fact.id,
            "theme": topic.title,
            "position": passage.position,
        }))
    return created


# --------------------------------------------------------------- step 7: synthesis


def write_synthesis(ctx: Context, topic: Topic) -> Card | None:
    """Step 7 — the topic's synthesis card, plus a checklist point per core fact."""
    if ctx.cards.for_topic(ctx.user_id, topic.id, kind="synthesis"):
        return None
    core = [f for f in ctx.facts.list_for_topic(ctx.user_id, topic.id)
            if f.importance == "core"]
    if not core:
        return None

    answer = ctx.llm.ask(
        "synthesis", SynthesisDraft, prompts.synthesis(topic.title, topic.scope),
        source=f"{topic.title}\n\n### Core facts\n{_numbered([f.statement for f in core])}",
    )
    card = ctx.cards.create(ctx.user_id, {
        "question": markdown_to_doc(answer.question),
        "answer": markdown_to_doc(answer.answer),
        "kind": "synthesis",
        "topic_id": topic.id,
        "theme": topic.title,
    })

    with Session(ctx.engine) as session:
        for index, point in enumerate(answer.points):
            if not 0 <= point.fact_index < len(core):
                continue
            session.add(CardPoint(
                id=uuid.uuid4().hex, card_id=card.id,
                fact_id=core[point.fact_index].id, label=point.label.strip(),
                position=float(index),
            ))
        session.commit()
    return card


# ------------------------------------------------------------------ step 8: critic


def criticise(ctx: Context, topic: Topic, passage: Passage,
              cards: list[Card]) -> dict[str, int]:
    """Step 8 — judge the passage's cards; fix what wording can fix, archive the rest.

    The journal's rule is "a bad card is regenerated once, then dropped". The critic
    returns the correction in the same answer, so that one regeneration costs one call
    instead of two; a card the critic cannot save is archived rather than deleted,
    because an archived card still carries whatever history it has.
    """
    if not cards:
        return {"ok": 0, "fixed": 0, "archived": 0}

    numbered = "\n\n".join(
        f"[{i}] Q: {doc_to_markdown(c.question)}\n    A: {doc_to_markdown(c.answer)}"
        for i, c in enumerate(cards)
    )
    report = ctx.llm.ask("critic", CriticReport, prompts.critic(topic.title),
                         source=f"{passage.text}\n\n### Cards\n{numbered}")

    counts = {"ok": 0, "fixed": 0, "archived": 0}
    for verdict in report.verdicts:
        if not 0 <= verdict.card_index < len(cards):
            continue
        card = cards[verdict.card_index]
        if verdict.ok:
            counts["ok"] += 1
        elif verdict.fixed_question.strip() and verdict.fixed_answer.strip():
            ctx.cards.update(ctx.user_id, card.id, {
                "question": markdown_to_doc(verdict.fixed_question),
                "answer": markdown_to_doc(verdict.fixed_answer),
            })
            counts["fixed"] += 1
        else:
            ctx.cards.archive(ctx.user_id, card.id)
            counts["archived"] += 1
    return counts


# ----------------------------------------------------------- step 7b: lists (Р27)


def write_list_cards(ctx: Context, topic: Topic) -> list[Card]:
    """Step 7b — detail facts that are items of one list become one enumeration card.

    Step 6 may decline to card a fact, and does so on purpose for list items: "what does
    ``wraps`` do with ``__qualname__``?" has the same answer as four neighbours, so it is
    not an atom (REWORK.md Р27). Those facts used to fall through every crack — no atom,
    not a checklist point (those are core facts). Here the topic's uncarded detail facts
    are shown together and each list among them becomes one card, ``kind='list'``.

    The items are recorded as ``card_points`` of the list card, one per fact — the same
    "a line bound to a fact" a checklist point is — so the topic page can say which
    facts a list card teaches. The card itself is graded 1–4 like an atom.

    Only facts with **no card at all** are candidates: a fact whose atom the critic
    archived was carded and judged, and it is not a list item for that.
    """
    if ctx.cards.for_topic(ctx.user_id, topic.id, kind="list"):
        return []
    detail = [f for f in ctx.facts.list_for_topic(ctx.user_id, topic.id)
              if f.importance == "detail"]
    carded = {c.fact_id for c in ctx.cards.for_facts(ctx.user_id, [f.id for f in detail])}
    loose = [f for f in detail if f.id not in carded]
    if len(loose) < 2:
        return []

    passages = ctx.passages.list_for_topic(ctx.user_id, topic.id)
    context = "\n\n".join(p.text for p in passages)
    # The rest of the topic's facts that have cards: a list is often a remainder of a
    # longer one whose other items are atoms, and the question must say so to stay true.
    taught = [f.statement for f in ctx.facts.list_for_topic(ctx.user_id, topic.id)
              if f.id not in {x.id for x in loose}
              and ctx.cards.for_facts(ctx.user_id, [f.id])]
    answer = ctx.llm.ask(
        "lists", ListCards, prompts.lists(topic.title),
        source=f"### Facts\n{_numbered([f.statement for f in loose])}"
               f"\n\n### Facts that already have cards\n"
               + ("\n".join(f"- {s}" for s in taught) or "(none)")
               + f"\n\n### Source text\n{context}")

    used: set[int] = set()
    made: list[Card] = []
    end = max((p.position for p in passages), default=0.0) + 1.0
    for draft in answer.cards:
        items = [i for i in dict.fromkeys(draft.fact_indexes)
                 if 0 <= i < len(loose) and i not in used]
        if len(items) < 2:
            continue  # one item is not a list; an invented index is not a fact
        used.update(items)
        card = ctx.cards.create(ctx.user_id, {
            "question": markdown_to_doc(draft.question),
            "answer": markdown_to_doc(draft.answer),
            "kind": "list",
            "topic_id": topic.id,
            "theme": topic.title,
            "position": end,     # after the topic's atoms in teaching order
        })
        labels = list(draft.item_labels)
        with Session(ctx.engine) as session:
            for n, index in enumerate(items):
                label = labels[draft.fact_indexes.index(index)] \
                    if draft.fact_indexes.index(index) < len(labels) else loose[index].statement
                session.add(CardPoint(id=uuid.uuid4().hex, card_id=card.id,
                                      fact_id=loose[index].id, label=label.strip(),
                                      position=float(n)))
            session.commit()
        made.append(card)
    return made


# ----------------------------------------------------------- step 8b: dedupe (Р23)


def dedupe_cards(ctx: Context, source, topics: list[Topic], *,
                 keep_studied: bool = False) -> dict[str, int]:
    """Step 8b — archive cards that test what another card of the same material tests.

    The critic sees the cards of **one passage**, so a duplicate across passages or topics
    is invisible to it: on the owner's material "in what form is the class applied as a
    decorator — ``@atomic()``" passed in two topics (REWORK.md § 11b). This step shows the
    judge every live atom of the source at once.

    The scope is the source, not a topic, because that example crossed topics. A
    duplicate across two sources is left alone: fact-level deduplication (step 5) is
    what catches those, and it already did on the owner's material.

    The dropped card is archived, never deleted. When it was the **only** live atom of
    its fact, that fact is merged into the kept card's fact (:func:`_merge_fact`), so the
    checklist point standing for it does not end up with no atom to probe (Р24) — and
    the point keeps its id and its grades (the open question of Р30).

    ``keep_studied``: a card that has already been answered is never archived. On request
    (Р90) the learner may start before this step runs.
    """
    cards = [c for topic in topics
             for c in ctx.cards.for_topic(ctx.user_id, topic.id, kind="atomic")
             if not c.archived]
    cards = list({c.id: c for c in cards}.values())
    if len(cards) < 2:
        return {"groups": 0, "archived": 0, "merged_facts": 0}

    titles = {t.id: t.title for t in topics}
    lines, current = [], None
    for i, card in enumerate(cards):
        if card.topic_id != current:
            current = card.topic_id
            lines.append(f"\n### {titles.get(current, '')}")
        lines.append(f"[{i}] Q: {doc_to_markdown(card.question)}\n"
                     f"    A: {doc_to_markdown(card.answer)}")
    report = ctx.llm.ask("dedupe", DuplicateReport, prompts.dedupe(source.title),
                         source="\n".join(lines).strip())

    studied: set[str] = set()
    if keep_studied:
        with Session(ctx.engine) as session:
            studied = set(session.exec(select(Review.question_id).where(
                Review.user_id == ctx.user_id,
                Review.question_id.in_([c.id for c in cards]))).all())

    counts = {"groups": 0, "archived": 0, "merged_facts": 0}
    dropped: set[int] = set()
    for group in report.groups:
        indexes = [i for i in dict.fromkeys(group.card_indexes)
                   if 0 <= i < len(cards) and i not in dropped]
        if group.keep_index not in indexes or len(indexes) < 2:
            continue  # an index the model invented, or a group already taken apart
        keep = cards[group.keep_index]
        counts["groups"] += 1
        for i in indexes:
            if i == group.keep_index:
                continue
            drop = cards[i]
            if drop.id in studied:
                continue
            ctx.cards.archive(ctx.user_id, drop.id)
            dropped.add(i)
            counts["archived"] += 1
            if drop.fact_id and keep.fact_id and drop.fact_id != keep.fact_id \
                    and _merge_fact(ctx, drop.fact_id, keep.fact_id):
                counts["merged_facts"] += 1
    return counts


def _merge_fact(ctx: Context, gone: str, into: str) -> bool:
    """Fold a fact whose last live card was archived as a duplicate into the kept one.

    Only when ``gone`` has no other live atom — otherwise it is still taught and stays.
    The kept fact joins every topic of the old one, checklist points are re-pointed (same
    point ids, so their grade history survives), and the old fact leaves its topics and
    loses its vector: it remains as the provenance of its archived card, but is no longer
    a candidate any later deduplication could attach new material to.
    """
    if any(not c.archived for c in ctx.cards.for_facts(ctx.user_id, [gone])):
        return False
    ctx.facts.attach_topics(into, ctx.facts.topic_ids_of(gone))
    with Session(ctx.engine) as session:
        for point in session.exec(select(CardPoint).where(CardPoint.fact_id == gone)).all():
            point.fact_id = into
            session.add(point)
        for row in session.exec(select(FactTopic).where(FactTopic.fact_id == gone)).all():
            session.delete(row)
        fact = session.get(Fact, gone)
        if fact is not None:
            fact.embedding = None
            session.add(fact)
        session.commit()
    return True


# ------------------------------------------------------------------- step 9: link


# How many facts of a topic the judge sees next to its title and scope: enough to tell
# what the topic is about, few enough that fifteen pairs still make a short prompt.
LINK_FACTS_SHOWN = 6


def link_topics(ctx: Context, source, topics: list[Topic]) -> dict[str, int]:
    """Step 9 — ``related`` edges between this material's topics and every other topic.

    Candidates come from the two cheap signals: topics sharing a fact, and the nearest
    ``LINK_CANDIDATES`` topics by vector above ``LINK_MIN_COSINE``. The LLM judges all
    candidate pairs in **one** call, and the weight is the three signals together
    (``gitbook/graph.py`` has the formula; § 6.3, Р42). Every judged pair is stored,
    weak ones too, with its signals: the map filters by weight, and a weight nobody can
    trace is a weight nobody can tune.

    A pair already joined by ``part_of`` is not a candidate: a subtopic is related to
    its parent by construction, and its synthesis card already ties them together.
    Re-running is idempotent — the edge is upserted, and a topic reused by a later
    material is judged again with the facts it has gained.
    """
    s = ctx.settings
    candidates = setting(s, "link_candidates")
    min_cosine = setting(s, "link_min_cosine")
    bridge_at = setting(s, "bridge_min_weight")
    everyone = {t.id: t for t in ctx.topics.list(ctx.user_id)}
    with Session(ctx.engine) as session:
        rows = session.exec(
            select(FactTopic.topic_id, Fact.id, Fact.statement, Fact.importance,
                   Fact.created_at)
            .join(Fact, Fact.id == FactTopic.fact_id)
            .where(Fact.user_id == ctx.user_id)).all()
        nested = {ordered(a, b) for a, b in session.exec(
            select(TopicEdge.from_topic_id, TopicEdge.to_topic_id).where(
                TopicEdge.user_id == ctx.user_id, TopicEdge.kind == "part_of")).all()}
    facts_of: dict[str, set[str]] = {}
    shown: dict[str, list[tuple]] = {}
    for topic_id, fact_id, statement, importance, created in rows:
        facts_of.setdefault(topic_id, set()).add(fact_id)
        shown.setdefault(topic_id, []).append((importance != "core", created, statement))

    pairs: set[tuple[str, str]] = set()
    for topic in topics:
        for other in ctx.graph.shared_fact_counts(ctx.user_id, topic.id):
            pairs.add(ordered(topic.id, other))
        embedding = everyone[topic.id].embedding if topic.id in everyone else None
        if embedding is None:
            continue
        for other, _ in ctx.topics.find_similar(
                ctx.user_id, list(embedding), limit=candidates + 1,
                min_similarity=min_cosine):
            if other.id != topic.id:
                pairs.add(ordered(topic.id, other.id))
    pairs = sorted(p for p in pairs - nested if p[0] in everyone and p[1] in everyone)
    counts = {"pairs": len(pairs), "strong": 0, "weak": 0, "bridge_weight": 0}
    if not pairs:
        return counts

    def vector(topic_id):
        v = everyone[topic_id].embedding
        return None if v is None else list(v)

    involved = sorted({t for p in pairs for t in p},
                      key=lambda t: (everyone[t].position, everyone[t].title, t))
    label = {t: f"T{n}" for n, t in enumerate(involved)}
    lines = ["### Topics"]
    for t in involved:
        topic = everyone[t]
        facts = [x[2] for x in sorted(shown.get(t, []))[:LINK_FACTS_SHOWN]]
        lines.append(f"\n{label[t]}: {topic.title}\n  scope: {topic.scope}")
        lines.extend(f"  - {f}" for f in facts)
    lines.append("\n### Pairs")
    lines.extend(f"[{i}] {label[a]} — {label[b]}" for i, (a, b) in enumerate(pairs))
    report = ctx.llm.ask("link", LinkReport, prompts.link(source.title),
                         source="\n".join(lines))
    verdicts = {v.pair_index: v for v in report.verdicts if 0 <= v.pair_index < len(pairs)}

    for i, (a, b) in enumerate(pairs):
        va, vb = vector(a), vector(b)
        cos = round(cosine(va, vb), 4) if va is not None and vb is not None else 0.0
        shared_n = len(facts_of.get(a, set()) & facts_of.get(b, set()))
        shared = round(jaccard(facts_of.get(a, set()), facts_of.get(b, set())), 4)
        verdict = verdicts.get(i)
        relation = verdict.relation if verdict else "none"
        weight = link_weight(shared=shared, cosine=cos, verdict=relation, settings=s)
        ctx.graph.upsert_edge(ctx.user_id, from_topic_id=a, to_topic_id=b,
                              kind="related", weight=weight, signals={
            "shared": shared, "shared_facts": shared_n, "cosine": cos,
            "llm": relation, "reason": verdict.reason if verdict else "no verdict",
            "weights": [setting(s, "link_weight_shared"),
                        setting(s, "link_weight_embedding"), setting(s, "link_weight_llm")],
        })
        if relation in counts:
            counts[relation] += 1
        if weight >= bridge_at:
            counts["bridge_weight"] += 1
    return counts


def bridge_edges(ctx: Context, topics: list[Topic]) -> list[TopicEdge]:
    """Strong ``related`` edges touching these topics — the ones that earn bridges."""
    seen: dict[str, TopicEdge] = {}
    for topic in topics:
        for edge in ctx.graph.edges_of(ctx.user_id, topic.id, kind="related",
                                       min_weight=setting(ctx.settings,
                                                          "bridge_min_weight")):
            seen[edge.id] = edge
    return sorted(seen.values(), key=lambda e: (-e.weight, e.id))


def write_bridges(ctx: Context, edge: TopicEdge) -> list[Card]:
    """Step 9 — one or two cards that need both topics of a strong edge (§ 6.3).

    ``kind='bridge'``, bound to the edge, homed in its ``from`` topic. They are created
    **locked** (``unlocked_at`` null, Р38) and open once both topics are started
    (``gitbook/graph.py``). Declining is a valid answer; the log is the guard then.
    """
    with Session(ctx.engine) as session:
        if session.exec(select(Card.id).where(Card.user_id == ctx.user_id,
                                              Card.edge_id == edge.id)).first():
            return []
    a = ctx.topics.get(ctx.user_id, edge.from_topic_id)
    b = ctx.topics.get(ctx.user_id, edge.to_topic_id)
    if a is None or b is None:
        return []

    def block(topic: Topic) -> str:
        facts = sorted(ctx.facts.list_for_topic(ctx.user_id, topic.id),
                       key=lambda f: (f.importance != "core", f.created_at))
        return (f"## {topic.title}\nscope: {topic.scope}\n"
                + "\n".join(f"- {f.statement}" for f in facts))

    reason = (edge.signals or {}).get("reason", "")
    answer = ctx.llm.ask(
        "bridge", BridgeCards, prompts.bridge(a.title, b.title),
        source=f"{block(a)}\n\n{block(b)}\n\n### Why they are linked\n{reason}")
    made: list[Card] = []
    for draft in answer.cards[:2]:
        made.append(ctx.cards.create(ctx.user_id, {
            "question": markdown_to_doc(draft.question),
            "answer": markdown_to_doc(draft.answer),
            "kind": "bridge",
            "edge_id": edge.id,
            "topic_id": a.id,
            "theme": f"{a.title} ↔ {b.title}",
        }))
    return made


def _numbered(items: list[str]) -> str:
    return "\n".join(f"[{i}] {text}" for i, text in enumerate(items))


# ------------------------------------------------------------------------- the run


def write_topic_cards(run: Run, topic: Topic, passages: list[Passage]) -> None:
    """Steps 5–8 and 7b for one topic whose text is ready."""
    ctx = run.ctx
    waiting_on_a_passage = False
    cards_pending = False    # step 7b must not mistake a fact awaiting its card
    for passage in passages:
        facts = run.step("facts", {"passage_id": passage.id},
                         lambda t=topic, p=passage: extract_facts(ctx, t, p))
        if facts is None:
            waiting_on_a_passage = True
            continue
        cards = run.step("cards", {"passage_id": passage.id},
                         lambda t=topic, p=passage, f=facts:
                             write_cards(ctx, t, p, f))
        if cards is None:
            cards_pending = True
            continue
        # The critic edits cards instead of creating rows, so the log is what says
        # it already ran for this passage (JobRepository.has_done explains why).
        if not cards:
            run.skip("critic")
        elif ctx.jobs.has_done(ctx.user_id, "critic", "passage_id", passage.id):
            run.skip("critic")
        else:
            verdicts = run.step("critic", {"passage_id": passage.id},
                                lambda t=topic, p=passage, c=cards:
                                    criticise(ctx, t, p, c))
            for verdict, count in (verdicts or {}).items():
                run.judged[verdict] = run.judged.get(verdict, 0) + count

    # Only once the topic has core facts: otherwise the step would do nothing and
    # still be logged as done, which makes the run log lie about what happened.
    #
    # And only once **every** passage of the topic has its facts. The checklist is
    # built from the topic's core facts in one shot, and ``write_synthesis`` returns
    # early for good once the card exists — so a card written while a passage was
    # still waiting for an answer would be missing those points permanently, with
    # nothing to say so. That is invisible on a real API, where a pass resolves
    # everything at once, and certain under the handoff provider.
    has_core = any(f.importance == "core"
                   for f in ctx.facts.list_for_topic(ctx.user_id, topic.id))
    if has_core and not waiting_on_a_passage:
        run.step("synthesis", {"topic_id": topic.id},
                 lambda t=topic: write_synthesis(ctx, t))
    else:
        run.skip("synthesis")

    # Step 7b sees the topic's uncarded detail facts together, so — like the
    # synthesis — it waits for every passage, and runs once: declining to make a
    # list leaves no row, so the log is its guard.
    # It also waits for every passage's cards: a fact whose card is still being
    # written would look "uncarded" and be folded into a list by mistake.
    if waiting_on_a_passage or cards_pending \
            or ctx.jobs.has_done(ctx.user_id, "lists", "topic_id", topic.id):
        run.skip("lists")
    else:
        run.step("lists", {"topic_id": topic.id},
                 lambda t=topic: write_list_cards(ctx, t))


def run_source(ctx: Context, source) -> Run:
    """Steps 2–9 over one source, as far as the answers available allow.

    Every stop is recorded and the pass continues with the next sibling, so one
    invocation produces every request that is currently answerable. Run it again after
    answering them.
    """
    run = Run(ctx)

    plan = run.step("plan", {"source_id": source.id},
                    lambda: plan_topics(ctx, source))
    if plan is None:
        return run

    topics = run.step("reuse", {"source_id": source.id},
                      lambda: reuse_topics(ctx, source, plan))
    if topics is None:
        return run

    for topic in topics:
        passages = run.step("split", {"topic_id": topic.id},
                            lambda t=topic: split_topic(ctx, t, source))
        if passages is None:
            continue
        write_topic_cards(run, topic, passages)

    # Step 8b compares every card of the material, so it runs once, and only when the
    # whole material is done: a card still waiting to be written could be the very
    # duplicate it is looking for. Its output is archivals, so the log is its guard.
    if run.pending or run.errors:
        run.skip("dedupe")
    elif ctx.jobs.has_done(ctx.user_id, "dedupe", "source_id", source.id):
        run.skip("dedupe")
    else:
        run.step("dedupe", {"source_id": source.id},
                 lambda: dedupe_cards(ctx, source, topics))

    # Step 9 links the finished material into the graph: after dedupe, whose fact merges
    # change the shared-facts signal. Edges are upserted, so the log is its guard.
    if run.pending or run.errors:
        run.skip("link")
        return run
    if ctx.jobs.has_done(ctx.user_id, "link", "source_id", source.id):
        run.skip("link")
    elif run.step("link", {"source_id": source.id},
                  lambda: link_topics(ctx, source, topics)) is None:
        return run

    # Bridges, one step per strong edge — each its own request, so one unanswered
    # bridge does not hold the others back.
    for edge in bridge_edges(ctx, topics):
        if ctx.jobs.has_done(ctx.user_id, "bridge", "edge_id", edge.id):
            run.skip("bridge")
            continue
        run.step("bridge", {"edge_id": edge.id}, lambda e=edge: write_bridges(ctx, e))
    return run
