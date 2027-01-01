"""Learning a material on request (Р90): its contents first, the rest only when asked.

Adding a material costs one request: :func:`outline_source` lays it out as topics and
subtopics and stores that on the source. Nothing else exists then — no rows in ``topics``,
so the catalogue, the map and the counters do not show what nobody has started.

Each subtopic (an *item* of the plan) is then made in two runs, each asked for by a tap:

- ``text`` — the item becomes a topic (with its parent above it) and gets its text. Only
  the part of the material the plan points at is sent, not the whole of it;
- ``cards`` — facts, cards, the critic, the synthesis card and lists, and the links to the
  other topics: the steps of :mod:`pipeline.steps`, for this one topic.

Like there, every step resumes from its own output, so asking twice costs nothing.
"""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import text as sql

from gitbook.knowledge import Topic

from . import prompts
from .schemas import Outline
from .steps import (
    Context,
    Run,
    _reuse_or_judge,
    bridge_edges,
    dedupe_cards,
    link_topics,
    split_topic,
    write_bridges,
    write_topic_cards,
)

PLAN, TEXT, CARDS = "plan", "text", "cards"
STAGES = (PLAN, TEXT, CARDS)

# A material is cut into numbered blocks so that the plan can say where a topic's text is
# by two numbers. Small enough that a topic drags in little of its neighbours, large enough
# that a book is a few hundred of them.
BLOCK_CHARS = 1000

# Room for the contents of a book and for the model's thinking before it.
OUTLINE_MAX_TOKENS = 64_000


