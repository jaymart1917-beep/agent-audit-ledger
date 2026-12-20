"""Turn the reports' Markdown into HTML for the desktop app's preview.

Only the subset report.py writes: headings, pipe tables, lists, block quotes, fenced code,
paragraphs, inline code, bold and italic. Every piece of text is HTML-escaped and the only
tags are the ones made here, so ledger content (commands, paths, an LLM's narrative) can't
inject markup. No links, images or raw HTML pass through.
"""
from __future__ import annotations

import html
import re

_ESCAPABLE = re.compile(r"\\([!-/:-@\[-`{-~])")          # CommonMark: backslash + ASCII punctuation
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_US = re.compile(r"(?<![\w\\])_(?=\S)(.+?)(?<=\S)_(?!\w)")
_ITALIC_STAR = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_HEADING = re.compile(r"^(#{1,4})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^(`{3,}|~{3,})\s*([\w+-]*)\s*$")
_RESULT_WORDS = {"PASS": "md-pass", "EXCEPTION": "md-exc"}
LONG_CODE = 24


def esc(s: str) -> str:
    return html.escape(s, quote=True)


def _emphasis(text: str) -> str:
    """Escape plain text, then apply bold/italic. Backslash escapes stay literal."""
    keep: list[str] = []

    def hold(m: re.Match) -> str:
        keep.append(m.group(1))
        return f"\ue000{len(keep) - 1}\ue001"

    s = esc(_ESCAPABLE.sub(hold, text.replace("\ue000", "").replace("\ue001", "")))
    s = _BOLD.sub(lambda m: f"<strong>{m.group(1)}</strong>", s)
    s = _ITALIC_US.sub(lambda m: f"<em>{m.group(1)}</em>", s)
    s = _ITALIC_STAR.sub(lambda m: f"<em>{m.group(1)}</em>", s)
    return re.sub("\ue000(\\d+)\ue001", lambda m: esc(keep[int(m.group(1))]), s)


def inline(text: str) -> str:
    """Code spans first (their content is literal), then emphasis on the rest."""
    out, i, n = [], 0, len(text)
    plain_start = 0
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            fence = text[i:j]
            close = re.compile(r"(?<!`)" + fence + r"(?!`)").search(text, j)
            if close:
                out.append(_emphasis(text[plain_start:i]))
                body = text[j:close.start()]
                if len(body) >= 2 and body[0] == " " and body[-1] == " " and body.strip():
                    body = body[1:-1]
                long = ' class="md-long"' if len(body) > LONG_CODE else ""     # paths may wrap anywhere
                out.append(f"<code{long}>{esc(body)}</code>")
                i = plain_start = close.end()
                continue
            i = j
            continue
        if text[i] == "\\":
            i += 2
            continue
        i += 1
    out.append(_emphasis(text[plain_start:]))
    return "".join(out)


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in _CELL_SPLIT.split(s)]


def _cell_html(text: str) -> str:
    h = inline(text)
    for word, cls in _RESULT_WORDS.items():
        h = h.replace(f"<strong>{word}</strong>", f'<strong class="{cls}">{word}</strong>')
    return h


def _slug(text: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "section"
    slug, k = "md-" + base, 2
    while slug in used:
        slug, k = f"md-{base}-{k}", k + 1
    used.add(slug)
    return slug


def render(md: str) -> dict:
    """{"html": ..., "sections": [{"id", "title"}]} for the level-2 headings."""
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    sections: list[dict] = []
    used: set[str] = set()
    i, n = 0, len(lines)
    para: list[str] = []

    def flush_para():
        if para:
            parts = []
            for k, ln in enumerate(para):
                br = ln.endswith("  ") and k < len(para) - 1
                parts.append(inline(ln.strip()) + ("<br>" if br else ""))
            out.append("<p>" + " ".join(parts) + "</p>")
            para.clear()

    while i < n:
        line = lines[i]
        s = line.strip()
        if not s:
            flush_para(); i += 1; continue
        if s.startswith("<!--"):                       # the report's machine marker
            flush_para()
            while i < n and "-->" not in lines[i]:
                i += 1
            i += 1; continue
        m = _FENCE.match(s)
        if m:
            flush_para()
            fence, body = m.group(1), []
            i += 1
            while i < n and not lines[i].strip().startswith(fence):
                body.append(lines[i]); i += 1
            i += 1
            out.append(f'<pre class="md-code"><code>{esc(chr(10).join(body))}</code></pre>')
            continue
        m = _HEADING.match(s)
        if m:
            flush_para()
            level, title = len(m.group(1)), m.group(2)
            if level == 2:
                sid = _slug(title, used)
                sections.append(dict(id=sid, title=re.sub(r"<[^>]+>", "", inline(title))))
                out.append(f'<h2 id="{sid}">{inline(title)}</h2>')
            else:
                out.append(f"<h{level}>{inline(title)}</h{level}>")
            i += 1; continue
        if s.startswith("|") and i + 1 < n and _TABLE_SEP.match(lines[i + 1].strip()):
            flush_para()
            head = _cells(s)
            rows = []
            i += 2
            while i < n and lines[i].strip().startswith("|"):
                rows.append(_cells(lines[i])); i += 1
            th = "".join(f"<th>{_cell_html(c)}</th>" for c in head)
            body = "".join("<tr>" + "".join(f"<td>{_cell_html(c)}</td>" for c in (r + [""] * len(head))[:len(head)])
                           + "</tr>" for r in rows)
            out.append(f'<div class="md-table"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>')
            continue
        if s.startswith(">"):
            flush_para()
            quote = []
            while i < n and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i])); i += 1
            out.append('<blockquote>' + render("\n".join(quote))["html"] + "</blockquote>")
            continue
        if re.match(r"^[-*]\s+", s):
            flush_para()
            items = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]).rstrip()); i += 1
            out.append("<ul>" + "".join(f"<li>{inline(it)}</li>" for it in items) + "</ul>")
            continue
        para.append(line.rstrip("\n"))
        i += 1
    flush_para()
    return dict(html="\n".join(out), sections=sections)
