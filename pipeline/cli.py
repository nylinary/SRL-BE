"""The pipeline as a command line tool — stage 2 of the rework.

    uv run python -m pipeline ingest-card <card-id>     # step 1
    uv run python -m pipeline run <source-id>           # steps 2–8, resumable
    uv run python -m pipeline pending                   # what is waiting for an answer
    uv run python -m pipeline show <source-id>          # what the run produced
    uv run python -m pipeline cost                      # tokens and projected money
    uv run python -m pipeline worker [--once]           # process runs queued by the API

No UI, on purpose: stage 2 exists to judge the *output*, and a screen would only get in
the way of reading it. ``run`` is safe to repeat — it does the work that is still
undone and reports what it is waiting for.

Under ``LLM_PROVIDER=handoff`` a full run takes a few rounds of: ``run`` → answer the
files it names → ``run`` again. Each round produces every request that is answerable at
that point, so the number of rounds is the pipeline's depth (six), not its width.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai.embedder import cosine  # noqa: E402
from ai.handoff_provider import HandoffProvider  # noqa: E402
from content import doc_to_markdown  # noqa: E402
from gitbook.config import Settings, load_dotenv  # noqa: E402
from gitbook.knowledge import CardPoint  # noqa: E402
from gitbook.knowledge_store import SIMILARITY_REUSE  # noqa: E402
from pipeline.steps import (  # noqa: E402
    SIMILARITY_GREY,
    Context,
    build_context,
    ingest_card,
    ingest_text,
    run_source,
)


BASE_DIR = Path(__file__).resolve().parent.parent


def _context(user_id: str | None) -> Context:
    load_dotenv(BASE_DIR / ".env")
    settings = Settings.from_env()
    owner = user_id or os.environ.get("PIPELINE_USER_ID", "").strip()
    if not owner:
        raise SystemExit(
            "No owner given. Pass --user <id>, or set PIPELINE_USER_ID. "
            "The pipeline writes per-user rows and refuses to guess whose they are."
        )
    return build_context(settings, owner)


def _source_or_die(ctx: Context, source_id: str):
    source = ctx.sources.get(ctx.user_id, source_id)
    if source is None:
        raise SystemExit(f"source {source_id} not found for this owner")
    return source


def cmd_ingest_card(args) -> int:
    ctx = _context(args.user)
    source = ingest_card(ctx, args.card_id)
    print(f"source {source.id}")
    print(f"  title: {source.title}")
    print(f"  {len(source.text)} characters of Markdown from card {args.card_id}")
    print(f"\nNext: uv run python -m pipeline run {source.id}")
    return 0


def cmd_ingest_text(args) -> int:
    ctx = _context(args.user)
    text = Path(args.file).read_text(encoding="utf-8")
    source = ingest_text(ctx, args.title, text)
    print(f"source {source.id} — {len(source.text)} characters")
    print(f"\nNext: uv run python -m pipeline run {source.id}")
    return 0


def _print_cost(rows: list[dict]) -> None:
    """Per-role tokens and money for the calls this process made."""
    if not rows:
        return
    estimated = any(row.get("estimated") for row in rows)
    money = "projected_usd" if estimated else "usd"

    per_role: dict[str, list[int | float]] = {}
    for row in rows:
        bucket = per_role.setdefault(str(row.get("role")), [0, 0, 0, 0.0])
        bucket[0] += 1
        bucket[1] += row.get("input_tokens") or 0
        bucket[2] += row.get("output_tokens") or 0
        bucket[3] += row.get(money) or 0.0

    print(f"\n{'role':<11}{'calls':>6}{'in':>9}{'out':>8}{'usd':>10}")
    for role in sorted(per_role, key=lambda r: -per_role[r][3]):
        calls, tin, tout, usd = per_role[role]
        print(f"{role:<11}{calls:>6}{tin:>9}{tout:>8}{usd:>10.4f}")
    totals = [sum(b[i] for b in per_role.values()) for i in range(4)]
    print(f"{'total':<11}{totals[0]:>6}{totals[1]:>9}{totals[2]:>8}{totals[3]:>10.4f}")
    if estimated:
        print("tokens estimated from text length, priced at the Claude tier the role "
              "would have used: an order of magnitude, not a bill.")


def cmd_run(args) -> int:
    ctx = _context(args.user)
    source = _source_or_die(ctx, args.source_id)
    print(f"provider: {ctx.llm.name}   source: {source.title}\n")

    run = run_source(ctx, source)

    if run.done:
        print(f"ran: {', '.join(sorted(set(run.done)))}")
    if run.skipped:
        print(f"nothing to do: {', '.join(sorted(set(run.skipped)))}")
    for error in run.errors:
        print(f"FAILED  {error}")

    _print_cost(ctx.llm.cost_report())

    if run.pending:
        # One step can write several requests — a passage asks the judge about each of
        # its statements — but an exception carries one path, so run.pending names one
        # per step and understates the round.
        queue = (ctx.llm.asked_pending() if hasattr(ctx.llm, "asked_pending")
                 else run.pending)
        print(f"\nwaiting for {len(queue)} answer(s):")
        for path in queue:
            print(f"  {path}")
        print("\nAnswer each file as described in it, then run the same command again.")
        return 2
    if run.errors:
        return 1
    print("\nNothing is waiting: this source is fully processed.")
    print(f"See it: uv run python -m pipeline show {source.id}")
    return 0


def cmd_pending(args) -> int:
    load_dotenv(BASE_DIR / ".env")
    settings = Settings.from_env()
    if settings.llm_provider != "handoff":
        print(f"LLM_PROVIDER is {settings.llm_provider!r}; only 'handoff' has a queue.")
        return 0
    provider = HandoffProvider(settings.llm_handoff_dir)
    waiting = provider.pending()
    if not waiting:
        print("nothing waiting")
        return 0
    print(f"{len(waiting)} waiting:")
    for path in waiting:
        print(f"  {path}")
    return 0


def cmd_show(args) -> int:
    ctx = _context(args.user)
    source = _source_or_die(ctx, args.source_id)
    from sqlmodel import Session, select

    print(f"# {source.title}\n")
    topics = [t for t in ctx.topics.list(ctx.user_id) if t.source_id == source.id]
    if not topics:
        print("no topics yet — run the pipeline first")
        return 0

    for topic in topics:
        parents = ctx.graph.parents(ctx.user_id, topic.id)
        parent_titles = [ctx.topics.get(ctx.user_id, p).title for p in parents]
        print(f"## {topic.title}")
        print(f"   scope: {topic.scope}")
        if parent_titles:
            print(f"   part of: {', '.join(parent_titles)}")

        facts = ctx.facts.list_for_topic(ctx.user_id, topic.id)
        core = [f for f in facts if f.importance == "core"]
        passages = ctx.passages.list_for_topic(ctx.user_id, topic.id)
        atoms = [c for c in ctx.cards.for_topic(ctx.user_id, topic.id, kind="atomic")]
        live = [c for c in atoms if not c.archived]
        print(f"   {len(passages)} passages · {len(facts)} facts "
              f"({len(core)} core) · {len(live)} atomic cards"
              f"{f' (+{len(atoms) - len(live)} archived)' if len(atoms) > len(live) else ''}")

        if args.verbose:
            for passage in passages:
                heading = (passage.source_span or {}).get("heading", "")
                print(f"\n   ### {heading or '(no heading)'}")
                for fact in ctx.facts.list_for_passage(ctx.user_id, passage.id):
                    print(f"     [{fact.importance}] {fact.statement}")
            for card in live:
                print(f"\n   Q: {doc_to_markdown(card.question).strip()}")
                print(f"   A: {doc_to_markdown(card.answer).strip()}")

        for card in ctx.cards.for_topic(ctx.user_id, topic.id, kind="synthesis"):
            print(f"\n   SYNTHESIS: {doc_to_markdown(card.question).strip()}")
            with Session(ctx.engine) as session:
                points = session.exec(
                    select(CardPoint).where(CardPoint.card_id == card.id)
                    .order_by(CardPoint.position)
                ).all()
            for point in points:
                print(f"     □ {point.label}")
            if args.verbose:
                print("\n   Model answer:")
                for line in doc_to_markdown(card.answer).splitlines():
                    print(f"     {line}")
        print()
    return 0


def cmd_cost(args) -> int:
    """What the run log holds. Token numbers belong to `run`, which prints its own.

    Usage is per provider instance and is not stored: a separate process has made no
    calls and must not pretend otherwise. Under the handoff provider a repeat of
    ``run`` reads every answer from disk and so reprices the whole run for free.
    """
    ctx = _context(args.user)
    summary = ctx.jobs.summary(ctx.user_id)

    print("steps recorded in `jobs` (done = finished once; waiting = rounds spent "
          "waiting for an answer):")
    for kind in sorted(summary):
        states = " · ".join(f"{s}={n}" for s, n in sorted(summary[kind].items()))
        print(f"  {kind:<10} {states}")
    rows = ctx.llm.cost_report()
    if not rows and hasattr(ctx.llm, "queue_cost"):
        # A resumed run makes almost no calls: every step returns early from its own
        # guard. The queue on disk is what the whole run actually consisted of.
        rows = ctx.llm.queue_cost()
        if rows:
            print("\npriced from the handoff queue on disk (the whole run, "
                  "not one process):")
    _print_cost(rows)
    if not rows:
        print("\nNo calls to price: this provider keeps usage per process and "
              "`run` prints its own.")
    return 0


def cmd_reembed(args) -> int:
    """Recompute every stored vector with the embedder that is configured now.

    Vectors are only comparable to vectors from the same model, so a row embedded by the
    ``hash`` stub is noise next to a row embedded by the real model: nearest-neighbour
    search would answer "nothing is similar" and deduplication would look broken when it
    is merely blind. Run this after switching ``EMBEDDINGS_PROVIDER`` or the model name.

    Only the vectors change — statements, topics, cards and review history are untouched,
    so this is safe to repeat.
    """
    ctx = _context(args.user)
    provider = ctx.settings.embeddings_provider
    print(f"embedder: {provider} ({ctx.settings.embeddings_model})")
    if provider == "hash":
        print("That is the test stub with no semantics; set EMBEDDINGS_PROVIDER=local.")
        return 1

    topics = ctx.topics.list(ctx.user_id)
    done_topics = 0
    for topic in topics:
        vector = ctx.embed(f"{topic.title}. {topic.scope}")
        if vector is None:
            print("the embedder returned nothing — stopping before writing half a base")
            return 1
        ctx.topics.update(ctx.user_id, topic.id, {"embedding": vector})
        done_topics += 1

    done_facts = 0
    for topic in topics:
        for fact in ctx.facts.list_for_topic(ctx.user_id, topic.id):
            vector = ctx.embed(fact.statement)
            if vector is None:
                print("the embedder returned nothing — stopping")
                return 1
            if ctx.facts.set_embedding(ctx.user_id, fact.id, vector):
                done_facts += 1

    print(f"re-embedded {done_topics} topics and {done_facts} facts")
    print("\nSee where they land: uv run python -m pipeline neighbours")
    return 0


def cmd_neighbours(args) -> int:
    """List the closest pairs of facts, and which decision branch each one falls in.

    This is how the two thresholds are judged on real material rather than assumed: a
    pair at 0.95 merges silently, a pair at 0.85 costs an LLM call, a pair at 0.75 becomes
    two cards the owner will study twice. See docs/pipeline.md.
    """
    ctx = _context(args.user)
    facts = []
    for topic in ctx.topics.list(ctx.user_id):
        for fact in ctx.facts.list_for_topic(ctx.user_id, topic.id):
            facts.append(fact)
    unique = {f.id: f for f in facts}
    with_vectors = [f for f in unique.values() if f.embedding is not None]
    print(f"{len(unique)} facts, {len(with_vectors)} with a vector "
          f"({ctx.settings.embeddings_provider})\n")

    pairs = []
    for i, left in enumerate(with_vectors):
        for right in with_vectors[i + 1:]:
            score = cosine(left.embedding, right.embedding)
            if score >= args.min:
                pairs.append((score, left, right))
    pairs.sort(key=lambda row: -row[0])

    if not pairs:
        print(f"no pair reaches {args.min:.2f}")
        return 0

    bands = {"same": 0, "grey": 0, "different": 0}
    for score, left, right in pairs:
        if score >= SIMILARITY_REUSE:
            band = "same"
        elif score >= SIMILARITY_GREY:
            band = "grey"
        else:
            band = "different"
        bands[band] += 1
        if args.quiet:
            continue
        print(f"{score:.3f}  {band:<9} {left.statement}")
        print(f"                 {right.statement}\n")

    print(f"≥{SIMILARITY_REUSE:.3f} the same text, merged unasked: {bands['same']}   "
          f"{SIMILARITY_GREY:.2f}–{SIMILARITY_REUSE:.3f} asked the judge: {bands['grey']}   "
          f"<{SIMILARITY_GREY:.2f} kept apart: {bands['different']}")
    print("Pairs already in the base are pairs the live run decided to keep apart: a "
          "high one here is a merge that did not happen.")
    return 0


def cmd_worker(args) -> int:
    """The jobs worker as its own process — for when the web runs with JOBS_WORKER=0.

    Claims queued runs (``POST /api/sources/{id}/runs``) for **every** owner, so it takes
    no ``--user``. ``--once`` processes at most one run and exits, which is also how a
    handoff driver can advance a queued run by hand.
    """
    import logging
    import time

    from gitbook.models import make_engine
    from pipeline.worker import Worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    load_dotenv(BASE_DIR / ".env")
    settings = Settings.from_env()
    worker = Worker(settings, make_engine(settings.database_url))
    if args.once:
        job = worker.run_once()
        if job is None:
            print("nothing queued")
            return 0
        print(f"run {job.id}: {job.status}")
        for key, value in ((job.payload or {}).get("last_pass") or {}).items():
            print(f"  {key}: {value}")
        return 0
    print(f"worker polling every {settings.job_poll_seconds}s (Ctrl-C stops)")
    try:
        while True:
            if worker.run_once() is None:
                time.sleep(settings.job_poll_seconds)
    except KeyboardInterrupt:
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user", help="owner id; defaults to PIPELINE_USER_ID")
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("ingest-card", help="turn an existing card into a source")
    one.add_argument("card_id")
    one.set_defaults(func=cmd_ingest_card)

    two = sub.add_parser("ingest-text", help="turn a text file into a source")
    two.add_argument("file")
    two.add_argument("--title", required=True)
    two.set_defaults(func=cmd_ingest_text)

    three = sub.add_parser("run", help="steps 2–8; safe to repeat")
    three.add_argument("source_id")
    three.set_defaults(func=cmd_run)

    four = sub.add_parser("pending", help="list unanswered handoff requests")
    four.set_defaults(func=cmd_pending)

    five = sub.add_parser("show", help="what the run produced")
    five.add_argument("source_id")
    five.add_argument("-v", "--verbose", action="store_true",
                      help="print every fact, card and the synthesis answer")
    five.set_defaults(func=cmd_show)

    six = sub.add_parser("cost", help="steps recorded, tokens and money")
    six.set_defaults(func=cmd_cost)

    seven = sub.add_parser("reembed", help="recompute stored vectors with the "
                                           "configured embedder")
    seven.set_defaults(func=cmd_reembed)

    eight = sub.add_parser("neighbours", help="closest fact pairs and their decision band")
    eight.add_argument("--min", type=float, default=0.70,
                       help="lowest similarity to print (default 0.70)")
    eight.add_argument("-q", "--quiet", action="store_true",
                       help="counts only, no pairs")
    eight.set_defaults(func=cmd_neighbours)

    nine = sub.add_parser("worker", help="process queued runs (every owner)")
    nine.add_argument("--once", action="store_true", help="at most one run, then exit")
    nine.set_defaults(func=cmd_worker)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
