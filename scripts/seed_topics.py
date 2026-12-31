"""Add ready-made topics with cards to one account, without the LLM pipeline (dev data).

    python scripts/seed_topics.py <email> scripts/demo_topics.json
    python scripts/seed_topics.py <email> scripts/demo_topics.json --fix-passages
    python scripts/seed_topics.py <email> - --replace scripts/legacy_topics.json [--dry-run] < topics.json

The JSON holds ``topics`` (a tree: title, cards as [question, answer] in Markdown,
children) and ``renames`` ({old title: new title} for the account's existing topics).
A top-level node with ``"parent": "<existing topic title>"`` adds its ``children`` under
that topic of the account (and its source) instead of creating a new root; a child whose
title the account already has is skipped.
A root whose title the account already has gets its children added under it.
A node should carry ``description``: one short sentence under the title (Р69).
A node may carry ``text``: the topic's intro (its passage) verbatim; without it the
passage is the cards joined together. ``-`` instead of a file reads the JSON from stdin,
so data that must not sit in this public repo can be piped in.

``--replace OLD.json`` first removes the topics an earlier seed made from ``OLD.json``
(roots with their subtree; for a ``parent`` node only its children), together with their
facts, cards and the cards' progress rows. Review history stays: it is FSRS training
data and points at nothing. ``--dry-run`` prints what would be removed and added.

Each root becomes a source; each topic gets one passage, a fact per card and an atomic
card per fact, the way the pipeline would leave them. A root whose title the account
already has is skipped, so running it twice adds nothing.

Passages keep the cards' Markdown, backticks included, so code shows as code in the
topic's intro. ``--fix-passages`` repairs passages seeded before that (their backticks
were stripped): a passage whose text equals the stripped version gets the real one.
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sqlmodel import Session, select  # noqa: E402

from content import CardRepository, markdown_to_doc  # noqa: E402
from gitbook.knowledge import Topic  # noqa: E402
from gitbook.knowledge_store import (  # noqa: E402
    FactRepository, GraphRepository, PassageRepository, SourceRepository, TopicRepository)
from gitbook.models import Card, User, make_engine  # noqa: E402


def _strip(md: str) -> str:
    return md.replace("`", "")


def fix_passages(email: str, data: dict) -> None:
    """Put the backticks back into passages seeded with them stripped."""
    from gitbook.knowledge import Passage
    engine = make_engine(os.environ["DATABASE_URL"])
    fixed = 0
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == email)).first()
        if user is None:
            sys.exit(f"no user {email}")

        def walk(node: dict) -> None:
            nonlocal fixed
            if node.get("cards"):
                text = "\n\n".join(f"{q}\n{a}" for q, a in node["cards"])
                for topic in session.exec(select(Topic).where(
                        Topic.user_id == user.id, Topic.title == node["title"])):
                    for passage in session.exec(select(Passage).where(
                            Passage.topic_id == topic.id, Passage.text == _strip(text))):
                        if passage.text != text:
                            passage.text = text
                            session.add(passage)
                            fixed += 1
            for child in node.get("children", []):
                walk(child)

        for node in data.get("topics", []):
            walk(node)
        session.commit()
    print(f"passages fixed: {fixed}")


def _titles(node: dict) -> set[str]:
    out = {node["title"].strip().lower()}
    for child in node.get("children", []):
        out |= _titles(child)
    return out


def remove_seeded(email: str, old: dict, *, dry_run: bool) -> None:
    """Delete the topics an earlier run made from ``old``, with facts, cards, progress.

    Only topics that sit where ``old`` put them are touched: a root (or a ``parent``
    node's child) found by title, then its ``part_of`` descendants whose titles ``old``
    lists. Anything else under them — a topic the owner added himself — is kept and
    reported.
    """
    from gitbook.knowledge import Fact, FactTopic, Source, TopicEdge
    from gitbook.models import Progress
    engine = make_engine(os.environ["DATABASE_URL"])
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == email)).first()
        if user is None:
            sys.exit(f"no user {email}")
        uid = user.id
        by_title = {}
        for t in session.exec(select(Topic).where(Topic.user_id == uid)):
            by_title.setdefault(t.title.strip().lower(), t)
        children: dict[str, list[str]] = {}
        for e in session.exec(select(TopicEdge).where(TopicEdge.user_id == uid,
                                                      TopicEdge.kind == "part_of")):
            children.setdefault(e.to_topic_id, []).append(e.from_topic_id)

        doomed: set[str] = set()
        sources: set[str] = set()

        def collect(topic_id: str, allowed: set[str]) -> None:
            doomed.add(topic_id)
            for cid in children.get(topic_id, []):
                child = session.get(Topic, cid)
                if child.title.strip().lower() in allowed:
                    collect(cid, allowed)
                else:
                    print(f"kept (not from the old seed): {child.title}")

        for root in old.get("topics", []):
            if root.get("parent"):
                for child in root.get("children", []):
                    t = by_title.get(child["title"].strip().lower())
                    if t is not None:
                        collect(t.id, _titles(child))
                continue
            t = by_title.get(root["title"].strip().lower())
            if t is not None:
                collect(t.id, _titles(root))
                if t.source_id:
                    sources.add(t.source_id)

        cards = list(session.exec(select(Card).where(Card.user_id == uid,
                                                     Card.topic_id.in_(doomed)))) if doomed else []
        fact_ids = {r for r in session.exec(select(FactTopic.fact_id).where(
            FactTopic.topic_id.in_(doomed)))} if doomed else set()
        fact_cards = list(session.exec(select(Card).where(Card.fact_id.in_(fact_ids)))) \
            if fact_ids else []
        card_ids = {c.id for c in cards} | {c.id for c in fact_cards}
        progress = list(session.exec(select(Progress).where(
            Progress.question_id.in_(card_ids)))) if card_ids else []
        studied = sum(1 for p in progress if p.reps)
        print(f"remove: {len(doomed)} topics, {len(fact_ids)} facts, {len(card_ids)} cards, "
              f"{len(progress)} progress rows ({studied} cards already reviewed)")
        if dry_run:
            return
        for p in progress:
            session.delete(p)
        for cid in card_ids:
            session.delete(session.get(Card, cid))
        session.flush()
        for fid in fact_ids:
            # A fact shared with a topic that stays is kept.
            others = session.exec(select(FactTopic).where(
                FactTopic.fact_id == fid, FactTopic.topic_id.not_in(doomed))).first()
            if others is None:
                session.delete(session.get(Fact, fid))
        for tid in doomed:
            session.delete(session.get(Topic, tid))
        session.flush()
        for sid in sources:
            if session.exec(select(Topic).where(Topic.source_id == sid)).first() is None:
                session.delete(session.get(Source, sid))
        session.commit()
    print("removed")


def plan(email: str, data: dict) -> None:
    """Dry run of :func:`main`: which roots exist, and which new titles clash."""
    engine = make_engine(os.environ["DATABASE_URL"])
    topics = TopicRepository(engine)
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == email)).first()
        uid = user.id
    n_topics = n_cards = 0

    def walk(node: dict, top: bool) -> None:
        nonlocal n_topics, n_cards
        n_topics += 1
        n_cards += len(node.get("cards", []))
        if topics.by_title(uid, node["title"]):
            print(("root exists, children go under it: " if top else "CLASH (exists): ")
                  + node["title"])
        for child in node.get("children", []):
            walk(child, False)

    for root in data.get("topics", []):
        walk(root, True)
    print(f"add: {n_topics} topics, {n_cards} cards")


def main(email: str, data: dict) -> None:
    engine = make_engine(os.environ["DATABASE_URL"])
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == email)).first()
        if user is None:
            sys.exit(f"no user {email}")
        uid = user.id

        for old, new in data.get("renames", {}).items():
            for topic in session.exec(select(Topic).where(Topic.user_id == uid, Topic.title == old)):
                topic.title = new
                session.add(topic)
                for card in session.exec(select(Card).where(Card.topic_id == topic.id)):
                    card.theme = new
                    session.add(card)
                print(f"renamed: {old} → {new}")
        session.commit()

    sources, topics = SourceRepository(engine), TopicRepository(engine)
    passages, facts = PassageRepository(engine), FactRepository(engine)
    graph, cards = GraphRepository(engine), CardRepository(engine)
    position = time.time()

    def add(node: dict, source_id: str, parent_id: str | None) -> int:
        nonlocal position
        position += 1
        topic = topics.create(uid, title=node["title"],
                              description=node.get("description", ""), source_id=source_id, position=position)
        if parent_id:
            graph.upsert_edge(uid, from_topic_id=topic.id, to_topic_id=parent_id,
                              kind="part_of", weight=1.0)
        made = 0
        if node.get("cards"):
            text = node.get("text") or "\n\n".join(f"{q}\n{a}" for q, a in node["cards"])
            passage = passages.create(uid, topic_id=topic.id, text=text,
                                      source_id=source_id, position=0.0)
            for q, a in node["cards"]:
                fact = facts.create(uid, statement=_strip(a), topic_ids=[topic.id],
                                    passage_id=passage.id)
                cards.create(uid, {
                    "question": markdown_to_doc(q), "answer": markdown_to_doc(a),
                    "kind": "atomic", "topic_id": topic.id, "fact_id": fact.id,
                    "theme": topic.title, "position": passage.position,
                })
                made += 1
        for child in node.get("children", []):
            made += add(child, source_id, topic.id)
        return made

    for root in data.get("topics", []):
        if root.get("parent"):
            parent = topics.by_title(uid, root["parent"])
            if parent is None:
                print(f"skipped (no parent topic): {root['parent']}")
                continue
            for child in root.get("children", []):
                if topics.by_title(uid, child["title"]):
                    print(f"skipped (exists): {child['title']}")
                    continue
                print(f"added under {root['parent']}: {child['title']} — "
                      f"{add(child, parent.source_id, parent.id)} cards")
            continue
        existing = topics.by_title(uid, root["title"])
        if existing is not None:
            for child in root.get("children", []):
                if topics.by_title(uid, child["title"]):
                    print(f"skipped (exists): {child['title']}")
                    continue
                print(f"added under {existing.title}: {child['title']} — "
                      f"{add(child, existing.source_id, existing.id)} cards")
            continue
        source = sources.create(uid, kind="text", title=root["title"])
        print(f"added: {root['title']} — {add(root, source.id, None)} cards")


if __name__ == "__main__":
    args = sys.argv[3:]
    if sys.argv[2] == "-":
        payload = json.load(sys.stdin)
    else:
        with open(sys.argv[2], encoding="utf-8") as f:
            payload = json.load(f)
    dry_run = "--dry-run" in args
    if "--replace" in args:
        with open(args[args.index("--replace") + 1], encoding="utf-8") as f:
            remove_seeded(sys.argv[1], json.load(f), dry_run=dry_run)
    if "--fix-passages" in args:
        fix_passages(sys.argv[1], payload)
    elif dry_run:
        plan(sys.argv[1], payload)
    else:
        main(sys.argv[1], payload)
