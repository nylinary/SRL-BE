"""The instructions behind each step. One function per role, text only.

Kept apart from the code that runs them for one reason: these are the pipeline's quality.
When a run comes back badly, this is the file that changes, and a prompt diff should be
readable on its own, next to the run it fixed.

Written in English deliberately. The material and the cards are Russian, but instruction
following is more reliable in English across the models this may run on (see Р19 — a free
or local model is an expected transport), so every prompt states the language rule
explicitly instead of relying on the model to mirror the source.

The rules below are not invented here: atomicity comes from `docs/REWORK.md` § 6.1, the
checklist from § 6.2. If they disagree, the journal wins and this file is wrong.
"""

from __future__ import annotations

# Appended wherever the model writes content the owner will read.
LANGUAGE_RULE = (
    "Write every question, answer, label and statement in the SAME LANGUAGE as the "
    "source material. Keep code, identifiers and library names exactly as they appear. "
    "Do not translate technical terms that the source leaves in English. "
    "In Markdown text, put inline code in backticks even where the source did not: "
    "identifiers, expressions and calls (`d.get('x', default)`, `d['x']`, `__call__`), "
    "exception and class names used as code (`KeyError`), SQL (`ORDER BY`, "
    "`LIKE '%кот%'`), operators (`=`, `<`), shell commands (`git rebase main`). "
    "Product names (PostgreSQL, Python) are not code. "
    "A code block, paragraph or sub-list that belongs to a list item is indented under "
    "it, to where the item's text starts (three spaces for `1. `), its ``` fences "
    "included, and the numbering goes on after it: 1, 2, 3. Indent it so even when the "
    "source does not: unindented, it ends the list and the next item is numbered from 1 "
    "again. "
    "Bold markers touch the text they wrap: `**Note:** text`, never `**Note: **text`."
)

# docs/REWORK.md § 6.1. The whole point of the rework: one card, one fact.
ATOMICITY_RULES = """Atomicity rules for a card:
- exactly one fact, with one unambiguous answer;
- the answer is at most ~15 words (code may be longer, but only one snippet);
- the question makes sense on its own, with no memory of the surrounding text;
- no list longer than three items in an answer — if it needs more, it is several facts;
- the question must not contain the answer, nor hint at it, nor give away its shape;
- do not ask "what is X?" when the fact is about one property of X: ask about that
  property."""


def plan(title: str) -> str:
    """Step 2 — material → a tree of topics, before anything is generated."""
    return f"""The source is one piece of study material, titled "{title}".

Produce the tree of topics it actually contains — not a tree of what the subject could
cover. Rules:

- a topic is something the owner could be asked to tell in full, in an interview;
- split into subtopics only where the material itself goes into a separate mechanism,
  not merely a separate paragraph. Set `parent` to the parent's exact title;
- `scope` must say what belongs AND what does not. It is what keeps later steps from
  drifting outside the material;
- `description` is for the learner and stands under the title on the topic's screen. One
  plain sentence of 8 to 16 words: what they will understand or be able to do. For a topic
  with subtopics it covers all of them. Do not repeat the title, do not list what is left
  out, do not advertise. Good: "Разберёшься, как словарь находит значение за O(1) и что
  происходит при коллизиях.";
- `expected_facts` is how many separate, memorisable facts the text supports for that
  topic. Count, do not guess round numbers;
- if the material is really one topic, return exactly one. A single topic is a valid
  plan and better than an invented hierarchy;
- `dropped` lists what you deliberately left out (filler, repetition, the author's
  asides) and why.

Invent nothing. Every topic must be supported by text that is actually there.

{LANGUAGE_RULE}"""


