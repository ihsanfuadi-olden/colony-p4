"""Render a docs/*.md file as one self-contained HTML page for sharing (no external files).

Handles the Markdown these docs use: headings, paragraphs, pipe tables, - and 1. lists,
`code`, **bold**, and \\| inside table cells. Columns headed Gen2 local, Gen2 or P4 get
that product's colour. The Questions section is left out unless --keep-questions.

Usage: python tools/doc_html.py docs/gen2local_gen2_p4_comparison.md [--out file.html] [--keep-questions]
Standard library only.
"""
import argparse
import datetime as dt
import html
import os
import re

PRODUCT_CLASS = {"gen2 local": "g2l", "gen2": "g2", "p4": "p4"}

CSS = """
:root {
  --bg: #f7f7f5; --surface: #ffffff; --text: #1d1d1f; --muted: #5f6368; --border: #e2e2de;
  --row: #fafaf8; --code-bg: #f0efeb; --accent: #2f5d8a;
  --g2l: #2a7f74; --g2: #5b5bd6; --p4: #c2621a;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #141416; --surface: #1c1c1f; --text: #ececee; --muted: #a0a0a8; --border: #2e2e33;
    --row: #202024; --code-bg: #2a2a2f; --accent: #8ab4f8;
    --g2l: #4fbfae; --g2: #9b9bf5; --p4: #f0954f;
  }
}
:root[data-theme="dark"] {
  --bg: #141416; --surface: #1c1c1f; --text: #ececee; --muted: #a0a0a8; --border: #2e2e33;
  --row: #202024; --code-bg: #2a2a2f; --accent: #8ab4f8;
  --g2l: #4fbfae; --g2: #9b9bf5; --p4: #f0954f;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
.page { max-width: 1360px; margin: 0 auto; padding: 32px 24px 64px; display: grid;
        grid-template-columns: 220px minmax(0, 1fr); gap: 40px; }
header { grid-column: 1 / -1; border-bottom: 1px solid var(--border); padding-bottom: 20px; }
h1 { font-size: 28px; line-height: 1.25; margin: 0 0 6px; letter-spacing: -0.01em; }
.meta { color: var(--muted); font-size: 14px; }
.legend { display: flex; flex-wrap: wrap; gap: 16px; margin-top: 12px; font-size: 13px; color: var(--muted); }
.legend span::before { content: ""; display: inline-block; width: 10px; height: 10px; border-radius: 2px;
                       margin-right: 6px; vertical-align: -1px; background: var(--c); }
nav { position: sticky; top: 24px; align-self: start; font-size: 14px; }
nav .label { text-transform: uppercase; letter-spacing: 0.06em; font-size: 11px; color: var(--muted);
             margin-bottom: 8px; }
nav ol { list-style: none; margin: 0; padding: 0; }
nav li { margin: 0; }
nav a { display: block; padding: 4px 8px; border-left: 2px solid var(--border); color: var(--muted);
        text-decoration: none; }
nav a:hover { color: var(--text); border-left-color: var(--accent); }
main { min-width: 0; }
h2 { font-size: 21px; margin: 40px 0 12px; padding-top: 8px; scroll-margin-top: 16px; }
h2:first-child { margin-top: 0; }
h3 { font-size: 16px; margin: 28px 0 8px; }
p, li { max-width: 78ch; }
p { margin: 0 0 12px; }
ul, ol { margin: 0 0 12px; padding-left: 22px; }
li { margin-bottom: 4px; }
code { font: 0.86em/1.4 ui-monospace, "Cascadia Mono", Consolas, Menlo, monospace; background: var(--code-bg);
       padding: 1px 5px; border-radius: 4px; overflow-wrap: anywhere; }
strong { font-weight: 600; }
.table-wrap { overflow-x: auto; margin: 8px 0 20px; border: 1px solid var(--border); border-radius: 8px;
              background: var(--surface); }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { text-align: left; vertical-align: top; padding: 9px 12px; border-bottom: 1px solid var(--border); }
thead th { font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted);
           background: var(--surface); border-bottom: 2px solid var(--border); white-space: nowrap; }
thead th.g2l { color: var(--g2l); border-bottom-color: var(--g2l); }
thead th.g2 { color: var(--g2); border-bottom-color: var(--g2); }
thead th.p4 { color: var(--p4); border-bottom-color: var(--p4); }
tbody tr:nth-child(even) td { background: var(--row); }
tbody tr:last-child td { border-bottom: 0; }
td:first-child { font-weight: 600; min-width: 140px; }
table.cmp td { min-width: 200px; }
table.cmp td:first-child { min-width: 140px; width: 14%; }
@media (max-width: 960px) {
  .page { grid-template-columns: minmax(0, 1fr); gap: 20px; padding: 20px 16px 48px; }
  nav { position: static; }
  nav ol { display: flex; flex-wrap: wrap; gap: 4px 12px; }
  nav a { border-left: 0; padding: 2px 0; }
  h1 { font-size: 23px; }
}
@media print {
  body { background: #fff; font-size: 11px; }
  .page { display: block; max-width: none; padding: 0; }
  nav { display: none; }
  .table-wrap { overflow: visible; border: 0; }
  h2 { break-after: avoid; }
  tr { break-inside: avoid; }
}
"""