def source_blocks(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` of each block. They cover the text whole and end at a blank line
    where there is one nearby, otherwise at a line end."""
    out: list[tuple[int, int]] = []
    start = at = 0
    for line in text.splitlines(keepends=True):
        at += len(line)
        size = at - start
        if size >= 2 * BLOCK_CHARS or (size >= BLOCK_CHARS and not line.strip()):
            out.append((start, at))
            start = at
    if text[start:].strip() or not out:
        out.append((start, len(text)))
    return out


def outline_source(ctx: Context, source) -> dict:
    """The material's contents, asked for once and kept in ``meta.plan``."""
    fresh = ctx.sources.get(ctx.user_id, source.id) or source
    stored = (fresh.meta or {}).get("plan")
    if stored:
        return stored
    blocks = source_blocks(source.text)
    numbered = "\n".join(f"[[{n}]]\n{source.text[a:b].rstrip()}"
                         for n, (a, b) in enumerate(blocks, 1))
    answer = ctx.llm.ask("outline", Outline, prompts.outline(source.title),
                         source=numbered, max_tokens=OUTLINE_MAX_TOKENS)
    plan = _tidy(answer, blocks)
    ctx.sources.merge_meta(ctx.user_id, source.id, {"plan": plan})
    return plan


def _tidy(answer: Outline, blocks: list[tuple[int, int]]) -> dict:
    """The stored plan: two levels whatever the model returned, and block numbers turned
    into places in the text, which stay right if the size of a block ever changes."""
    first: dict[str, int] = {}
    for i, t in enumerate(answer.topics):
        first.setdefault(t.title, i)

    def root(i: int) -> int | None:
        """The topmost topic above ``i``; ``None`` if it stands on its own."""
        seen, at = {i}, i
        while True:
            up = first.get(answer.topics[at].parent or "")
            if up is None or up in seen:
                return at if at != i else None
            seen.add(up)
            at = up

    topics = []
    for i, t in enumerate(answer.topics):
        spans = []
        for r in t.blocks:
            a, b = max(1, r.first), min(len(blocks), r.last)
            if a <= b:
                spans.append([blocks[a - 1][0], blocks[b - 1][1]])
        above = root(i)
        topics.append({
            "title": t.title, "scope": t.scope, "description": t.description,
            "expected_facts": t.expected_facts,
            "parent": None if above is None else answer.topics[above].title,
            "parent_key": None if above is None else str(above),
            "spans": spans,
        })
    return {"language": answer.language, "topics": topics, "dropped": answer.dropped}


def find_item(meta: dict | None, key: str | None) -> dict | None:
    """The plan's topic under this key, if it can be learnt: a heading cannot."""
    topics = ((meta or {}).get("plan") or {}).get("topics") or []
    if not key or not key.isdecimal() or int(key) >= len(topics):
        return None
    if any(t.get("parent_key") == key for t in topics):
        return None
    return topics[int(key)]


def item_text(source, item: dict) -> str:
    """The part of the material the item is about; all of it if the plan did not say."""
    parts = [source.text[a:b].strip() for a, b in item.get("spans") or []]
    return "\n\n".join(p for p in parts if p) or source.text


@contextmanager
def _one_at_a_time(ctx: Context):
    """Two items of one plan started together must not each create their common parent."""
    with ctx.engine.connect() as conn:
        conn.execute(sql("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                     {"k": f"item:{ctx.user_id}"})
        yield
        conn.rollback()


class _Planned:
    """A stored plan row with the attributes the topic steps read."""

    def __init__(self, row: dict) -> None:
        self.title, self.scope = row["title"], row["scope"]
        self.description = row["description"]


def ensure_topic(ctx: Context, source, key: str) -> Topic:
    """The item's topic, and its parent's above it: found among the owner's or created."""
    with _one_at_a_time(ctx):
        meta = ctx.sources.get(ctx.user_id, source.id).meta or {}
        plan, built = meta["plan"], dict(meta.get("built") or {})

        def topic_for(k: str, *, heading: bool) -> Topic:
            known = ctx.topics.get(ctx.user_id, built[k]) if k in built else None
            if known is not None:
                return known
            planned = _Planned(plan["topics"][int(k)])
            embedding = ctx.embed(f"{planned.title}. {planned.scope}")
            topic = _reuse_or_judge(ctx, planned, embedding, plan["language"], source.id,
                                    trust_title=heading)
            if planned.description and not topic.description:
                topic = ctx.topics.update(ctx.user_id, topic.id,
                                          {"description": planned.description}) or topic
            built[k] = topic.id
            ctx.sources.merge_meta(ctx.user_id, source.id, {"built": built})
            return topic

        topic = topic_for(key, heading=False)
        above = plan["topics"][int(key)].get("parent_key")
        if above is not None:
            parent = topic_for(above, heading=True)
            if parent.id != topic.id:
                ctx.graph.upsert_edge(ctx.user_id, from_topic_id=topic.id,
                                      to_topic_id=parent.id, kind="part_of", weight=1.0,
                                      signals={"source": "plan", "source_id": source.id})
        return topic


def run_stage(ctx: Context, source, stage: str, key: str | None = None) -> Run:
    """One run on request: the plan, one item's text, or one item's cards."""
    run = Run(ctx)
    plan = run.step("outline", {"source_id": source.id},
                    lambda: outline_source(ctx, source))
    if plan is None or stage == PLAN:
        return run

    source = ctx.sources.get(ctx.user_id, source.id) or source
    item = find_item(source.meta, key)
    if item is None:
        run.errors.append(f"{stage}: the plan has no topic {key!r} to learn")
        return run
    topic = run.step("item", {"item": f"{source.id}:{key}"},
                     lambda: ensure_topic(ctx, source, key))
    if topic is None:
        return run
    passages = run.step("split", {"topic_id": topic.id},
                        lambda: split_topic(ctx, topic, source, item_text(source, item)))
    if passages is None or stage == TEXT:
        return run
    if all(p.source_id != source.id for p in passages) \
            and ctx.cards.for_topic(ctx.user_id, topic.id, kind="atomic"):
        return run      # a topic the owner already has, with its cards

    write_topic_cards(run, topic, passages)

    for kind, call in (
        # Only this topic's own cards: what other topics teach may be half learnt already,
        # and step 5 has recognised the facts they share.
        ("dedupe", lambda: dedupe_cards(ctx, source, [topic], keep_studied=True)),
        ("link", lambda: link_topics(ctx, source, [topic])),
    ):
        if run.pending or run.errors:
            run.skip(kind)
        elif ctx.jobs.has_done(ctx.user_id, kind, "topic_id", topic.id):
            run.skip(kind)
        else:
            run.step(kind, {"topic_id": topic.id}, call)
    if run.pending or run.errors:
        return run

    for edge in bridge_edges(ctx, [topic]):
        other = edge.to_topic_id if edge.from_topic_id == topic.id else edge.from_topic_id
        # Nothing to connect with yet: its own cards, when asked for, will bring the bridge.
        if not ctx.facts.list_for_topic(ctx.user_id, other) \
                or ctx.jobs.has_done(ctx.user_id, "bridge", "edge_id", edge.id):
            run.skip("bridge")
            continue
        run.step("bridge", {"edge_id": edge.id}, lambda e=edge: write_bridges(ctx, e))
    return run