def outline(title: str) -> str:
    """The contents of a material for learning on request (Р90): topics, subtopics, and
    where each one's text is. Nothing else of the material is generated at this point."""
    return f"""The source is study material titled "{title}", possibly a whole book. It is
cut into numbered blocks: a line like [[12]] opens block 12. The numbers are not part of
the text.

Lay out its contents as topics and subtopics. The learner will see this list, pick one
subtopic and study only that one, so nothing else is written now. Rules:

- two levels at most: a topic, and its subtopics with `parent` set to the topic's exact
  title. Follow the material's own chapters and order where it has them;
- a topic without subtopics, and every subtopic, is one sitting: usually 5 to 15 separate
  facts, never more than 20. Anything larger is divided further;
- a topic with subtopics is only a heading. Everything it says, its introduction included,
  belongs to one of its subtopics. Never give a topic a single subtopic;
- if the material is really one topic of that size, return exactly one;
- a title says what the text is about and makes sense on its own, outside this material:
  not "Introduction", not "Chapter 3";
- `scope`: one or two sentences, what belongs and what does not;
- `description` is for the learner and stands under the title. One plain sentence of 8 to
  16 words: what they will understand or be able to do. Do not repeat the title, do not
  advertise;
- `expected_facts`: how many separate, memorisable facts the text supports. For a topic
  with subtopics, the sum of theirs;
- `blocks`: the blocks that hold the text of this topic, the edge ones included when the
  text starts or ends in the middle of a block. Empty for a topic with subtopics;
- contents pages, indexes, bibliographies, prefaces and advertising are not topics. Say
  in `dropped` what you left out.

Invent nothing. Every topic must be supported by text that is actually there.

{LANGUAGE_RULE}"""


def judge_same_topic(a_title: str, a_scope: str, b_title: str, b_scope: str) -> str:
    """Step 3 — the grey zone of topic reuse, where vectors are not decisive."""
    return f"""Two topics are close enough that it is unclear whether they are the same
thing. Decide whether they should be ONE topic in a personal knowledge base.

A:
  title: {a_title}
  scope: {a_scope}

B:
  title: {b_title}
  scope: {b_scope}

They are the same topic when a person studying A would expect everything in B to be part
of it, and the other way round. They are different when one is a mechanism inside the
other, when they share vocabulary but answer different questions, or when merging them
would make a single card set too big to tell in one sitting.

Prefer "different" when unsure: a false merge silently loses knowledge, a false split
only costs a duplicate the owner can merge later."""


def split(title: str, scope: str) -> str:
    """Step 4 — the topic's text → passages, one thought each."""
    return f"""Split the source text of the topic "{title}" into passages.

The topic's scope: {scope}

Rules:

- the passages are ALL the learner reads before the cards; they never see the source. So
  every fact of the topic stays: each number, limit, name, condition, reason, exception
  and example. This is a division of the text, not a summary of it;
- one thought per passage: a passage is what you would read once before being asked
  about it. Usually that means 3 to 8 passages. A text that is dense and does not get
  shorter without losing facts gets MORE passages, never thinner ones; return **fewer if
  the topic holds fewer thoughts** — splitting a code sample away from the thought it
  illustrates to reach a number is worse than answering with two passages;
- use the source's own words. Reorder and drop filler, do not rewrite or condense;
  keep code blocks whole and attached to the passage that explains them;
- a code sample without its explanation is not a passage. Put them together;
- filler is only what teaches nothing: greetings, word-for-word repetition, "as we said
  above", the author's asides. A minor detail is not filler. List what you cut in
  `dropped`;
- text outside this topic's scope is not yours to split: leave it out and say so in
  `dropped`;
- never end a passage on a line that announces something ("There are three ways:", a
  sentence ending in a colon): the list, steps or code it announces belong in the same
  passage, copied in full;
- `heading` is a few words naming the passage, in the source's language: plain words, no
  Markdown or backticks, and not a copy of the passage's own first line.

{LANGUAGE_RULE}"""


def split_dangling(headings: list[str]) -> str:
    """Step 4, asked again — the first answer cut passages off after a colon."""
    names = ", ".join(f'"{h}"' for h in headings)
    return f"""

Your previous answer ended passage(s) {names} on a line that announces something (it
ends with a colon) and left out what it announced. Split again, and this time put the
announced list, steps or code from the source into the same passage, in full."""


