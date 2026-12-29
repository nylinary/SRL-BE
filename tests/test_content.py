"""Pure-function checks for the card content core: `python tests/test_content.py`.

No database needed — CRUD is covered by the API end-to-end run.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from content import (
    _tidy_bold,  # noqa: E402
    doc_to_markdown, doc_to_text, html_to_doc, markdown_to_doc, render_doc, text_to_doc,
)
from gitbook.render import render_answer, render_inline  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


DOC = {"type": "doc", "content": [
    {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "MVCC"}]},
    {"type": "paragraph", "content": [
        {"type": "text", "text": "Multi", "marks": [{"type": "bold"}]},
        {"type": "text", "text": "version "},
        {"type": "text", "text": "x", "marks": [{"type": "italic"}]},
        {"type": "text", "text": "y", "marks": [{"type": "code"}]},
    ]},
    {"type": "codeBlock", "attrs": {"language": "sql"},
     "content": [{"type": "text", "text": "SELECT xmin FROM t;"}]},
    {"type": "bulletList", "content": [
        {"type": "listItem", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "snapshot"}]}]}]},
    {"type": "blockquote", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "note"}]}]},
]}

print("render_doc (ProseMirror -> HTML)")
html = render_doc(DOC)
check("heading", "<h2>MVCC</h2>" in html)
check("bold mark", "<strong>Multi</strong>" in html)
check("italic mark", "<em>x</em>" in html)
check("inline code mark", "<code>y</code>" in html)
check("code block with language class",
      '<pre><code class="language-sql">SELECT xmin FROM t;</code></pre>' in html, html)
check("bullet list", "<ul><li><p>snapshot</p></li></ul>" in html)
check("blockquote", "<blockquote><p>note</p></blockquote>" in html)

print("render_doc escapes HTML")
danger = {"type": "doc", "content": [
    {"type": "paragraph", "content": [{"type": "text", "text": "<script>alert(1)</script>"}]}]}
out = render_doc(danger)
check("text is escaped, no raw tags", "<script>" not in out and "&lt;script&gt;" in out, out)

print("doc_to_text")
text = doc_to_text(DOC)
check("collects text across nodes", "MVCC" in text and "SELECT xmin" in text and "snapshot" in text)
check("empty doc -> empty text", doc_to_text({"type": "doc", "content": []}) == "")
check("text_to_doc round-trips", doc_to_text(text_to_doc("hello")) == "hello")

print("markdown_to_doc (GitBook import)")
pm = markdown_to_doc("## Title\n\nSome **bold** & `code`.\n\n```python\nprint(1)\n```\n\n- a\n- b\n")
back = render_doc(pm)
check("heading imported", "<h2>Title</h2>" in back, back[:120])
check("bold imported", "<strong>bold</strong>" in back)
check("code fence keeps language", 'class="language-python"' in back)
check("list imported", "<li><p>a</p></li>" in back and "<li><p>b</p></li>" in back)
check("ampersand escaped once", "&amp;" in back and "&amp;amp;" not in back, back)

print("html_to_doc (GitBook import path: render -> HTML -> ProseMirror)")
q_out = render_doc(html_to_doc(render_inline(
    'Что такое <mark style="color:yellow;"><strong><code>MRO</code></strong></mark>?')))
check("no raw/escaped tags leak from the question", "<mark" not in q_out and "&lt;" not in q_out, q_out)
check("mark unwrapped, bold+code kept", "<strong>" in q_out and "<code>" in q_out and "MRO" in q_out, q_out)

a_out = render_doc(html_to_doc(render_answer(
    "## Заголовок\n\nТекст **жир** и `код`.\n\n```python\nprint(1)\n```\n\n- a\n- b\n")))
check("no leaked HTML / directives in the answer", "&lt;" not in a_out and "{%" not in a_out, a_out[:120])
check("heading imported", "<h2>Заголовок</h2>" in a_out)
check("code block keeps language", 'class="language-python"' in a_out and "print(1)" in a_out)
check("marks imported", "<strong>жир</strong>" in a_out and "<code>код</code>" in a_out)
check("list imported", "<li><p>a</p></li>" in a_out and "<li><p>b</p></li>" in a_out)

print("tables (render + parse round-trip, formatting inside cells)")
table_doc = {"type": "doc", "content": [{"type": "table", "content": [
    {"type": "tableRow", "content": [
        {"type": "tableHeader", "attrs": {"colspan": 1, "rowspan": 1, "colwidth": None},
         "content": [{"type": "paragraph", "content": [{"type": "text", "text": "H"}]}]}]},
    {"type": "tableRow", "content": [
        {"type": "tableCell", "attrs": {"colspan": 2, "rowspan": 1, "colwidth": None},
         "content": [{"type": "paragraph", "content": [{"type": "text", "text": "x", "marks": [{"type": "bold"}]}]}]}]},
]}]}
t_html = render_doc(table_doc)
check("table renders header + body", "<table><tbody>" in t_html and "<th><p>H</p></th>" in t_html)
check("bold text inside a cell", "<td colspan=\"2\"><p><strong>x</strong></p></td>" in t_html, t_html)
check("table text is searchable", doc_to_text(table_doc) == "H x")

parsed = html_to_doc("<table><tr><th>A</th></tr><tr><td>y <em>i</em></td></tr></table>")
check("html table -> table node", [n["type"] for n in parsed["content"]] == ["table"])
cell = parsed["content"][0]["content"][1]["content"][0]
check("cell has TipTap attrs", cell["attrs"] == {"colspan": 1, "rowspan": 1, "colwidth": None}, str(cell["attrs"]))
check("cell keeps inline formatting", "<em>i</em>" in render_doc(parsed))

print("\ndoc_to_markdown: marks nest, they do not repeat")
# ProseMirror stores a flat mark list per text node, so one bold run arrives as several
# nodes. Marking each separately emitted `**a****`b`**` — four asterisks, which renders
# as literal asterisks. This is the pipeline's input format, so a mangled run goes
# straight into a prompt.
def para(*nodes):
    return doc_to_markdown({"type": "doc",
                            "content": [{"type": "paragraph", "content": list(nodes)}]})


def t(text, *marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = [m if isinstance(m, dict) else {"type": m} for m in marks]
    return node


check("bold spans a code sub-run",
      para(t("Декоратор с ", "bold"), t("if ... else", "bold", "code")) ==
      "**Декоратор с `if ... else`**",
      para(t("Декоратор с ", "bold"), t("if ... else", "bold", "code")))
check("code nests innermost whatever the stored order",
      para(t("wraps", "code", "bold")) == "**`wraps`**",
      para(t("wraps", "code", "bold")))
check("a split run is one pair of markers",
      para(t("возвращает", "italic"), t(" обёртку", "italic")) == "*возвращает обёртку*",
      para(t("возвращает", "italic"), t(" обёртку", "italic")))
check("a link keeps its href and may hold marks",
      para(t("см. ", {"type": "link", "attrs": {"href": "https://x"}}),
           t("тут", {"type": "link", "attrs": {"href": "https://x"}}, "bold")) ==
      "[см. **тут**](https://x)",
      para(t("см. ", {"type": "link", "attrs": {"href": "https://x"}}),
           t("тут", {"type": "link", "attrs": {"href": "https://x"}}, "bold")))
check("two different links are not merged",
      para(t("A", {"type": "link", "attrs": {"href": "a"}}),
           t("B", {"type": "link", "attrs": {"href": "b"}})) == "[A](a)[B](b)",
      para(t("A", {"type": "link", "attrs": {"href": "a"}}),
           t("B", {"type": "link", "attrs": {"href": "b"}})))
check("a fenced block keeps its newlines",
      "```python\ndef f():\n    pass\n```" in
      doc_to_markdown(markdown_to_doc("```python\ndef f():\n    pass\n```")),
      doc_to_markdown(markdown_to_doc("```python\ndef f():\n    pass\n```")))

print("\na code block inside a numbered list")
CUT = ("1. первый\n2. второй:\n```python\nfor a in x:\n    for b in x:\n\n        ...\n```\n"
       "3. третий\n\nпосле")
cut = markdown_to_doc(CUT)
check("an unindented block stays in its item",
      [n["type"] for n in cut["content"]] == ["orderedList", "paragraph"], str(cut))
items = cut["content"][0]["content"]
check("numbering goes on", len(items) == 3)
check("the block is in the second item",
      [n["type"] for n in items[1]["content"]] == ["paragraph", "codeBlock"])
check("same doc as when it is indented", cut == markdown_to_doc(
    "1. первый\n2. второй:\n   ```python\n   for a in x:\n       for b in x:\n\n           ...\n   ```\n"
    "3. третий\n\nпосле"))
check("survives doc -> markdown -> doc", markdown_to_doc(doc_to_markdown(cut)) == cut,
      doc_to_markdown(cut))
check("several blocks between items", len(markdown_to_doc(
    "1. a\n\n```\nx\n```\n\ntext\n\n- p\n- q\n\n2. b\n\n```\ny\n```\n\n3. c")["content"][0]["content"]) == 3)
again = markdown_to_doc("1. a\n2. b\n\n```\nx\n```\n\n1. c\n2. d")
check("a list that starts over stays separate",
      [n["type"] for n in again["content"]] == ["orderedList", "codeBlock", "orderedList"])
check("a block after the last item stays outside", [n["type"] for n in markdown_to_doc(
    "1. a\n2. b\n\n```\nx\n```\n\nend")["content"]] == ["orderedList", "codeBlock", "paragraph"])
headed = markdown_to_doc("1. a\n\n## H\n\n2. b")
check("a heading ends the list, the number is kept",
      len(headed["content"]) == 3 and '<ol start="2">' in render_doc(headed), render_doc(headed))
check("start survives html and markdown", html_to_doc(render_doc(headed)) == headed
      and markdown_to_doc(doc_to_markdown(headed)) == headed, doc_to_markdown(headed))
check("a number with a full stop is text, not an empty list",
      markdown_to_doc("443.") == {"type": "doc", "content": [
          {"type": "paragraph", "content": [{"type": "text", "text": "443."}]}]})
nested = markdown_to_doc("- a\n  - b\n    - c\n- d")
check("nested lists keep their depth", markdown_to_doc(doc_to_markdown(nested)) == nested,
      doc_to_markdown(nested))

print("\nbold with a space inside the markers (GitBook)")


def bold(md):
    return render_doc(markdown_to_doc(md))


check("closing marker after a space", bold("**Генератор с **`@x` — по флагу") ==
      "<p><strong>Генератор с</strong> <code>@x</code> — по флагу</p>", bold("**Генератор с **`@x` — по флагу"))
check("opening marker before a space", bold("`rows`** (оценка) против **`actual`** (факт).** Да") ==
      "<p><code>rows</code> <strong>(оценка) против</strong> <code>actual</code> <strong>(факт).</strong> Да</p>",
      bold("`rows`** (оценка) против **`actual`** (факт).** Да"))
check("markers pair in order", bold("контракт: **если **`a == b`**, то **`c`") ==
      "<p>контракт: <strong>если</strong> <code>a == b</code><strong>, то</strong> <code>c</code></p>",
      bold("контракт: **если **`a == b`**, то **`c`"))
for same in ("**a** и **b**", "**Декоратор с `if`**", "f(*args, **kwargs)", "**kwargs и **opts", "2 ** 3 ** 4",
             "`**a **`b", "SELECT *", "***x***"):
    check(f"left alone: {same}", _tidy_bold(same) == same, _tidy_bold(same))
check("code blocks are not touched", "**a **b" in bold("```\n**a **b\n```"))

print("\nMarkdown tables")


def md_html(md):
    return render_doc(markdown_to_doc(md))


def rows(md):
    """The cells of the first table as HTML: ``[["head", …], ["cell", …], …]``."""
    table = next(n for n in markdown_to_doc(md)["content"] if n["type"] == "table")
    return [["".join(render_doc(cell)[3:-4]) for cell in row["content"]] for row in table["content"]]


def types(md):
    return [n["type"] for n in markdown_to_doc(md)["content"]]


def table(*lines, rule="| --- | --- |"):
    return "\n".join([lines[0], rule, *lines[1:]])


check("a table", md_html(table("| Город | Код |", "| **Рим** | `FCO` |")) ==
      "<table><tbody><tr><th><p>Город</p></th><th><p>Код</p></th></tr>"
      "<tr><td><p><strong>Рим</strong></p></td><td><p><code>FCO</code></p></td></tr></tbody></table>",
      md_html(table("| Город | Код |", "| **Рим** | `FCO` |")))
check("cells have TipTap attrs", markdown_to_doc(table("| a | b |"))["content"][0]["content"][0]["content"][0]
      == {"type": "tableHeader", "attrs": {"colspan": 1, "rowspan": 1, "colwidth": None},
          "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a"}]}]})
check("text around it, no blank lines", types(table("До:\n| a | b |", "| 1 | 2 |", "После")) ==
      ["paragraph", "table", "paragraph"], str(types(table("До:\n| a | b |", "| 1 | 2 |", "После"))))
check("a blank line ends it", types(table("| a | b |", "| 1 | 2 |", "", "| c |")) == ["table", "paragraph"])
check("an empty corner", rows(table("| | A | B |", "| x | 1 | |", rule="|---|---|---|")) ==
      [["", "A", "B"], ["x", "1", ""]])
check("no outer pipes", rows("a | b\n--- | ---\n1 | 2\nконец") == [["a", "b"], ["1", "2"]])
check("alignment marks are accepted", rows(table("|a|b|", "|1|2|", rule="|:--|:-:|")) == [["a", "b"], ["1", "2"]])
check("one column", rows("| a |\n|---|\n| 1 |") == [["a"], ["1"]])
check("a header alone", rows("| a | b |\n|---|---|") == [["a", "b"]])
check("Windows line ends", rows("| a | b |\r\n|---|---|\r\n| 1 | 2 |\r\n") == [["a", "b"], ["1", "2"]])

check("a pipe in code does not cut the cell", rows(table("| Тип | `x | y` |", "| `int | str` | 1 |")) ==
      [["Тип", "<code>x | y</code>"], ["<code>int | str</code>", "1"]])
check("an escaped pipe, in code too", rows(table("| a \\| b | c |", "| `x \\| y` | 1 |")) ==
      [["a | b", "c"], ["<code>x | y</code>", "1"]])
check("unless only cutting inside code gives the columns", rows(table("| a | b |", "| 5` | 7` |")) ==
      [["a", "b"], ["5`", "7`"]])
check("a missing cell is empty", rows(table("| a | b |", "| 1 |")) == [["a", "b"], ["1", ""]])
check("an extra cell joins the last one", rows(table("| a | b |", "| 1 | 2 | 3 |")) == [["a", "b"], ["1", "2 | 3"]])
check("GitBook bold in a cell", rows(table("| **a **`b` | c |")) == [["<strong>a</strong> <code>b</code>", "c"]])
check("an empty cell has no empty text node, which TipTap refuses",
      markdown_to_doc(table("| | b |"))["content"][0]["content"][0]["content"][0]["content"]
      == [{"type": "paragraph", "content": []}])
check("<br> breaks the line in a cell", rows(table("| a | b |", "| 1<br>2 | `<br>` |"))[1] ==
      ["1<br>2", "<code>&lt;br&gt;</code>"])
check("<br> stays text elsewhere", md_html("Что делает <br>?") == "<p>Что делает &lt;br&gt;?</p>")

inside = markdown_to_doc("1. раз:\n\n   | a | b |\n   |---|---|\n   | 1 | 2 |\n\n2. два")
check("inside a list item", [n["type"] for n in inside["content"][0]["content"][0]["content"]] ==
      ["paragraph", "table"], str(inside))
check("not indented under its number, it stays in the item", markdown_to_doc(
    "1. раз:\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n2. два") == inside)
check("inside a quote", md_html("> | a |\n> |---|\n> | 1 |").startswith("<blockquote><table>"))

check("pipes in a sentence are text", types("Или a | b, или `c | d`.") == ["paragraph"])
check("a line under a sentence with a pipe is a heading", types("a | b\n---") == ["heading"])
check("a rule with another number of cells is text", types("| a | b |\n|---|") == ["paragraph"])
check("a table in a code block is code", types("```\n| a | b |\n|---|---|\n```") == ["codeBlock"])

for name, md in {
    "plain": table("| | `x \\| y` |", "| **a** b | 1<br>2 |"),
    "in a list": "- a\n\n  | a | b |\n  |---|---|\n  | 1 | |\n- b",
}.items():
    tdoc = markdown_to_doc(md)
    check(f"survives html, {name}", html_to_doc(render_doc(tdoc)) == tdoc, render_doc(tdoc))
    check(f"survives markdown, {name}", markdown_to_doc(doc_to_markdown(tdoc)) == tdoc, doc_to_markdown(tdoc))
check("a broken line does not glue words in search", doc_to_text(markdown_to_doc(
    table("| a | b |", "| раз<br>два | 3 |"))) == "a b раз два 3")

print("\nPictures and diagrams")
SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">\n<title>Брокер &amp; "диск"</title>\n\n'
       '<rect width="5" height="5" fill="$accent" stroke="$nope"/></svg>')
ddoc = markdown_to_doc(f"До\n\n```diagram\n{SVG}\n```\n\nпосле")
dhtml = render_doc(ddoc)
check("a diagram is a picture", '<img class="diagram" src="data:image/svg+xml,' in dhtml and "<pre>" not in dhtml, dhtml)
from urllib.parse import unquote  # noqa: E402
drawn = unquote(dhtml.split('svg+xml,')[1].split('" alt')[0])
check("its colours have a fallback for a browser", 'fill="var(--accent,#7c4dff)"' in drawn, drawn)
check("an unknown colour name is left alone", 'stroke="$nope"' in drawn)
check("its title is the picture's description", 'alt="Брокер &amp; &quot;диск&quot;"' in dhtml, dhtml)
check("search sees the title, not the source", doc_to_text(ddoc) == 'До Брокер & "диск" после', doc_to_text(ddoc))
check("survives markdown", markdown_to_doc(doc_to_markdown(ddoc)) == ddoc, doc_to_markdown(ddoc))
for name, bad in {"broken": "<svg", "no namespace": "<svg/>", "with a doctype": "<!DOCTYPE x>" + SVG,
                  "not svg": "a -> b"}.items():
    check(f"a diagram {name} shows as code", md_html(f"```diagram\n{bad}\n```").startswith("<pre>"))
check("svg in another code block stays code", md_html(f"```xml\n{SVG}\n```").startswith("<pre>"))

pic = markdown_to_doc("Вот ![схема `x`](https://e.org/a.png) тут")
check("a picture by its address", render_doc(pic) ==
      '<p>Вот <img src="https://e.org/a.png" alt="схема x"> тут</p>', render_doc(pic))
check("a picture survives markdown", "![схема x](https://e.org/a.png)" in doc_to_markdown(pic), doc_to_markdown(pic))
check("an answer that is only a picture is an answer", doc_to_text(markdown_to_doc("![a](/b.png)")) == "a")

print()
if failures:
    print(f"{len(failures)} check(s) failed")
    sys.exit(1)
print("all content-core checks passed")
