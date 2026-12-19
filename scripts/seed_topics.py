"""Add ready-made topics with cards to one account, without the LLM pipeline (dev data).

    python scripts/seed_topics.py <email> scripts/demo_topics.json
    python scripts/seed_topics.py <email> scripts/demo_topics.json --fix-passages

The JSON holds ``topics`` (a tree: title, cards as [question, answer] in Markdown,
children) and ``renames`` ({old title: new title} for the account's existing topics).
A top-level node with ``"parent": "<existing topic title>"`` adds its ``children`` under
that topic of the account (and its source) instead of creating a new root; a child whose
title the account already has is skipped.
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
        topic = topics.create(uid, title=node["title"], source_id=source_id, position=position)
        if parent_id:
            graph.upsert_edge(uid, from_topic_id=topic.id, to_topic_id=parent_id,
                              kind="part_of", weight=1.0)
        made = 0
        if node.get("cards"):
            text = "\n\n".join(f"{q}\n{a}" for q, a in node["cards"])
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
        if topics.by_title(uid, root["title"]):
            print(f"skipped (exists): {root['title']}")
            continue
        source = sources.create(uid, kind="text", title=root["title"])
        print(f"added: {root['title']} — {add(root, source.id, None)} cards")


if __name__ == "__main__":
    with open(sys.argv[2], encoding="utf-8") as f:
        payload = json.load(f)
    (fix_passages if "--fix-passages" in sys.argv[3:] else main)(sys.argv[1], payload)