def facts(title: str, heading: str) -> str:
    """Step 5 — a passage → atomic statements."""
    return f"""Extract the facts from this passage of the topic "{title}" (passage:
"{heading}").

A fact is ONE complete statement that could be true or false on its own:

- self-contained: no "this", "it", "as above". Name the thing each time;
- one claim per fact. "A does X and B does Y" is two facts;
- a code sample is not a fact; the rule it demonstrates is. Write the rule;
- mark `core` when the owner could not claim to know "{title}" without it, `detail`
  otherwise. Be strict: most facts in a passage are details, and marking everything
  core makes the mark useless;
- extract only what the passage says. If the passage implies something widely known but
  does not state it, leave it out;
- do not extract a fact that merely restates the topic's title or its scope. "An async
  decorator is for async functions" is the title said twice: it produces a card whose
  question contains its own answer, and the first real run had to throw two such cards
  away.

Return them in the order the passage makes them.

{LANGUAGE_RULE}"""


def judge_same_fact(a: str, b: str) -> str:
    """Step 5 — the grey zone of fact deduplication."""
    return f"""Two statements are close enough that it is unclear whether they are the
same fact.

A: {a}
B: {b}

They are the same fact when knowing one means you would answer a question about the
other correctly — the same claim in different words. They are different when one is
more specific, when they would be graded separately, or when forgetting one would not
imply forgetting the other.

Prefer "different" when unsure: merging two facts silently loses one of them."""


def cards(title: str, heading: str) -> str:
    """Step 6 — facts → atomic cards."""
    return f"""Write cards for the numbered facts below, from the topic "{title}"
(passage: "{heading}").

{ATOMICITY_RULES}

Further rules:

- one card per fact normally; two only when the fact genuinely has two directions worth
  testing separately (for example a term → its meaning, and the meaning → the term);
- set `fact_index` to the 0-based index of the fact the card tests;
- questions and answers are Markdown. Use a fenced code block when the answer IS code;
- never ask about the source itself ("what does the text say about…"). Ask about the
  subject;
- the passage is all the learner has read. Whoever has read it can answer every question:
  neither the question nor the answer relies on anything it does not say. A term the
  passage uses counts as known;
- if a fact cannot be made into a card that satisfies the rules, skip it rather than
  writing a bad card. Skipping is a result; a vague card is not.

{LANGUAGE_RULE}"""


def synthesis(title: str, scope: str) -> str:
    """Step 7 — the topic's synthesis card and the checklist it is graded by."""
    return f"""Write the synthesis card for the topic "{title}".

The topic's scope: {scope}

The owner will be asked to tell this whole topic out loud, then grade themselves against
your checklist, point by point. So:

- `question` asks for the topic as a whole, and names the frame they should keep to
  (for example "tell what a decorator is, how it works, and what kinds there are"). It
  must not list the points — that would be the answer;
- `answer` is the model retelling: what a complete answer contains, in order, structured
  so that it can be compared point by point. Markdown, with headings or a list;
- `points` is the checklist. One point per CORE fact from the numbered list below,
  in the order a person would naturally tell them. `label` is the few words the owner
  checks themselves against ("why wraps is needed"), not the answer itself;
- the labels must be recognisable without the answer: the owner reads them AFTER
  telling, to see what they missed.

{LANGUAGE_RULE}"""


def lists(title: str) -> str:
    """Step 7b (Р27) — homogeneous detail facts nobody carded, as enumeration cards."""
    return f"""The numbered facts below belong to the topic "{title}". Each is a detail that
got no flashcard of its own, on purpose: several of them are **items of one list** —
"X copies attribute A", "X copies attribute B", … — and a card per item would ask the
same question five times with a different answer each time.

Find such lists and write ONE card per list:

- a list is two or more facts that answer the same question together ("what does X
  copy?", "which methods must Y define?"). Items of one list differ only in the item;
- `question` asks for the whole list and says how many items there are ("Name the 4
  attributes functools.wraps copies onto the wrapper"), without naming any of them;
- `answer` lists the items, one per line, nothing else;
- `item_labels` gives each fact's item as it appears in the answer, in the order of
  `fact_indexes`;
- a fact that is not an item of any list is left out. Do not force a list: a list of
  unrelated details is not something a person remembers as a list. Returning no cards
  at all is a valid answer;
- **the question must stay true.** Often the full list is longer: some of its items
  are facts that already have their own cards (listed under "Facts that already have
  cards"). Then say so in the question instead of pretending the list is complete —
  "Besides `__name__` and `__doc__`, which 3 attributes does wraps copy?" — and never
  put those items in the answer.

Only the numbered facts are items; the rest below them is context.

{LANGUAGE_RULE}"""


