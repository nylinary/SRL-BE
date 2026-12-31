"""Copy one account into an English demo account, for screenshots (dev data only).

    python scripts/clone_demo_en.py <source email> <demo email> scripts/demo_en_strings.json \
        > scripts/demo_en_cards.json        # needs DATABASE_URL and DEMO_PASSWORD

The demo account gets the source account's topic graph, passages, facts, cards (all kinds
except ``legacy``), checklist points, scheduling state and grade history, with every
Russian text swapped for its English version from the strings file ({russian: english};
a card is translated paragraph by paragraph, inline code written as `backticks` and bold
as **stars**). Dates are kept, so due/new/learned counts, the streak and the profile
charts match the source account. Legacy cards are not copied (no new screen shows them),
but their grades are, under stand-in ids, so the activity numbers stay the same. Reading
items, FSRS weights and pipeline step logs are not copied.

The demo account is created as an email/password account (password from DEMO_PASSWORD);
if it already exists, its data is wiped and copied again. Refuses to run on Railway's
production environment. Prints the RU card → EN card mapping as JSON.
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if os.path.isdir("/app"):
    sys.path.insert(0, "/app")

from sqlalchemy import text  # noqa: E402

from gitbook.models import make_engine  # noqa: E402

CYRILLIC = re.compile("[А-Яа-яЁё]")
TOKEN = re.compile(r"(\*\*|`)")


def new_id() -> str:
    return uuid.uuid4().hex


class Translator:
    def __init__(self, strings: dict[str, str]) -> None:
        self.strings = strings
        self.missing: set[str] = set()

    def __call__(self, s):
        if not isinstance(s, str) or not CYRILLIC.search(s):
            return s
        if s in self.strings:
            return self.strings[s]
        self.missing.add(s)
        return s

    # ProseMirror/TipTap docs: a paragraph or heading is translated as a whole line
    @staticmethod
    def serialise(block: dict) -> str:
        out = ""
        for node in block.get("content") or []:
            s, marks = node.get("text", ""), {m["type"] for m in node.get("marks") or []}
            if "code" in marks:
                s = f"`{s}`"
            if "bold" in marks:
                s = f"**{s}**"
            out += s
        return out

    @staticmethod
    def parse(line: str) -> list[dict]:
        nodes, bold, code = [], False, False
        for part in TOKEN.split(line):
            if part == "`":
                code = not code
                continue
            if part == "**" and not code:
                bold = not bold
                continue
            if part:
                marks = ([{"type": "bold"}] if bold else []) + ([{"type": "code"}] if code else [])
                node = {"type": "text", "text": part}
                if marks:
                    node["marks"] = marks
                nodes.append(node)
        return nodes

    def doc(self, node: dict) -> dict:
        node = dict(node)
        if node.get("type") in ("paragraph", "heading"):
            line = self.serialise(node)
            if CYRILLIC.search(line):
                node["content"] = self.parse(self(line))
            return node
        if node.get("type") == "text":
            node["text"] = self(node["text"])
            return node
        if node.get("content"):
            node["content"] = [self.doc(c) for c in node["content"]]
        return node


def plain(doc: dict) -> str:
    if doc.get("type") == "text":
        return doc.get("text", "")
    return " ".join(filter(None, (plain(c) for c in doc.get("content") or []))).strip()


def rows(c, sql: str, **params) -> list[dict]:
    r = c.execute(text(sql), params)
    return [dict(m) for m in r.mappings()]


def insert(c, table: str, row: dict, casts: dict[str, str] | None = None) -> None:
    casts = casts or {}
    cols = list(row)
    values = [f"CAST(:{k} AS {casts[k]})" if k in casts else f":{k}" for k in cols]
    params = {k: (json.dumps(v, ensure_ascii=False) if casts.get(k) == "jsonb" else v)
              for k, v in row.items()}
    c.execute(text(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(values)})"),
              params)


def main(src_email: str, dst_email: str, password: str, strings: dict[str, str],
         name: str = "Alex") -> dict:
    if os.environ.get("RAILWAY_ENVIRONMENT_NAME") == "production":
        sys.exit("refusing to run on production")
    tr = Translator(strings)
    engine = make_engine(os.environ["DATABASE_URL"])

    from auth.users import UserRepository
    with engine.begin() as c:
        src = c.execute(text("SELECT id FROM users WHERE email = :e"), {"e": src_email}).scalar()
        if src is None:
            sys.exit(f"no user {src_email}")
        dst = c.execute(text("SELECT id FROM users WHERE email = :e"), {"e": dst_email}).scalar()
    if dst is None:
        dst = UserRepository(engine).register_password(dst_email, password, name).id
    else:
        with engine.begin() as c:
            for t in ("point_events", "progress", "reviews", "jobs", "cards", "topic_edges",
                      "passages", "facts", "topics", "sources"):
                c.execute(text(f"DELETE FROM {t} WHERE user_id = :u"), {"u": dst})
    with engine.begin() as c:
        c.execute(text("UPDATE users SET name = :n WHERE id = :u"), {"n": name, "u": dst})
    ids: dict[str, str] = {}

    def remap(old):
        if old is None:
            return None
        if old not in ids:
            ids[old] = new_id()
        return ids[old]

    with engine.begin() as c:
        topics = rows(c, "SELECT *, embedding::text AS emb FROM topics WHERE user_id = :u", u=src)
        passages = rows(c, "SELECT * FROM passages WHERE user_id = :u", u=src)
        sources = rows(c, "SELECT * FROM sources WHERE user_id = :u", u=src)
        en_passages = {}
        for p in passages:
            en_passages.setdefault(p["source_id"], []).append(tr(p["text"]))

        for s in sources:
            insert(c, "sources", {
                "id": remap(s["id"]), "user_id": dst, "kind": s["kind"],
                "title": tr(s["title"]),
                "text": "\n\n".join(en_passages.get(s["id"], [])) if s["text"] else "",
                "meta": {}, "created_at": s["created_at"]}, {"meta": "jsonb"})
        for t in topics:
            insert(c, "topics", {
                "id": remap(t["id"]), "user_id": dst, "title": tr(t["title"]),
                "scope": tr(t["scope"]),
                # Not translated yet: empty is better than Russian in an English account.
                "description": strings.get(t["description"], ""), "language": "en", "embedding": t["emb"],
                "depth_status": t["depth_status"], "visibility": t["visibility"],
                "source_id": remap(t["source_id"]), "position": t["position"],
                "created_at": t["created_at"], "updated_at": t["updated_at"]},
                {"embedding": "vector"})
        for e in rows(c, "SELECT * FROM topic_edges WHERE user_id = :u", u=src):
            signals = dict(e["signals"] or {})
            if "reason" in signals:
                signals["reason"] = tr(signals["reason"])
            if signals.get("source_id"):
                signals["source_id"] = remap(signals["source_id"])
            insert(c, "topic_edges", {
                "id": remap(e["id"]), "user_id": dst, "from_topic_id": remap(e["from_topic_id"]),
                "to_topic_id": remap(e["to_topic_id"]), "kind": e["kind"], "weight": e["weight"],
                "signals": signals, "created_at": e["created_at"]}, {"signals": "jsonb"})
        for p in passages:
            span = dict(p["source_span"] or {})
            if "heading" in span:
                span["heading"] = tr(span["heading"])
            insert(c, "passages", {
                "id": remap(p["id"]), "user_id": dst, "topic_id": remap(p["topic_id"]),
                "position": p["position"], "text": tr(p["text"]),
                "source_id": remap(p["source_id"]), "source_span": span,
                "created_at": p["created_at"]}, {"source_span": "jsonb"})
        for f in rows(c, "SELECT *, embedding::text AS emb FROM facts WHERE user_id = :u", u=src):
            insert(c, "facts", {
                "id": remap(f["id"]), "user_id": dst, "statement": tr(f["statement"]),
                "passage_id": remap(f["passage_id"]), "embedding": f["emb"],
                "importance": f["importance"], "created_at": f["created_at"]},
                {"embedding": "vector"})
        for ft in rows(c, "SELECT ft.* FROM fact_topics ft JOIN facts f ON f.id = ft.fact_id "
                          "WHERE f.user_id = :u", u=src):
            insert(c, "fact_topics", {"fact_id": remap(ft["fact_id"]),
                                      "topic_id": remap(ft["topic_id"])})

        mapping = []
        cards = rows(c, "SELECT * FROM cards WHERE user_id = :u AND kind <> 'legacy'", u=src)
        en_cards = {}
        for k in cards:
            q, a = tr.doc(k["question"]), tr.doc(k["answer"])
            en_cards[k["id"]] = (q, tr(k["theme"]))
            insert(c, "cards", {
                "id": remap(k["id"]), "user_id": dst, "question": q, "answer": a,
                "theme": tr(k["theme"]), "subtheme": tr(k["subtheme"]), "tags": k["tags"],
                "position": k["position"], "created_at": k["created_at"],
                "updated_at": k["updated_at"], "source_extract_id": None, "kind": k["kind"],
                "topic_id": remap(k["topic_id"]), "fact_id": remap(k["fact_id"]),
                "edge_id": remap(k["edge_id"]), "unlocked_at": k["unlocked_at"],
                "archived": k["archived"]},
                {"question": "jsonb", "answer": "jsonb", "tags": "jsonb"})
            mapping.append({"ru_id": k["id"], "en_id": ids[k["id"]], "kind": k["kind"],
                            "question_ru": plain(k["question"]), "question_en": plain(q),
                            "answer_ru": plain(k["answer"]), "answer_en": plain(a)})
        for p in rows(c, "SELECT p.* FROM card_points p JOIN cards k ON k.id = p.card_id "
                         "WHERE k.user_id = :u AND k.kind <> 'legacy'", u=src):
            insert(c, "card_points", {
                "id": remap(p["id"]), "card_id": remap(p["card_id"]),
                "fact_id": remap(p["fact_id"]), "label": tr(p["label"]),
                "position": p["position"], "miss_streak": p["miss_streak"],
                "last_outcome": p["last_outcome"]})
        for ev in rows(c, "SELECT * FROM point_events WHERE user_id = :u ORDER BY id", u=src):
            insert(c, "point_events", {
                "user_id": dst, "card_id": remap(ev["card_id"]), "point_id": remap(ev["point_id"]),
                "outcome": ev["outcome"], "probe_passed": ev["probe_passed"],
                "created_at": ev["created_at"]})
        for pr in rows(c, "SELECT * FROM progress WHERE user_id = :u", u=src):
            if pr["question_id"] not in en_cards:
                continue  # a legacy card's schedule: the card is not copied
            q, theme = en_cards[pr["question_id"]]
            insert(c, "progress", {
                **pr, "question_id": remap(pr["question_id"]), "user_id": dst,
                "theme": theme if pr["theme"] else "", "subtheme": tr(pr["subtheme"]),
                "question_text": plain(q) if pr["question_text"] else ""},
                {"card_json": "jsonb"})
        for rv in rows(c, "SELECT * FROM reviews WHERE user_id = :u ORDER BY id", u=src):
            insert(c, "reviews", {
                "user_id": dst, "question_id": remap(rv["question_id"]), "rating": rv["rating"],
                "reviewed_at": rv["reviewed_at"], "source": rv["source"]})
        for j in rows(c, "SELECT * FROM jobs WHERE user_id = :u AND kind = 'run'", u=src):
            payload = dict(j["payload"] or {})
            if payload.get("source_id"):
                payload["source_id"] = remap(payload["source_id"])
            insert(c, "jobs", {
                "id": remap(j["id"]), "user_id": dst, "kind": j["kind"], "payload": payload,
                "status": j["status"], "attempts": j["attempts"], "error": j["error"],
                "created_at": j["created_at"], "started_at": j["started_at"],
                "finished_at": j["finished_at"]}, {"payload": "jsonb"})

    if tr.missing:
        print(f"untranslated ({len(tr.missing)}):", *sorted(tr.missing)[:20], sep="\n  ",
              file=sys.stderr)
    return {"source": src_email, "demo": dst_email, "cards": mapping}


if __name__ == "__main__":
    with open(sys.argv[3], encoding="utf-8") as f:
        result = main(sys.argv[1], sys.argv[2], os.environ["DEMO_PASSWORD"], json.load(f))
    print(json.dumps(result, ensure_ascii=False, indent=1))
