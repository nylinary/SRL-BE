"""Add ready-made topics with cards to one account, without the LLM pipeline (dev data).

    python scripts/seed_topics.py <email> scripts/demo_topics.json

The JSON holds ``topics`` (a tree: title, cards as [question, answer] in Markdown,
children) and ``renames`` ({old title: new title} for the account's existing topics).
Each root becomes a source; each topic gets one passage, a fact per card and an atomic
card per fact, the way the pipeline would leave them. A root whose title the account
already has is skipped, so running it twice adds nothing.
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
            passage = passages.create(uid, topic_id=topic.id, text=_strip(text),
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
        if topics.by_title(uid, root["title"]):
            print(f"skipped (exists): {root['title']}")
            continue
        source = sources.create(uid, kind="text", title=root["title"])
        print(f"added: {root['title']} — {add(root, source.id, None)} cards")


if __name__ == "__main__":
    with open(sys.argv[2], encoding="utf-8") as f:
        main(sys.argv[1], json.load(f))