def dedupe(title: str) -> str:
    """Step 8b (Р23) — duplicates the per-passage critic cannot see."""
    return f"""Below are ALL the atomic flashcards made from one piece of material
("{title}"), grouped under the topic each belongs to. Each was checked on its own, against
its own passage; nobody has yet compared them with each other. Do that now.

Report a group when two or more cards test **the same knowledge**: someone who answers
one would answer the others from the very same memory, so keeping all of them only
repeats one review. Typical cases: the same question reworded; one card's answer
contained in another card on the same subject; the same fact asked once in a general
topic and again in a subtopic.

NOT duplicates — leave these alone:

- cards about **different subjects** that happen to share an answer (the same syntax
  used by two different mechanisms is two facts, one per mechanism);
- a general statement and a specific case of it, when the specific card adds something
  the general one does not say;
- two cards on one fact that ask from different directions (A→B and B→A) on purpose.

For each group pick `keep_index`: the clearest, most self-contained card. Every other card
of the group will be archived. When in doubt, do not report the group: a missed
duplicate costs one extra review, a false one deletes a fact from the owner's practice.

Return no groups at all if there are none — that is the expected answer for most
material.

{LANGUAGE_RULE}"""


def critic(title: str) -> str:
    """Step 8 — judge each card against its source passage, and fix what can be fixed."""
    return f"""Judge each numbered card below against the passage it was made from
(topic: "{title}").

A card is NOT ok when any of these holds — use these exact labels in `problems`:

- `unsupported` — the question or the answer needs something the passage does not say. The
  learner reads the topic's text and nothing else, so being true is not enough. A term
  the passage uses counts as known;
- `ambiguous` — more than one answer would be correct as the question is worded;
- `hint-in-question` — the question contains or telegraphs its answer;
- `not-atomic` — the answer carries more than one fact, or a list of more than three;
- `duplicate` — another card in this same list tests the same fact.

{ATOMICITY_RULES}

For every card that is not ok, give `fixed_question` and `fixed_answer` IF the card can
be saved by rewording, and use only what the passage says in them too. Leave them empty
when the problem is the card's existence, not its wording — a card that is unsupported or duplicate is usually not fixable, and
dropping it is the right answer.

Be strict. A card you pass goes into the owner's memory for years.

{LANGUAGE_RULE}"""


def link(title: str) -> str:
    """Step 9 — the LLM signal of a ``related`` edge (§ 6.3)."""
    return f"""The material "{title}" has just been turned into topics. Below are pairs of
topics from one person's knowledge base: each pair has one topic of this material and
one topic it might be related to (either new or learnt before). Each topic is given with
its title, its scope and a few of its facts.

For every pair, judge how related the two topics are **for someone studying them**:

- `strong` — studying one keeps running into the other: they are alternatives for the
  same job, one is built on or used by the other, or they are easy to confuse. A
  question that connects them ("when X rather than Y?", "how does X use Y?") would teach
  something neither topic teaches alone;
- `weak` — the same field and some shared vocabulary, nothing more. Two topics about
  the same language or library are usually only this;
- `none` — unrelated.

Prefer `weak` over `strong` when unsure: a strong link earns the pair extra cards, a
weak one is only a line on the map. Give exactly one verdict per pair, by its index.

{LANGUAGE_RULE}"""


def bridge(a_title: str, b_title: str) -> str:
    """Step 9 — bridge cards on a strong edge (§ 6.3)."""
    return f"""The topics "{a_title}" and "{b_title}" are strongly related. Each is
given below with its scope and its facts. Write one or two flashcards that **connect**
them: a question that needs both topics to answer — a contrast, when to choose one over
the other, how one relies on the other, what they share and where they differ.

- every claim in an answer must be supported by the facts given; do not bring in
  knowledge from outside them;
- a card that only one topic is needed to answer is not a bridge — the topics already
  have cards of their own;
- one good card is better than two; return no cards at all if the facts give nothing
  honest to connect;
- the question must not hint at the answer; the answer is short — a sentence or a few
  lines.

{LANGUAGE_RULE}"""