def inline(text):
    """`code` and **bold** on one line of Markdown, HTML-escaped."""
    out = []
    for i, part in enumerate(re.split(r"`([^`]*)`", text)):
        part = part.replace("\\|", "|")
        if i % 2:
            out.append(f"<code>{html.escape(part)}</code>")
        else:
            out.append(re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(part)))
    return "".join(out)


def cells(line):
    """Cells of a pipe-table row; \\| is a literal pipe, not a separator."""
    parts = re.split(r"(?<!\\)\|", line.strip())
    return [c.strip() for c in parts[1:-1]]


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def table_html(rows):
    head, body = cells(rows[0]), [cells(r) for r in rows[2:]]
    classes = [PRODUCT_CLASS.get(h.lower(), "") for h in head]
    cmp = sum(1 for c in classes if c) >= 2
    out = ['<div class="table-wrap"><table class="cmp"><thead><tr>' if cmp else
           '<div class="table-wrap"><table><thead><tr>']
    for h, c in zip(head, classes):
        out.append((f'<th class="{c}">' if c else "<th>") + f"{inline(h)}</th>")
    out.append("</tr></thead><tbody>")
    for r in body:
        out.append("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def render(md, skip=("questions",)):
    """(title, toc [(id, text)], body html). Sections whose ## heading is in skip are left out
    (open questions are asked in person, not in a shared page)."""
    lines, kept, dropping = md.splitlines(), [], False
    for line in lines:
        m = re.match(r"(#{1,2})\s+(.*)", line)
        if m:
            dropping = len(m.group(1)) == 2 and m.group(2).strip().lower() in skip
        if not dropping:
            kept.append(line)
    lines = kept
    title, toc, out, para = "", [], [], []

    def flush():
        if para:
            out.append(f"<p>{inline(' '.join(para))}</p>")
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"(#{1,6})\s+(.*)", line)
        if m:
            flush()
            level, text = len(m.group(1)), m.group(2).strip()
            if level == 1 and not title:
                title = text
            elif level == 2:
                hid = slug(text)
                toc.append((hid, text))
                out.append(f'<h2 id="{hid}">{inline(text)}</h2>')
            else:
                out.append(f"<h{level}>{inline(text)}</h{level}>")
            i += 1
        elif line.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append(lines[i])
                i += 1
            out.append(table_html(rows))
        elif re.match(r"(-|\d+\.)\s", line):
            flush()
            tag = "ul" if line.startswith("-") else "ol"
            items = []
            while i < len(lines) and re.match(r"(-|\d+\.)\s", lines[i]):
                items.append(re.sub(r"^(-|\d+\.)\s+", "", lines[i]))
                i += 1
            out.append(f"<{tag}>" + "".join(f"<li>{inline(t)}</li>" for t in items) + f"</{tag}>")
        elif not line.strip():
            flush()
            i += 1
        else:
            para.append(line.strip())
            i += 1
    flush()
    return title, toc, "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("md")
    ap.add_argument("--out", help="default: the .md path with .html")
    ap.add_argument("--keep-questions", action="store_true", help="include the Questions section")
    args = ap.parse_args()
    out_path = args.out or os.path.splitext(args.md)[0] + ".html"

    title, toc, body = render(open(args.md, encoding="utf-8").read(),
                              skip=() if args.keep_questions else ("questions",))
    updated = dt.date.fromtimestamp(os.path.getmtime(args.md)).strftime("%d %b %Y").lstrip("0")
    nav = "".join(f'<li><a href="#{hid}">{inline(t)}</a></li>' for hid, t in toc)
    legend = ('<div class="legend"><span style="--c: var(--g2l)">Gen2 local</span>'
              '<span style="--c: var(--g2)">Gen2</span><span style="--c: var(--p4)">P4</span></div>'
              if "Gen2 local" in body else "")
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="page">
<header><h1>{inline(title)}</h1><div class="meta">Olden Labs, updated {updated}</div>{legend}</header>
<nav><div class="label">Contents</div><ol>{nav}</ol></nav>
<main>
{body}
</main>
</div>
</body>
</html>
"""
    open(out_path, "w", encoding="utf-8", newline="\n").write(page)
    print(f"wrote {out_path} ({len(page) // 1024} KB, {len(toc)} sections)")


if __name__ == "__main__":
    main()
