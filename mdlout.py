#!/usr/bin/env python3
"""mdlout - Markdown to Lout converter.

Converts Markdown to Lout, then renders to HTML (via Lout's SVG back end)
or to PDF (via Lout's PostScript back end + ps2pdf).

Usage:
    ./mdlout input.md                    # produces input.html (default)
    ./mdlout input.md --format=pdf       # produces input.pdf
    ./mdlout input.md -o out.html        # custom output path
    ./mdlout input.md --lout-only        # print Lout source to stdout
    ./mdlout input.md --ps               # stop at PostScript (input.ps)
"""

from __future__ import annotations

import argparse
import base64
import io
import mimetypes
import os
import pathlib
import re
import html.parser as _html_parser
import shlex
import shutil
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path


VERSION = "0.3.0"


# ---------------------------------------------------------------------------
# Lout special-character escaping
# ---------------------------------------------------------------------------

# Characters special in Lout: { } @ / | \ & # " ^ ~
_LOUT_SPECIAL = re.compile(r'([{}@/|\\&#"^~])')


def lout_escape(text: str) -> str:
    """Escape characters that are special to Lout.

    Each special char c becomes "c" (Lout's quoting mechanism).
    Double-quote and backslash need an extra layer because '\\' is the
    in-string escape character: '"' -> '"\\""' and '\\' -> '"\\\\"'.
    """
    def _repl(m: re.Match) -> str:
        ch = m.group(1)
        if ch == '"':
            return '"\\""'
        if ch == '\\':
            return '"\\\\"'
        return f'"{ch}"'
    return _LOUT_SPECIAL.sub(_repl, text)


_LONG_WORD = re.compile(r'\S{31,}')


def _breakable_url(escaped: str) -> str:
    """An address (escaped for Lout) may break after each / _ - . ? = , and &: one longer than its column (a
    SharePoint path of underscores) was printed over the text beside it."""
    return re.sub(r'("/"|"&"|[_.?=,-])(?=\S)', r'\1 &0p ', escaped)


def _breakable(escaped: str) -> str:
    """A long word (a bare address, a path) may break after each slash: Lout cannot break a word, and one wider than
    the column is squeezed until its letters print over the text beside it. Only the escaped text's own slashes
    ("/") and commas get the zero-width gap; a <br/> tag, mended after this, is left whole."""
    return _LONG_WORD.sub(lambda m: re.sub(r'(,|"/")(?=\S)', r'\1 &0p ', m.group(0)) if '<br' not in m.group(0) else m.group(0), escaped)


# ---------------------------------------------------------------------------
# Inline Markdown → Lout conversion
# ---------------------------------------------------------------------------
# Strategy: process all markdown formatting spans recursively, converting
# each span's inner text. Only leaf text (no more markdown markers) gets
# lout_escape'd. Protected spans (code, links, images) are extracted first
# into placeholders to prevent their content from being parsed as markdown.

_PH_PREFIX = '\x00PH'
_ph_counter = 0
_ph_store: dict[str, str] = {}

# Global tracker: set to True by any feature that requires the svgmacros
# include (inline math, display math, ABC blocks, raw SVG blocks, SVG image
# refs). Read by _generate_preamble().
_needs_svgmacros: bool = False


# ---------------------------------------------------------------------------
# Citation, figure, and table cross-reference registries
# ---------------------------------------------------------------------------
# These are populated by a pre-pass over the markdown before block parsing
# and read by convert_inline / generate_lout. Cleared at the start of every
# top-level conversion via _reset_xref_state().

# Maps citation key -> sequence number (1-based, first-appearance order)
_cite_order: dict[str, int] = {}
# Maps citation key -> bibliography body markdown string (None if no entry)
_cite_bib: dict[str, str] = {}
# Format ('numeric' or 'alpha'): numeric -> "1", alpha -> "a"
_cite_format: str = 'numeric'

# Maps fig:label -> assigned label string (e.g. "1" or "2.3")
_fig_labels: dict[str, str] = {}
# Maps tab:label -> assigned label string
_tab_labels: dict[str, str] = {}

# Pandoc-style footnotes: [^label] inline ref + [^label]: body definition.
# `_fn_order` records first-appearance order of each label so the rendered
# number matches the position the reader first encounters the ref. `_fn_defs`
# stores the body (markdown) so we can emit it next to the reference (Lout
# @FootNote) and as an HTML footnotes section.
_fn_order: dict[str, int] = {}
_fn_defs: dict[str, str] = {}

# HTML mode capture state.
#   _html_headings:   (level, text, anchor) for every markdown heading, in
#                     document order. Anchors are slugified + deduped. Used
#                     to build the TOC <ul> and the hidden <h1 id="..."> anchor
#                     elements that the scaffold injects above the SVG.
#   _html_toc_requested:
#                     True if [TOC] appeared anywhere in the document; the
#                     scaffold uses this to decide whether to render the
#                     <nav class="toc"> block.
_html_headings: list[tuple[int, str, str]] = []
_html_toc_requested: bool = False

# Alt text for every markdown image / @SVGFile / @IncludeGraphic emitted in
# this build, in document order. Lout's SVG back end produces opaque graphics
# that don't surface their source path or alt text; we keep the markdown
# `![alt](url)` text here so the HTML scaffold can announce them to screen
# readers via a visually-hidden landmark list (one <figure role="img"
# aria-label="..."> per entry).
_html_image_alts: list[tuple[str, str]] = []  # (alt, url)

# Output format the current build targets. Set by _build_once before
# generate_lout runs. Read by code paths that need to emit HTML-specific
# markers (e.g. footnote refs, TOC placeholders) into the Lout stream.
_output_format: str = 'pdf'

# Whether highlight.js syntax highlighting is wired into the HTML output.
# Off when --no-highlight is passed or no code blocks have a language hint.
_highlight_enabled: bool = True
# Set of code-block languages encountered so we know whether to bother
# loading highlight.js at all. Populated by _block_to_lout in HTML mode.
_highlight_langs: set[str] = set()

# True when at least one ```mermaid fence appeared in the document. Read by
# the HTML scaffold to decide whether to inject the mermaid.js engine.
# Cleared by _reset_xref_state at the start of every build.
_has_mermaid: bool = False


def _reset_xref_state() -> None:
    _cite_order.clear()
    _cite_bib.clear()
    _fig_labels.clear()
    _tab_labels.clear()
    _fn_order.clear()
    _fn_defs.clear()
    _html_headings.clear()
    _highlight_langs.clear()
    _html_image_alts.clear()
    global _cite_format, _html_toc_requested, _has_mermaid, _mermaid_floats
    _cite_format = 'numeric'
    _html_toc_requested = False
    _has_mermaid = False
    _mermaid_floats = False


def _cite_render_number(n: int) -> str:
    """Render a 1-based citation number per the configured format."""
    if _cite_format == 'alpha':
        # 1 -> a, 2 -> b, ... 26 -> z, 27 -> aa, etc.
        s = ''
        x = n
        while x > 0:
            x, r = divmod(x - 1, 26)
            s = chr(ord('a') + r) + s
        return s
    return str(n)


# Patterns for citation pre-scanning. Inline cite: [@key] or [@key, locator].
# Bibliography entry (whole line): [@key]: text...
_CITE_BIB_RE = re.compile(r'^\s*\[@([A-Za-z0-9_][A-Za-z0-9_-]*)\]:\s*(.*)$')
_CITE_INLINE_RE = re.compile(r'\[@([A-Za-z0-9_][A-Za-z0-9_-]*)(?:,\s*([^\]]+))?\]')

# Pandoc-style footnotes.
#   - Inline ref:  [^label]   (label = word chars; numeric like ^1 also works)
#   - Definition:  [^label]: body text on this line
# The inline regex deliberately excludes the colon that starts a definition
# so a line like "[^1]: foo" is parsed as a def, not a ref.
_FN_DEF_RE = re.compile(r'^\s*\[\^([A-Za-z0-9_][A-Za-z0-9_-]*)\]:\s*(.*)$')
_FN_INLINE_RE = re.compile(r'\[\^([A-Za-z0-9_][A-Za-z0-9_-]*)\](?!:)')


_SLUG_STRIP_RE = re.compile(r'[^a-z0-9\s-]')
_SLUG_SPACE_RE = re.compile(r'[\s_]+')


def _slugify(text: str) -> str:
    """Markdown-style heading slug: lowercase, non-alnum dropped, runs of
    whitespace/underscores collapsed to a single hyphen. Empty falls back
    to 'section'."""
    s = text.lower()
    s = _SLUG_STRIP_RE.sub('', s)
    s = _SLUG_SPACE_RE.sub('-', s).strip('-')
    return s or 'section'


def _strip_md_inline(text: str) -> str:
    """Quick pass to strip markdown inline markers from heading text so the
    HTML TOC and ids reflect rendered text, not raw markup."""
    s = re.sub(r'`([^`]+)`', r'\1', text)
    s = re.sub(r'\*\*\*(.+?)\*\*\*', r'\1', s)
    s = re.sub(r'\*\*(.+?)\*\*', r'\1', s)
    s = re.sub(r'\*(.+?)\*', r'\1', s)
    s = re.sub(r'__(.+?)__', r'\1', s)
    s = re.sub(r'_(.+?)_', r'\1', s)
    s = re.sub(r'~~(.+?)~~', r'\1', s)
    s = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', s)
    return s.strip()


def _scan_html_headings(blocks: list[Block]) -> None:
    """Walk parsed blocks once to record (level, text, anchor) for headings.

    Anchors are deduped by appending -2, -3, ... to repeats. Also flips
    _html_toc_requested if any [TOC] block is present.
    """
    global _html_toc_requested
    seen: dict[str, int] = {}
    for b in blocks:
        if b.type == BlockType.TOC:
            _html_toc_requested = True
            continue
        if b.type != BlockType.HEADING:
            continue
        text = _strip_md_inline(b.content)
        base = _slugify(text)
        n = seen.get(base, 0)
        anchor = base if n == 0 else f'{base}-{n + 1}'
        seen[base] = n + 1
        _html_headings.append((b.level, text, anchor))


def _scan_footnotes(md_text: str) -> str:
    """Pre-scan for [^label] refs and [^label]: defs.

    Records first-appearance order in _fn_order and stores bodies in _fn_defs.
    Strips definition lines from the markdown (they'll be re-emitted as the
    HTML footnotes section / are inlined at the Lout reference site).
    """
    out_lines: list[str] = []
    for line in md_text.split('\n'):
        m = _FN_DEF_RE.match(line)
        if m:
            _fn_defs[m.group(1)] = m.group(2).rstrip()
            continue
        for fm in _FN_INLINE_RE.finditer(line):
            lbl = fm.group(1)
            if lbl not in _fn_order:
                _fn_order[lbl] = len(_fn_order) + 1
        out_lines.append(line)
    return '\n'.join(out_lines)


def _scan_citations(md_text: str) -> str:
    """Pre-scan markdown for [@key] cites and [@key]: bibliography entries.

    Side effects:
      - populates _cite_order with first-appearance order of inline cites
      - populates _cite_bib with key -> body for explicit bib entries
    Returns markdown with bibliography lines stripped out (we re-emit them
    later, in cite-order, under the References/Bibliography section). The
    inline [@key] tokens are left in place; convert_inline turns them into
    the rendered number / fallback.
    """
    out_lines: list[str] = []
    for line in md_text.split('\n'):
        m = _CITE_BIB_RE.match(line)
        if m:
            key = m.group(1)
            body = m.group(2).rstrip()
            _cite_bib[key] = body
            # Drop the line entirely; rendering happens via the bib block.
            continue
        # Record inline cite order (first appearance wins).
        for cm in _CITE_INLINE_RE.finditer(line):
            ck = cm.group(1)
            if ck not in _cite_order:
                _cite_order[ck] = len(_cite_order) + 1
        out_lines.append(line)
    return '\n'.join(out_lines)


# Figure label tag: appears immediately after a markdown image, e.g.
#   ![cap](url){#fig:label}
# We only support the leading anchor form (no extra attrs).
_FIG_LABEL_TAG_RE = re.compile(r'\{#(fig:[A-Za-z0-9_-]+)\}')
# Image-with-label pattern: ![alt](url){#fig:label}
_IMG_WITH_LABEL_RE = re.compile(
    r'!\[([^\]]*)\]\(([^)]+)\)\s*\{#(fig:[A-Za-z0-9_-]+)\}'
)
# Table label tag: stand-alone line after a pipe table, e.g. [#tab:label]
_TAB_LABEL_LINE_RE = re.compile(r'^\s*\[#(tab:[A-Za-z0-9_-]+)\]\s*$')


def _scan_fig_tab_labels(md_text: str, doc_type: str) -> None:
    """Walk markdown once to assign figure / table numbers.

    For type='report' or 'book' we prefix the chapter / section-1 counter:
    Figure 2.3 = third figure within the second top-level # heading.
    For other doc types numbers are flat (Figure 1, Figure 2, ...).
    """
    is_sectioned = doc_type in ('report', 'book')
    section_counter = 0
    fig_counter = 0  # in-section count when sectioned, global otherwise
    tab_counter = 0

    lines = md_text.split('\n')
    in_fence = False
    fence_marker = ''
    for raw in lines:
        line = raw.rstrip('\n')
        stripped = line.strip()
        # Track fenced code blocks so labels inside them aren't picked up.
        if not in_fence:
            fm = _FENCED_START_RE.match(stripped) if _indent_level(line) < 4 else None
            if fm:
                in_fence = True
                fence_marker = fm.group(1)[0]
                continue
        else:
            if stripped and stripped[0] == fence_marker and set(stripped) == {fence_marker} and len(stripped) >= 3:
                in_fence = False
            continue

        # Top-level heading bumps the section counter and resets per-section.
        hm = _HEADING_RE.match(stripped)
        if hm and len(hm.group(1)) == 1 and is_sectioned:
            section_counter += 1
            fig_counter = 0
            tab_counter = 0
            continue

        # Figure labels — count every image-with-label occurrence on the line.
        for fm2 in _IMG_WITH_LABEL_RE.finditer(line):
            label = fm2.group(3)
            fig_counter += 1
            if is_sectioned and section_counter > 0:
                _fig_labels[label] = f'{section_counter}.{fig_counter}'
            else:
                _fig_labels[label] = str(fig_counter)

        # Table label: a [#tab:label] line directly after the pipe table.
        tm = _TAB_LABEL_LINE_RE.match(line)
        if tm:
            label = tm.group(1)
            tab_counter += 1
            if is_sectioned and section_counter > 0:
                _tab_labels[label] = f'{section_counter}.{tab_counter}'
            else:
                _tab_labels[label] = str(tab_counter)


# Cross-ref pattern in inline text: @fig:label or @tab:label.
# Trailing punctuation (.,;:!?) is excluded from the label so "see @fig:x."
# leaves the period intact.
_XREF_RE = re.compile(r'@((?:fig|tab):[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*)')


def _lout_string_encode(body: str) -> str:
    """Encode an arbitrary string as the body of a Lout "..." literal.

    Lout's lexer:
      - bans literal newlines inside quoted strings (treated as unterminated);
      - treats `\\` as escape: `\\NNN` is octal, anything else is literal.

    So to embed a backslash we double it, a double-quote is `\\"`, and a
    newline becomes `\\012` (octal LF). The encoded body is what goes
    *between* the surrounding double quotes.
    """
    out = []
    for ch in body:
        if ch == '\\':
            out.append('\\\\')
        elif ch == '"':
            out.append('\\"')
        elif ch == '\n':
            out.append('\\012')
        elif ch == '\r':
            out.append('\\015')
        else:
            out.append(ch)
    # Lout stores a word of at most 2047 bytes (MAX_WORD): a longer literal (a big mermaid or SVG block) is a fatal
    # "word is too long". It is cut into literals of at most 1500 bytes joined by a gap of zero ("a" &0i "b", the
    # second on a line of its own, as Lout reads lines of at most 2047 bytes): the same text out.
    pieces, n = [], 0
    for e in out:
        if n + len(e) > 1500:
            pieces.append('" &0i\n"')
            n = 0
        pieces.append(e)
        n += len(e)
    return ''.join(pieces)


def _ph_put(lout_content: str) -> str:
    """Store Lout content and return a placeholder token."""
    global _ph_counter
    key = f'{_PH_PREFIX}{_ph_counter}\x00'
    _ph_counter += 1
    _ph_store[key] = lout_content
    return key


def _ph_restore(text: str) -> str:
    """Replace all placeholder tokens with their stored Lout content.

    Placeholders are stored in creation order. When a recursive call inside
    an inline span (e.g. ``***x***`` or ``**a *b* c**``) builds a placeholder
    whose stored value itself references earlier placeholders, we must
    substitute outer (later-created) placeholders first so the inner ones
    reappear in ``text`` and can be replaced on subsequent iterations.

    A simple way to guarantee that is to iterate in reverse insertion order:
    a later placeholder's value can only reference *earlier* placeholders
    (they had to exist at the time it was constructed), so by the time we
    reach an earlier key all of its references have been expanded into the
    working text. As a defensive backstop we also loop until the text is
    stable, in case future code introduces forward references.
    """
    while True:
        before = text
        for key, val in reversed(_ph_store.items()):
            text = text.replace(key, val)
        if text == before:
            return text


def _ph_reset() -> None:
    global _ph_counter
    _ph_counter = 0
    _ph_store.clear()


_IMAGE_BASE = ['.']      # the directory a document's relative picture paths are read from (the input's)
_IMAGE_SAID: set = set()


def _image_unusable(url: str) -> str:
    """Why a picture cannot be drawn ('' when it can): a file that is not there (a document converted from Word
    without its media folder), or a Windows metafile (EMF/WMF), which neither back end reads. Said once on stderr;
    the page shows the reason in its place instead of Lout's "EPS file ignored"."""
    u = url.strip().strip('<>')
    if re.match(r'(?i)^(?:[a-z][a-z0-9+.-]*:|#)', u):
        return ''
    path = urllib.parse.unquote(u.split('#')[0].split('?')[0])
    why = ''
    if path.lower().endswith(('.emf', '.wmf')):
        why = 'picture %s: a Windows metafile, not shown' % os.path.basename(path)
    elif not os.path.isfile(os.path.join(_IMAGE_BASE[0], path)):
        why = 'picture %s not found' % path
    if why and why not in _IMAGE_SAID:
        _IMAGE_SAID.add(why)
        print('  ' + why, file=sys.stderr)
    return why


def convert_inline(text: str) -> str:
    """Convert a line of Markdown inline formatting to Lout markup."""
    _ph_reset()
    result = _convert_inline_inner(text)
    return _ph_restore(result)


def _convert_inline_inner(text: str) -> str:
    """Recursive inner conversion — processes markdown spans and escapes leaf text."""
    result = text

    # Phase 1: Extract protected spans (order matters)

    # Inline code FIRST — before math/links/images so that `$...$` inside
    # backticks survives as literal code, and so an inline math expression
    # containing brackets doesn't trigger image/link parsing.
    result = re.sub(
        r'`([^`]+)`',
        lambda m: _ph_put('@F { ' + lout_escape(m.group(1)) + ' }'),
        result,
    )

    # Inline math: \(...\) — body is passed verbatim into @Math as a Lout
    # string. We escape backslashes and double quotes so the body survives
    # Lout's lexer (KaTeX sees the un-doubled backslashes when reading).
    def _math_paren_repl(m: re.Match) -> str:
        body = m.group(1)
        global _needs_svgmacros
        _needs_svgmacros = True
        return _ph_put('@Math { "' + _lout_string_encode(body) + '" }')
    # (a paragraph that opens with an escaped enumerator, "\(a\) National Institute...", as pandoc writes Word's
    # "(a)": parentheses, not maths)
    result = re.sub(r'^(\s*)\\\(([A-Za-z0-9]{1,4})\\\)(?=\s)', lambda m: m.group(1) + _ph_put('(' + lout_escape(m.group(2)) + ')'), result)
    result = re.sub(r'\\\((.+?)\\\)', _math_paren_repl, result, flags=re.DOTALL)

    # Inline math: $...$ — single-dollar pairs. Avoid $$..$$ adjacency, and
    # only match when the content is on one line.
    def _math_dollar_repl(m: re.Match) -> str:
        body = m.group(1)
        global _needs_svgmacros
        _needs_svgmacros = True
        return _ph_put('@Math { "' + _lout_string_encode(body) + '" }')
    result = re.sub(
        # pandoc's rule: the opening $ is followed by a non-space, the closing $ follows a non-space and is not
        # followed by a digit, so "$185,000 and $265,000" stays two dollar amounts.
        r'(?<![\$\\])\$(?![\$\s])([^\$\n]*?[^\$\s\\])\$(?![\$\d])',
        _math_dollar_repl,
        result,
    )

    # Backslash escapes: \@ \* \_ \` \\ etc.
    result = re.sub(
        r'\\([\\`*_{}[\]()#+\-.!~@|>])',
        lambda m: _ph_put(lout_escape(m.group(1))),
        result,
    )

    # Images-with-label: ![caption](url){#fig:label} — auto-numbered figure.
    # We render a centred display containing the image followed by a
    # caption line "Figure N. <caption>".
    def _labelled_image_repl(m: re.Match) -> str:
        alt = m.group(1)
        url = m.group(2)
        label = m.group(3)
        num = _fig_labels.get(label, '?')
        gone = _image_unusable(url)
        global _needs_svgmacros
        # Record alt text for HTML a11y annotation. The visible caption is
        # already rendered by Lout below; this list feeds the scaffold's
        # hidden <figure role="img" aria-label> sidecar (screen readers).
        _html_image_alts.append((alt or f'Figure {num}', url))
        if gone:
            graphic = f'@I {{ ({lout_escape(gone)}) }}'
        elif url.lower().endswith('.svg'):
            _needs_svgmacros = True
            graphic = f'@SVGFile {{ "{url}" }}'
        else:
            graphic = f'@IncludeGraphic {{ "{url}" }}'
        cap_inner = _convert_inline_inner(alt) if alt else ''
        cap = (
            f'@CentredDisplay {{ {graphic} }}\n'
            f'@CentredDisplay @B {{ Figure {num}. }} {cap_inner}'
        )
        return _ph_put(cap)
    result = _IMG_WITH_LABEL_RE.sub(_labelled_image_repl, result)

    # Images: ![alt](url) — SVG files get routed through @SVGFile (the SVG
    # back-end inlines the file's contents verbatim); everything else falls
    # back to @IncludeGraphic.
    def _image_repl(m: re.Match) -> str:
        alt = m.group(1)
        url = m.group(2)
        gone = _image_unusable(url)
        if gone:
            return _ph_put(_convert_inline_inner(alt) + ' ' if alt else '') + _ph_put(f'@I {{ ({lout_escape(gone)}) }}')
        global _needs_svgmacros
        # Capture alt for HTML a11y; Lout's SVG back end doesn't propagate
        # this so we surface it through a hidden landmark in the scaffold.
        _html_image_alts.append((alt or url, url))
        if url.lower().endswith('.svg'):
            _needs_svgmacros = True
            return _ph_put(f'@SVGFile {{ "{url}" }}')
        return _ph_put(f'@IncludeGraphic {{ "{url}" }}')
    result = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', _image_repl, result)

    # Pandoc-style citations: [@key] or [@key, locator]. We replace with a
    # superscripted number rendered per _cite_format. If the cite key has
    # no bibliography entry we still number it (the bib block falls back to
    # the cite key in brackets).
    def _cite_repl(m: re.Match) -> str:
        key = m.group(1)
        n = _cite_order.get(key)
        if n is None:
            # Defensive — _scan_citations should have already registered it.
            n = len(_cite_order) + 1
            _cite_order[key] = n
        label = _cite_render_number(n)
        # Numbered superscript: "[1]" raised. Lout's @Sup raises its left arg.
        rendered = '{ "[' + label + ']" } @Sup {}'
        return _ph_put(rendered)
    result = _CITE_INLINE_RE.sub(_cite_repl, result)

    # Cross-references: @fig:label / @tab:label resolved to the assigned
    # number. Unresolved refs render as the literal token so authors notice.
    def _xref_repl(m: re.Match) -> str:
        key = m.group(1)
        if key.startswith('fig:'):
            return _ph_put(_fig_labels.get(key, '?'))
        if key.startswith('tab:'):
            return _ph_put(_tab_labels.get(key, '?'))
        return m.group(0)
    result = _XREF_RE.sub(_xref_repl, result)

    # Pandoc-style footnote refs: [^label]. PDF mode emits a Lout @FootNote
    # so Lout handles page-bottom placement; HTML mode emits only a numbered
    # superscript (the footnotes section is appended once at end-of-doc) so
    # the HTML post-processor can wrap markers in <a> links.
    def _fn_repl(m: re.Match) -> str:
        lbl = m.group(1)
        n = _fn_order.get(lbl)
        if n is None:
            n = len(_fn_order) + 1
            _fn_order[lbl] = n
        if _output_format == 'html':
            return _ph_put(f'{{ "[{n}]" }} @Sup {{}}')
        body_md = _fn_defs.get(lbl, f'[^{lbl}]')
        body_lout = _convert_inline_inner(body_md)
        return _ph_put(
            f'{{ "[{n}]" }} @Sup {{}} @FootNote {{ {body_lout} }}'
        )
    result = _FN_INLINE_RE.sub(_fn_repl, result)

    # Links: [text](url)
    def _link_repl(m: re.Match) -> str:
        link_text = _convert_inline_inner(m.group(1))
        url = m.group(2)
        if url.strip().startswith('#'):
            # a place in this document (a Word table of contents): its text; a footnote saying "#scope" helps nobody
            return _ph_put(link_text)
        if _IN_TABLE_CELL[0]:
            # a footnote cannot leave a table (Lout: "object too high for 0.0c space"), and an address in a narrow
            # column is squeezed over its neighbours: the text with a number, the addresses listed under the table
            _TABLE_LINKS.append(url)
            return _ph_put(f'{link_text} [{len(_TABLE_LINKS)}]')
        return _ph_put(f'{link_text} @FootNote {{ @F {{ {_breakable_url(lout_escape(url))} }} }}')
    result = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', _link_repl, result)

    # Phase 2: Convert formatting spans (extract into placeholders so the
    # delimiters don't get escaped and the inner text is recursively processed)

    # Bold+italic: ***text***
    result = re.sub(
        r'\*\*\*(.+?)\*\*\*',
        lambda m: _ph_put('@BI { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )
    result = re.sub(
        r'___(.+?)___',
        lambda m: _ph_put('@BI { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )

    # Bold: **text**
    result = re.sub(
        r'\*\*(.+?)\*\*',
        lambda m: _ph_put('@B { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )
    result = re.sub(
        r'__(.+?)__',
        lambda m: _ph_put('@B { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )

    # Italic: *text*
    result = re.sub(
        r'(?<![*\w])\*([^*]+?)\*(?![*\w])',
        lambda m: _ph_put('@I { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )
    result = re.sub(
        r'(?<!\w)_([^_]+?)_(?!\w)',
        lambda m: _ph_put('@I { ' + _convert_inline_inner(m.group(1)) + ' }'),
        result,
    )

    # Strikethrough: ~~text~~ — draw a horizontal rule through the text
    result = re.sub(
        r'~~(.+?)~~',
        lambda m: _ph_put(
            '{ "0 ymark moveto xsize ymark lineto stroke" } @Graphic @OneCol { '
            + _convert_inline_inner(m.group(1)) + ' }'
        ),
        result,
    )

    # Superscript: ^text^
    result = re.sub(
        r'\^([^^]+)\^',
        lambda m: _ph_put('{ ' + _convert_inline_inner(m.group(1)) + ' } @Sup {}'),
        result,
    )

    # Phase 3: Escape remaining plain text (everything not inside a placeholder)
    parts = re.split(f'({re.escape(_PH_PREFIX)}\\d+\x00)', result)
    escaped = []
    for part in parts:
        if part.startswith(_PH_PREFIX):
            escaped.append(part)
        else:
            escaped.append(_breakable(lout_escape(part)))
    result = ''.join(escaped)

    # Phase 4: Handle <br> and HTML entities in the escaped text

    result = result.replace('<br>', ' @LLP\n')
    result = result.replace('<br"/">', ' @LLP\n')
    result = result.replace('<br "/">', ' @LLP\n')

    # HTML entities (after escaping, & became "&", so patterns are "&"entity;)
    _entities = {
        '"&"amp;': '"&"',
        '"&"lt;': '"<"',
        '"&"gt;': '">"',
        '"&"nbsp;': '~',
        '"&"mdash;': '---',
        '"&"ndash;': '--',
        '"&"copy;': '@CopyRight',
        '"&"reg;': '@Register',
        '"&"trade;': '@TradeMark',
        '"&"euro;': '@Euro',
        '"&"pound;': '@Sterling',
        '"&"deg;': '@Degree',
    }
    for ent, repl in _entities.items():
        result = result.replace(ent, repl)

    return result


# ---------------------------------------------------------------------------
# Block-level types
# ---------------------------------------------------------------------------

class BlockType(Enum):
    PARAGRAPH = auto()
    HEADING = auto()
    CODE_BLOCK = auto()
    LOUT_RAW = auto()
    BULLET_LIST = auto()
    NUMBERED_LIST = auto()
    BLOCKQUOTE = auto()
    HORIZONTAL_RULE = auto()
    TABLE = auto()
    DEFINITION_LIST = auto()
    TASK_LIST = auto()
    FOOTNOTE_DEF = auto()
    MATH_BLOCK = auto()
    TOC = auto()
    PAGE_BREAK = auto()
    ADMONITION = auto()
    ABC = auto()
    SVG_RAW = auto()
    MERMAID_BLOCK = auto()


@dataclass
class Block:
    type: BlockType
    content: str = ''
    level: int = 0
    language: str = ''
    rows: list = field(default_factory=list)
    children: list = field(default_factory=list)
    checked: bool | None = None
    meta: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Markdown parser
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r'^(#{1,6})\s+(.+?)(?:\s+#+)?$')
_BULLET_RE = re.compile(r'^(\s*)[*+-]\s+(.*)')
_NUMBERED_RE = re.compile(r'^(\s*)\d+[.)]\s+(.*)')
_TASK_RE = re.compile(r'^(\s*)[*+-]\s+\[([ xX])\]\s+(.*)')
_BLOCKQUOTE_RE = re.compile(r'^>\s?(.*)')
_HR_RE = re.compile(r'^([-*_])\s*\1\s*\1[\s\1]*$')
_TABLE_SEP_RE = re.compile(r'^\|?[\s:]*-+[\s:|-]*\|?$')
_TABLE_ROW_RE = re.compile(r'^\|(.+)\|$')
_GRID_TABLE_BORDER_RE = re.compile(r'^\+[-=+]+\+$')
_FENCED_START_RE = re.compile(r'^(`{3,}|~{3,})\s*(\w*)\s*$')
_DEF_BODY_RE = re.compile(r'^:\s+(.*)')
_FOOTNOTE_DEF_RE = re.compile(r'^\[\^(\w+)\]:\s+(.*)')
_MATH_BLOCK_RE = re.compile(r'^\$\$\s*$')
_PAGE_BREAK_RE = re.compile(r'^\\newpage\s*$|^---pagebreak---\s*$', re.IGNORECASE)
_TOC_RE = re.compile(r'^\[TOC\]\s*$', re.IGNORECASE)
_ADMONITION_RE = re.compile(r'^!!!\s+(\w+)\s*("([^"]*)")?\s*$')


def _indent_level(line: str) -> int:
    return len(line) - len(line.lstrip())


def _is_grid_table_line(line: str) -> bool:
    s = line.strip()
    return bool(_GRID_TABLE_BORDER_RE.match(s)) or (s.startswith('|') and s.endswith('|'))


def _converted_math(m: re.Match) -> str:
    """pandoc's gfm math $`x`$: as $x$ when it is maths; as its text when it is words a Word equation was used to set
    (a list of CCIs stacked in an array: "\\begin{array}{r} CCI000011,CCI002121, \\\\ CCI003617 \\end{array}")"""
    x = m.group(1)
    plain = re.sub(r'\\(?:text|mathrm|textrm)\{([^{}]*)\}', r'\1', x).replace('~', ' ')
    plain = re.sub(r'\\(?:begin|end)\{array\}(?:\{[^}]*\})?|\\\\|\\[,;: ]', ' ', plain)
    if re.fullmatch(r'[A-Za-z0-9,.;:()/\-\s]*[A-Za-z][A-Za-z0-9,.;:()/\-\s]*', plain) and re.search(r'[A-Za-z]{2}', plain):
        return re.sub(r'\s+', ' ', plain).strip()
    if '\n' in x:
        return m.group(0)
    return '$' + x + '$'


def _clean_converted_markdown(text: str) -> str:
    """What converters (pandoc from Word) leave in Markdown that is not for the reader, outside code: HTML comments,
    anchor spans and other span/u/font/div tags (their text kept), pictures given as <img> tags (a picture of a file
    beside the document: dropped, its alt text kept), links to a place in this document (their text kept, also
    nested: a Word table of contents), and pandoc's gfm math $`x`$ (as $x$)."""
    out, code = [], False
    for part in re.split(r'(?m)^((?:```|~~~).*)$', text):
        if re.match(r'(?:```|~~~)', part):
            code = not code
            out.append(part)
            continue
        if code:
            out.append(part)
            continue
        t = re.sub(r'<!--.*?-->', '', part, flags=re.S)
        t = re.sub(r'<img\b[^>]*?\balt="([^"]*)"[^>]*>', r'\1', t, flags=re.S | re.I)
        t = re.sub(r'<img\b[^>]*>', '', t, flags=re.S | re.I)
        t = re.sub(r'</?(?:span|u|font|ins|mark|div)\b[^>]*>', '', t, flags=re.I)
        t = re.sub(r'\$`([^`]+)`\$', _converted_math, t)
        prev = None
        while prev != t:
            prev = t
            t = re.sub(r'\[([^\[\]]*)\]\(#[^)\s]*\)', r'\1', t)
        out.append(t)
    return ''.join(out)


def parse_markdown(text: str) -> list[Block]:
    text = _clean_converted_markdown(text)
    lines = text.split('\n')
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Page break
        if _PAGE_BREAK_RE.match(stripped):
            blocks.append(Block(type=BlockType.PAGE_BREAK))
            i += 1
            continue

        # TOC
        if _TOC_RE.match(stripped):
            blocks.append(Block(type=BlockType.TOC))
            i += 1
            continue

        # Admonition
        m = _ADMONITION_RE.match(stripped)
        if m:
            adm_type = m.group(1).lower()
            adm_title = m.group(3) or adm_type.capitalize()
            adm_lines = []
            i += 1
            while i < n and (lines[i].startswith('    ') or lines[i].strip() == ''):
                adm_lines.append(lines[i][4:] if lines[i].startswith('    ') else '')
                i += 1
            blocks.append(Block(
                type=BlockType.ADMONITION,
                content='\n'.join(adm_lines).strip(),
                meta={'adm_type': adm_type, 'title': adm_title},
            ))
            continue

        # Fenced code block. A fence indented 4+ spaces is not a fence
        # (CommonMark: indented code block territory); skip the match so
        # documentation that *shows* a fenced block by indenting it doesn't
        # get re-interpreted as a real fence.
        m = _FENCED_START_RE.match(stripped) if _indent_level(line) < 4 else None
        if m:
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            lang = m.group(2).lower()
            code_lines = []
            i += 1
            while i < n:
                cl = lines[i]
                cs = cl.strip()
                if cs == fence_char * len(cs) and len(cs) >= fence_len and len(cs) > 0 and cs[0] == fence_char:
                    i += 1
                    break
                code_lines.append(cl)
                i += 1
            code_text = '\n'.join(code_lines)
            if lang == 'lout':
                blocks.append(Block(type=BlockType.LOUT_RAW, content=code_text))
            elif lang in ('math', 'latex'):
                blocks.append(Block(type=BlockType.MATH_BLOCK, content=code_text))
            elif lang == 'abc':
                blocks.append(Block(type=BlockType.ABC, content=code_text))
            elif lang == 'svg':
                blocks.append(Block(type=BlockType.SVG_RAW, content=code_text))
            elif lang == 'mermaid':
                blocks.append(Block(type=BlockType.MERMAID_BLOCK, content=code_text))
            else:
                blocks.append(Block(type=BlockType.CODE_BLOCK, content=code_text, language=lang))
            continue

        # Math block: $$
        if _MATH_BLOCK_RE.match(stripped):
            math_lines = []
            i += 1
            while i < n and not _MATH_BLOCK_RE.match(lines[i].strip()):
                math_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(Block(type=BlockType.MATH_BLOCK, content='\n'.join(math_lines)))
            continue

        # Horizontal rule
        if _HR_RE.match(stripped):
            blocks.append(Block(type=BlockType.HORIZONTAL_RULE))
            i += 1
            continue

        # Heading (ATX). One with no text ("#", "### ", "# * *" from Word) is dropped; empty emphasis marks
        # left in a heading by a converter ("* *TABLE OF CONTENTS") are removed
        if re.match(r'^#{1,6}\s*$', stripped):
            i += 1
            continue
        m = _HEADING_RE.match(stripped)
        if m:
            # (empty pairs only: "* *" or "****"; the "**" that opens "**3.0 Title**n" is bold, and stays)
            text = re.sub(r'^(?:\*{1,3}\s+\*{1,3}\s*|\*{4,6}\s*)+|(?:\s*\*{1,3}\s+\*{1,3}|\s*\*{4,6})+$', '', m.group(2)).strip()
            if re.search(r'\w', text):
                blocks.append(Block(type=BlockType.HEADING, level=len(m.group(1)), content=text))
            i += 1
            continue

        # Setext headings
        if i + 1 < n:
            ns = lines[i + 1].strip()
            if ns and len(ns) >= 3:
                if all(c == '=' for c in ns):
                    blocks.append(Block(type=BlockType.HEADING, level=1, content=stripped))
                    i += 2
                    continue
                if all(c == '-' for c in ns):
                    blocks.append(Block(type=BlockType.HEADING, level=2, content=stripped))
                    i += 2
                    continue

        # Footnote definition
        m = _FOOTNOTE_DEF_RE.match(stripped)
        if m:
            blocks.append(Block(type=BlockType.FOOTNOTE_DEF, content=m.group(2), meta={'id': m.group(1)}))
            i += 1
            continue

        # Grid table
        if _GRID_TABLE_BORDER_RE.match(stripped):
            table_lines = []
            while i < n and _is_grid_table_line(lines[i]):
                table_lines.append(lines[i])
                i += 1
            blocks.append(_parse_grid_table(table_lines))
            continue

        # Pipe table
        if _TABLE_ROW_RE.match(stripped):
            table_lines = []
            while i < n and (_TABLE_ROW_RE.match(lines[i].strip()) or _TABLE_SEP_RE.match(lines[i].strip())):
                table_lines.append(lines[i].strip())
                i += 1
            tbl = _parse_pipe_table(table_lines)
            # Optional trailing label: a [#tab:label] line directly after.
            # Skip a single blank line between the table and its label.
            j = i
            if j < n and lines[j].strip() == '':
                j += 1
            if j < n:
                tm = _TAB_LABEL_LINE_RE.match(lines[j])
                if tm:
                    tbl.meta['label'] = tm.group(1)
                    i = j + 1
            blocks.append(tbl)
            continue

        # Task list
        m = _TASK_RE.match(line)
        if m:
            items = []
            while i < n and (tm := _TASK_RE.match(lines[i])):
                items.append(Block(type=BlockType.TASK_LIST, content=tm.group(3), checked=tm.group(2).lower() == 'x'))
                i += 1
            blocks.append(Block(type=BlockType.TASK_LIST, children=items))
            continue

        # Bullet list
        if _BULLET_RE.match(line):
            items, i = _parse_list(lines, i, bullet=True)
            blocks.append(Block(type=BlockType.BULLET_LIST, children=items))
            continue

        # Numbered list
        if _NUMBERED_RE.match(line):
            items, i = _parse_list(lines, i, bullet=False)
            blocks.append(Block(type=BlockType.NUMBERED_LIST, children=items))
            continue

        # Definition list
        if i + 1 < n and _DEF_BODY_RE.match(lines[i + 1].strip()):
            dl_items = []
            while i < n:
                term_line = lines[i].strip()
                if not term_line:
                    i += 1
                    continue
                if i + 1 >= n:
                    break
                dm = _DEF_BODY_RE.match(lines[i + 1].strip())
                if not dm:
                    break
                dl_items.append((term_line, dm.group(1)))
                i += 2
            blocks.append(Block(type=BlockType.DEFINITION_LIST, children=dl_items))
            continue

        # Blockquote
        if _BLOCKQUOTE_RE.match(stripped):
            bq_lines = []
            while i < n:
                bm = _BLOCKQUOTE_RE.match(lines[i].strip())
                if bm:
                    bq_lines.append(bm.group(1))
                elif lines[i].strip() == '':
                    bq_lines.append('')
                else:
                    break
                i += 1
            blocks.append(Block(type=BlockType.BLOCKQUOTE, content='\n'.join(bq_lines).strip()))
            continue

        # Indented code block (CommonMark): at a block boundary, a run of
        # lines indented by 4+ spaces (with blank lines optionally between
        # them) is a code block. The leading 4 spaces are stripped from each
        # line. Trailing blank lines are not included in the block.
        if _indent_level(line) >= 4 and blocks and blocks[-1].type in (BlockType.BULLET_LIST, BlockType.NUMBERED_LIST) \
                and re.match(r'[\w*_(\[]', stripped):
            para = []
            while i < n and lines[i].strip() and _indent_level(lines[i]) >= 4:
                para.append(lines[i].strip())
                i += 1
            blocks.append(Block(type=BlockType.PARAGRAPH, content=' '.join(para)))
            continue
        if _indent_level(line) >= 4:
            code_lines: list[str] = []
            pending_blanks: list[str] = []
            while i < n:
                cl = lines[i]
                if cl.strip() == '':
                    # Blank lines join the block only if more indented code
                    # follows; otherwise they end it.
                    pending_blanks.append('')
                    i += 1
                    continue
                if _indent_level(cl) >= 4:
                    if pending_blanks:
                        code_lines.extend(pending_blanks)
                        pending_blanks = []
                    code_lines.append(cl[4:])
                    i += 1
                    continue
                break
            # Roll back over any trailing blanks we consumed but didn't
            # attribute to the block, so a following block sees them.
            if pending_blanks:
                i -= len(pending_blanks)
            blocks.append(Block(
                type=BlockType.CODE_BLOCK,
                content='\n'.join(code_lines),
            ))
            continue

        # An HTML table (pandoc's gfm writes Word tables with merged cells, or with
        # paragraphs and lists in cells, this way): read into rows of cells and
        # drawn as any other table, not printed as its tags.
        if _indent_level(line) < 4 and re.match(r'<table(\s[^>]*)?>', stripped, re.I):
            tbl_lines: list[str] = []
            depth, j = 0, i
            while j < n:
                tl = lines[j]
                depth += len(re.findall(r'<table\b', tl, re.I)) - len(re.findall(r'</table\s*>', tl, re.I))
                tbl_lines.append(tl)
                j += 1
                if depth <= 0:
                    break
            tbl = _parse_html_table('\n'.join(tbl_lines)) if depth <= 0 else None
            if depth > 0:
                tbl_lines = []          # never closed: not a table; read as text below
            else:
                i = j
            if tbl is not None:
                # a first row of one cell spanning all the columns is the table's title: set above it, in bold
                first = tbl.rows[0]
                if len(tbl.rows) > 1 and len(first) > 1 and tbl.meta.get('title_row'):
                    blocks.append(Block(type=BlockType.PARAGRAPH, content='**%s**' % first[0].replace('**', '')))
                    tbl.rows = tbl.rows[1:]
                    tbl.meta['has_header'] = tbl.meta.get('second_th', False)
                blocks.append(tbl)
                continue
            if tbl_lines:
                continue

        # Paragraph
        para_lines = []
        while i < n:
            cl = lines[i]
            cs = cl.strip()
            if not cs:
                break
            if _HEADING_RE.match(cs) or _HR_RE.match(cs):
                break
            if _indent_level(cl) < 4 and _FENCED_START_RE.match(cs):
                break
            if _BULLET_RE.match(cl) or _NUMBERED_RE.match(cl) or _TASK_RE.match(cl):
                # A wrapped line that happens to start with "- " ("M merge or apply,\n- none).") stays in the
                # paragraph, as pandoc keeps it: a dash item interrupts a paragraph only after a colon, or when it
                # does not read as the sentence going on (it starts with a capital, a digit, code, a link or a mark).
                if not (para_lines and _BULLET_RE.match(cl) and not _TASK_RE.match(cl)
                        and not para_lines[-1].rstrip().endswith(':')
                        and re.match(r'^\s*[-*+]\s+[a-z(),;]', cl)):
                    break
            if _BLOCKQUOTE_RE.match(cs):
                break
            if _TABLE_ROW_RE.match(cs) or _GRID_TABLE_BORDER_RE.match(cs):
                break
            if _MATH_BLOCK_RE.match(cs) or _PAGE_BREAK_RE.match(cs) or _TOC_RE.match(cs):
                break
            if _ADMONITION_RE.match(cs):
                break
            if i + 1 < n:
                ns = lines[i + 1].strip()
                if ns and len(ns) >= 3 and (all(c == '=' for c in ns) or all(c == '-' for c in ns)):
                    if para_lines:
                        break
            para_lines.append(cs)
            i += 1

        if para_lines:
            blocks.append(Block(type=BlockType.PARAGRAPH, content=' '.join(para_lines)))
        elif i < n:
            # Safety net: a non-empty line the parser couldn't classify
            # would otherwise loop forever (paragraph loop's lookahead
            # bailed before consuming anything). Treat it as a one-line
            # paragraph and advance.
            blocks.append(Block(type=BlockType.PARAGRAPH, content=stripped))
            i += 1

    return blocks


def _parse_list(lines: list[str], start: int, bullet: bool) -> tuple[list[Block], int]:
    items: list[Block] = []
    pattern = _BULLET_RE if bullet else _NUMBERED_RE
    i = start
    n = len(lines)
    while i < n:
        m = pattern.match(lines[i])
        if m:
            item_text = m.group(2)
            base_indent = len(m.group(1))
            i += 1
            while i < n and lines[i].strip() and not pattern.match(lines[i]) and _indent_level(lines[i]) > base_indent:
                item_text += ' ' + lines[i].strip()
                i += 1
            items.append(Block(
                type=BlockType.BULLET_LIST if bullet else BlockType.NUMBERED_LIST,
                content=item_text,
            ))
        elif lines[i].strip() == '':
            if i + 1 < n and pattern.match(lines[i + 1]):
                i += 1
                continue
            break
        else:
            break
    return items, i


def _parse_pipe_table(table_lines: list[str]) -> Block:
    rows = []
    has_header = False
    aligns: list[str] = []
    for line in table_lines:
        if _TABLE_SEP_RE.match(line):
            has_header = True
            # CommonMark alignment markers:
            #   :---   -> left   (default; explicit)
            #   ---:   -> right
            #   :---:  -> center
            #   ---    -> left   (no marker = default)
            for cell in line.strip().strip('|').split('|'):
                c = cell.strip()
                left = c.startswith(':')
                right = c.endswith(':')
                if left and right:
                    aligns.append('ctr')
                elif right:
                    aligns.append('right')
                elif left:
                    aligns.append('left')
                else:
                    aligns.append('')
            continue
        cells = [c.strip() for c in line.strip('|').split('|')]
        rows.append(cells)
    return Block(
        type=BlockType.TABLE,
        rows=rows,
        meta={'has_header': has_header, 'aligns': aligns},
    )


class _HtmlTableReader(_html_parser.HTMLParser):
    """Rows of cells of an HTML table, each cell as Markdown inline text:
    <strong>/<b> -> **, <em>/<i> -> *, <u> -> its text, <a href> -> [text](href),
    <p>, <br>, <li> and the rows of a table inside a cell -> line breaks
    (<br>), <li> with a bullet. colspan cells are followed by empty cells.
    <th> cells of the first row(s) make the header."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.header_rows = 0
        self.depth = 0            # table depth: cells of a nested table go into the outer cell
        self.cell: list[str] | None = None
        self.cell_th = False
        self.row_th = True
        self.span = 1
        self.rspan = 1
        self.spans: list[list[int]] = []       # colspan of each cell, per row
        self.th_rows: list[bool] = []
        self.pending: dict[int, int] = {}      # column -> rows still covered by a rowspan from above
        self.href: list[str] = []

    def _put(self, t: str) -> None:
        if self.cell is not None:
            self.cell.append(t)

    def _brk(self) -> None:
        if self.cell is not None and self.cell and not ''.join(self.cell).rstrip().endswith('<br>'):
            # a list item's own paragraph (<li><p>text</p>) stays on its bullet's line
            if ''.join(self.cell).strip() and not ''.join(self.cell).rstrip(' ').endswith('\u2022'):
                self.cell.append('<br>')

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'table':
            self.depth += 1
            if self.depth > 1:
                self._brk()
        elif self.depth > 1 and tag == 'img' and a.get('alt'):
            self._put(a.get('alt'))
        elif self.depth > 1:
            if tag in ('tr', 'p', 'br', 'li', 'div'):
                self._brk()
            elif tag in ('td', 'th') and self.cell is not None and ''.join(self.cell).strip() \
                    and not ''.join(self.cell).rstrip().endswith('<br>'):
                self.cell.append(' ')
            elif tag in ('strong', 'b'):
                self._put('**')
            elif tag in ('em', 'i'):
                self._put('*')
        elif tag == 'tr':
            self.rows.append([])
            self.spans.append([])
            self.row_th = True
            self._fill()
        elif tag in ('td', 'th'):
            if not self.rows:            # a cell before any <tr>: a row of its own
                self.rows.append([])
                self.spans.append([])
            self.cell = []
            self.cell_th = tag == 'th'
            try:
                self.span = max(1, min(50, int(a.get('colspan') or 1)))
            except ValueError:
                self.span = 1
            try:
                self.rspan = max(1, min(500, int(a.get('rowspan') or 1)))
            except ValueError:
                self.rspan = 1
        elif tag in ('p', 'div', 'br'):
            self._brk()
        elif tag == 'li':
            self._brk()
            self._put('\u2022 ')
        elif tag in ('strong', 'b'):
            self._put('**')
        elif tag in ('em', 'i'):
            self._put('*')
        elif tag == 'a':
            self.href.append(a.get('href') or '')
            if self.href[-1]:
                self._put('[')
        elif tag == 'img' and a.get('alt'):
            self._put(a.get('alt'))

    def handle_startendtag(self, tag, attrs):
        if tag == 'br':
            self._brk()
        elif tag == 'img':
            self.handle_starttag(tag, attrs)

    def _fill(self) -> None:
        """empty cells where a rowspan from a row above covers the next column of this row"""
        while self.rows and self.pending.get(len(self.rows[-1]), 0) > 0:
            c = len(self.rows[-1])
            self.pending[c] -= 1
            self.rows[-1].append('')
            self.spans[-1].append(1)

    def handle_endtag(self, tag):
        if tag == 'table':
            self.depth -= 1
            if self.depth >= 1:
                self._brk()          # text after a table inside a cell starts a line of its own
        elif self.depth > 1:
            if tag in ('strong', 'b'):
                self._put('**')
            elif tag in ('em', 'i'):
                self._put('*')
        elif tag in ('td', 'th') and self.cell is not None:
            text = re.sub(r'\s+', ' ', ''.join(self.cell))
            text = re.sub(r'\s*<br>\s*', '<br>', text)
            text = re.sub(r'^(<br>)+|(<br>)+$', '', text).strip()
            # one bold run closed and the next opened ("**a** **b**", "**C****I**"): joined, the space between kept
            text = re.sub(r'\*\*(\s*)\*\*', lambda m: ' ' if m.group(1) else '', text).replace('|', '\\|')
            if self.rows:
                col = len(self.rows[-1])
                self.rows[-1].append(text)
                self.rows[-1].extend([''] * (self.span - 1))
                self.spans[-1].append(self.span)
                self.spans[-1].extend([1] * (self.span - 1))
                if self.rspan > 1:
                    for k in range(col, col + self.span):
                        self.pending[k] = self.rspan - 1
                self.row_th = self.row_th and self.cell_th
                self._fill()
            self.cell = None
        elif tag == 'tr':
            self.th_rows.append(bool(self.rows and self.rows[-1] and self.row_th))
            if self.rows and self.rows[-1] and self.row_th and len(self.rows) == self.header_rows + 1:
                self.header_rows += 1
        elif tag in ('strong', 'b'):
            self._put('**')
        elif tag in ('em', 'i'):
            self._put('*')
        elif tag == 'a' and self.href:
            h = self.href.pop()
            if h:
                self._put('](%s)' % h)

    def handle_data(self, data):
        self._put(data)


def _parse_html_table(html_text: str) -> Block | None:
    r = _HtmlTableReader()
    try:
        r.feed(html_text)
        r.close()
    except Exception:  # noqa: BLE001 -- a table it cannot read is left out, not a failed document
        return None
    keep = [k for k, row in enumerate(r.rows) if row]
    rows = [r.rows[k] for k in keep]
    if not rows:
        return None
    width = max(len(row) for row in rows)
    rows = [row + [''] * (width - len(row)) for row in rows]
    spans = [r.spans[k] if k < len(r.spans) else [] for k in keep]
    th = [r.th_rows[k] if k < len(r.th_rows) else False for k in keep]
    title_row = width > 1 and bool(spans[0]) and spans[0][0] >= width and bool(rows[0][0])
    return Block(type=BlockType.TABLE, rows=rows,
                 meta={'has_header': r.header_rows > 0, 'title_row': title_row,
                       'second_th': len(th) > 1 and th[1]})


def _parse_grid_table(table_lines: list[str]) -> Block:
    rows = []
    has_header = False
    for line in table_lines:
        stripped = line.strip()
        if _GRID_TABLE_BORDER_RE.match(stripped):
            if '=' in stripped:
                has_header = True
            continue
        if stripped.startswith('|'):
            cells = [c.strip() for c in stripped.strip('|').split('|')]
            rows.append(cells)
    return Block(type=BlockType.TABLE, rows=rows, meta={'has_header': has_header})


# ---------------------------------------------------------------------------
# YAML frontmatter → Lout setup
# ---------------------------------------------------------------------------


def _front_matter_signers(text: str) -> list[dict]:
    """the people a YAML front matter lists: each `- name:` item (under signers:, approvers: or any other list key)
    with its indented keys, such as role"""
    m = re.match(r'---\n(.*?)\n---', text, re.S)
    if not m:
        return []
    out, cur = [], None
    for line in m.group(1).split('\n'):
        a = re.match(r'\s*-\s*name\s*:\s*(.+)', line)
        b = re.match(r'\s+(\w+)\s*:\s*(.+)', line)
        if a:
            cur = {'name': a.group(1).strip().strip('"\'')}
            out.append(cur)
        elif b and cur is not None:
            cur[b.group(1).lower()] = b.group(2).strip().strip('"\'')
        elif re.match(r'\S', line):
            cur = None
    return out


def _add_signature_block(raw: str, frontmatter: dict, body: str) -> str:
    """A document whose front matter names signers but whose text names none of them gets a signature block at its
    end (name, role, an empty cell to sign and one to date), so the PDF it is signed from shows who signs it.
    `signature-block: false` leaves the document as written."""
    if str(frontmatter.get('signature-block', 'true')).strip().lower() in ('false', 'no', 'off', '0'):
        return body
    signers = _front_matter_signers(raw)
    seen = re.sub(r'<!--.*?-->', ' ', body, flags=re.S)          # a comment is not printed
    seen = re.sub(r'[*_`\\]', '', seen)                            # nor is Markdown emphasis
    flat = ' '.join(seen.split()).lower()
    missing = [s for s in signers if ' '.join(s['name'].split()).lower() not in flat]
    if not missing:
        return body
    rows = ['| Name | Role | Signature | Date |', '|---|---|---|---|']
    for s in missing:
        rows.append('| %s | %s | &nbsp; | &nbsp; |' % (s['name'].replace('|', '/'), s.get('role', '').replace('|', '/')))
    return body.rstrip('\n') + '\n\n## Signatures\n\n' + '\n'.join(rows) + '\n'


def _add_title(frontmatter: dict, body: str) -> str:
    """A plain document (type doc) prints no front-matter title of its own: when its text does not open with the
    title, the title goes first as a heading, so the PDF says what the document is. `title-block: false` leaves it."""
    title = ' '.join(str(frontmatter.get('title') or '').split())
    if not title or str(frontmatter.get('type', 'doc')).strip().lower() != 'doc':
        return body
    if str(frontmatter.get('title-block', 'true')).strip().lower() in ('false', 'no', 'off', '0'):
        return body
    norm = lambda t: ' '.join(re.sub(r'[^\w]+', ' ', t.lower()).split())
    if norm(title) in norm(body[:1500]):
        return body
    return '# ' + title + '\n\n' + body.lstrip('\n')

def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Extract YAML frontmatter from markdown text.

    Returns (frontmatter_dict, remaining_markdown).
    If no frontmatter, returns ({}, original_text).
    """
    if not text.startswith('---'):
        return {}, text
    end = text.find('\n---', 3)
    if end == -1:
        return {}, text
    yaml_block = text[3:end].strip()
    rest = text[end + 4:]  # skip past closing ---

    # Simple YAML parser — key: value pairs, plus `key: |` literal blocks for
    # multi-line values (e.g. abstract). The literal block consumes all
    # subsequent indented lines until a less-indented line appears.
    fm: dict[str, str] = {}
    raw_lines = yaml_block.split('\n')
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            i += 1
            continue
        if ':' in stripped:
            key, _, val = stripped.partition(':')
            key = key.strip().lower()
            val = val.strip()
            # Literal block: `key: |` (optionally with -/+ chomping marker we ignore)
            if val in ('|', '|-', '|+', '>', '>-', '>+'):
                # Determine base indent from the first non-blank child line.
                fold = val.startswith('>')
                child_lines: list[str] = []
                base_indent = None
                i += 1
                while i < len(raw_lines):
                    child = raw_lines[i]
                    if child.strip() == '':
                        child_lines.append('')
                        i += 1
                        continue
                    ind = len(child) - len(child.lstrip())
                    if base_indent is None:
                        base_indent = ind
                    if ind < base_indent:
                        break
                    child_lines.append(child[base_indent:] if ind >= base_indent else child)
                    i += 1
                # Trim trailing blank lines (default chomp '|' keeps one).
                while child_lines and child_lines[-1] == '':
                    child_lines.pop()
                if fold:
                    # Folded: blank line -> newline, other newlines -> space.
                    text_out: list[str] = []
                    buf: list[str] = []
                    for cl in child_lines:
                        if cl == '':
                            if buf:
                                text_out.append(' '.join(buf))
                                buf = []
                            text_out.append('')
                        else:
                            buf.append(cl)
                    if buf:
                        text_out.append(' '.join(buf))
                    fm[key] = '\n'.join(text_out)
                else:
                    fm[key] = '\n'.join(child_lines)
                continue
            fm[key] = val.strip('"').strip("'")
        i += 1
    return fm, rest


# Map friendly frontmatter keys → Lout @Use option names
_BASIC_SETUP_MAP = {
    'font':             '@InitialFont',
    'break':            '@InitialBreak',
    'language':         '@InitialLanguage',
    'colour':           '@InitialColour',
    'color':            '@InitialColour',
    'background':       '@InitialBackgroundColour',
    'heading-font':     '@HeadingFont',
    'fixed-font':       '@FixedWidthFont',
    'para-gap':         '@ParaGap',
    'para-indent':      '@ParaIndent',
    'display-gap':      '@DisplayGap',
    'display-indent':   '@DisplayIndent',
    'list-gap':         '@ListGap',
    'list-indent':      '@ListIndent',
    'optimize-pages':   '@OptimizePages',
}

_DOC_SETUP_MAP = {
    'page':             '@PageType',
    'page-width':       '@PageWidth',
    'page-height':      '@PageHeight',
    'orientation':      '@PageOrientation',
    'top-margin':       '@TopMargin',
    'foot-margin':      '@FootMargin',
    'left-margin':      '@OddLeftMargin',
    'right-margin':     '@OddRightMargin',
    'columns':          '@ColumnNumber',
    'column-gap':       '@ColumnGap',
    'page-headers':     '@PageHeaders',
    'page-numbers':     '@PageNumbers',
    'contents':         '@MakeContents',
    'index':            '@MakeIndex',
}

# Report-specific
_REPORT_SETUP_MAP = {
    'cover':            '@CoverSheet',
    'date':             '@DateLine',
    'abstract-title':   '@AbstractTitle',
    'section-numbers':  '@SectionNumbers',
}

# Book-specific
_BOOK_SETUP_MAP = {
    'title-font':       '@TitlePageFont',
    'chapter-font':     '@ChapterHeadingFont',
    'chapter-start':    '@ChapterStartPages',
    'section-numbers':  '@SectionNumbers',
    'chapter-numbers':  '@ChapterNumbers',
}

# Slides-specific
_SLIDES_SETUP_MAP = {
    'date':             '@DateLine',
    'title-font':       '@TitlePageFont',
    'lecture-font':     '@LectureHeadingFont',
    'overhead-font':    '@OverheadHeadingFont',
}

# Document type → (package name, setup clause name, type-specific map, entry syntax)
_DOC_TYPES = {
    'doc':     ('doc',    'OrdinarySetup', {},                  '@Doc @Text @Begin', '@End @Text'),
    'report':  ('report', 'ReportSetup',   _REPORT_SETUP_MAP,   None, None),  # special handling
    'book':    ('book',   'BookSetup',      _BOOK_SETUP_MAP,     None, None),
    'slides':  ('slides', 'OverheadSetup',  _SLIDES_SETUP_MAP,   None, None),
}


def _marking_setup_opts(frontmatter: dict) -> list[str]:
    """Running marking: a `marking:` front-matter value (e.g. a classification or handling banner) printed centred
    at the top and the foot of every page, the first included, with the page number at the right of the foot marking.
    Each stays one line high: a two-line page top or foot throws the columns of a table set in given widths off the
    page when the table breaks across pages.
    `running-marking: false` keeps the marking where the document puts it and nowhere else."""
    mark = str(frontmatter.get('marking') or '').strip()
    if not mark or str(frontmatter.get('running-marking', 'true')).strip().lower() in ('false', 'no', 'off', '0'):
        return []
    m = lout_escape(mark)
    top = f'@Centre {{ {m} }}'
    foot = f'{{ |0.5rt {{ {m} }} |1rt {{ @PageNum }} }}'
    first_foot = f'@Centre {{ {m} }}'
    return [f'  @OddTop {{ {top} }}', f'  @EvenTop {{ {top} }}',
            f'  @StartOddTop {{ {top} }}', f'  @StartEvenTop {{ {top} }}',
            f'  @OddFoot {{ {foot} }}', f'  @EvenFoot {{ {foot} }}',
            f'  @StartOddFoot {{ {first_foot} }}', f'  @StartEvenFoot {{ {first_foot} }}']


def _generate_use_block(clause_name: str, option_map: dict, frontmatter: dict) -> str:
    """Generate a @Use { @ClauseName ... } block from frontmatter values."""
    opts = []
    for fm_key, lout_opt in option_map.items():
        if fm_key in frontmatter:
            opts.append(f'  {lout_opt} {{ {frontmatter[fm_key]} }}')
    if clause_name == 'DocumentSetup':
        opts += _marking_setup_opts(frontmatter)
    if opts:
        return f'@Use {{ @{clause_name}\n' + '\n'.join(opts) + '\n}'
    return ''


def _abstract_to_lout(abstract: str) -> str:
    """Convert an abstract value (possibly multi-paragraph) to Lout markup.

    Paragraphs are separated by blank lines and joined with @PP so they fit
    inside an @Abstract { ... } argument. Inline markdown formatting is
    routed through convert_inline so emphasis / cites / xrefs work.
    """
    paras = [p.strip() for p in re.split(r'\n\s*\n', abstract) if p.strip()]
    if not paras:
        return ''
    out = convert_inline(' '.join(paras[0].split()))
    for p in paras[1:]:
        out += '\n@PP\n' + convert_inline(' '.join(p.split()))
    return out


# Heading content that, if seen, indicates the bibliography section where
# auto-generated cite entries should be appended. Case-insensitive.
_BIB_HEADINGS = ('references', 'bibliography', 'works cited')


def _inject_bibliography(blocks: list[Block]) -> list[Block]:
    """Append a numbered list of cited works after the References heading.

    If the markdown contains any [@key] cites, we build a NUMBERED_LIST
    block whose items are the bib bodies in cite-order. The list is
    inserted directly after the last `# References` / `# Bibliography`
    heading. If no such heading exists but we do have cites, we append a
    new H1 plus the list at the end of the document.

    Cites without a matching [@key]: entry render as the literal `[key]`.
    """
    if not _cite_order:
        return blocks
    # Build the list items in cite-order.
    items: list[Block] = []
    for key, _n in sorted(_cite_order.items(), key=lambda kv: kv[1]):
        body = _cite_bib.get(key)
        if body is None:
            body = f'\\[{key}\\]'  # fallback: literal cite key in brackets
        items.append(Block(type=BlockType.NUMBERED_LIST, content=body))
    bib_list = Block(type=BlockType.NUMBERED_LIST, children=items)

    # Find the last References/Bibliography heading.
    insert_after = -1
    for idx, b in enumerate(blocks):
        if b.type == BlockType.HEADING and b.level == 1:
            title_lc = b.content.strip().lower()
            if title_lc in _BIB_HEADINGS:
                insert_after = idx
    if insert_after >= 0:
        # Insert the list right after this heading, replacing any
        # subsequent paragraph blocks that were left over from stripped
        # [@key]: lines (the lines are already gone but stray manually
        # written "[1] ..." paragraphs would still be present — we leave
        # them alone so existing hand-curated reference lists survive).
        return blocks[:insert_after + 1] + [bib_list] + blocks[insert_after + 1:]
    # No References heading: append one.
    return blocks + [
        Block(type=BlockType.HEADING, level=1, content='References'),
        bib_list,
    ]


def _generate_preamble(frontmatter: dict, blocks: list[Block]) -> list[str]:
    """Generate the Lout preamble (includes, @Use blocks, document entry)."""
    parts: list[str] = []

    doc_type = frontmatter.get('type', 'doc').lower()
    if doc_type not in _DOC_TYPES:
        doc_type = 'doc'

    pkg, type_clause, type_map, _, _ = _DOC_TYPES[doc_type]

    needs_tbl = any(b.type == BlockType.TABLE for b in blocks)
    # Math blocks now route through @Math (svgmacros), not @Eq — keep the
    # @SysInclude { eq } off unless someone re-introduces a need for it.
    needs_eq = False
    # Auto-detect: if any raw Lout block uses @Diag/@DiagTree/@SyntaxDiag
    # (or the diag-specific shape symbols @Ellipse/@Circle/@Diamond/@Triangle
    # at top level), pull in the diag package. Mirrors the needs_tbl logic.
    # Also strip any user-written `@SysInclude { diag }` from raw lout
    # passthrough so it doesn't appear inside the document body (where it
    # would be a parse error).
    _diag_pat = re.compile(
        r'@(?:Diag|DiagTree|SyntaxDiag|Ellipse|Circle|Diamond|Triangle|Node|Link)\b'
    )
    _diag_include_pat = re.compile(r'@SysInclude\s*\{\s*diag\s*\}')
    needs_diag = False
    for b in blocks:
        if b.type == BlockType.MERMAID_BLOCK and _output_format != 'html':
            needs_diag = True            # the PDF draws a mermaid flowchart with @Diag (_mermaid_to_lout)
        if b.type == BlockType.LOUT_RAW:
            if _diag_pat.search(b.content) or _diag_include_pat.search(b.content):
                needs_diag = True
            # Strip user-injected `@SysInclude { diag }`; we'll emit it ourselves
            # in the preamble.
            b.content = _diag_include_pat.sub('', b.content)

    # If no frontmatter overrides, just use @SysInclude { pkg } directly
    has_overrides = any(
        k in frontmatter
        for k in list(_BASIC_SETUP_MAP) + list(_DOC_SETUP_MAP) + list(type_map)
    )

    if not has_overrides:
        if needs_tbl:
            parts.append('@SysInclude { tbl }')
        if needs_eq:
            parts.append('@SysInclude { eq }')
        if needs_diag:
            parts.append('@SysInclude { diag }')
        parts.append(f'@SysInclude {{ {pkg} }}')
        if _needs_svgmacros:
            parts.append('@SysInclude { svgmacros }')
    else:
        # Generate a custom setup: include base packages, mydefs, then @Use blocks
        parts.append('@SysInclude { langdefs }')
        parts.append('@SysInclude { bsf }')
        parts.append('@SysInclude { dsf }')
        if needs_tbl:
            parts.append('@SysInclude { tbl }')
        if needs_eq:
            parts.append('@SysInclude { eq }')
        if needs_diag:
            parts.append('@SysInclude { diag }')

        # Package-specific setup include
        type_include = {'doc': 'docf', 'report': 'reportf', 'book': 'bookf', 'slides': 'slidesf'}
        parts.append(f'@SysInclude {{ {type_include[doc_type]} }}')
        if _needs_svgmacros:
            parts.append('@SysInclude { svgmacros }')
        parts.append('@Include { mydefs }')
        parts.append('')

        # @BasicSetup — slides needs larger font/ragged break by default
        basic_fm = dict(frontmatter)
        if doc_type == 'slides':
            basic_fm.setdefault('font', 'Times Base 20p')
            basic_fm.setdefault('break', 'ragged 1.2fx nohyphen')
        basic = _generate_use_block('BasicSetup', _BASIC_SETUP_MAP, basic_fm)
        parts.append(basic if basic else '@Use { @BasicSetup }')

        # @DocumentSetup
        doc_setup = _generate_use_block('DocumentSetup', _DOC_SETUP_MAP, frontmatter)
        parts.append(doc_setup if doc_setup else '@Use { @DocumentSetup }')

        # Type-specific setup
        if type_map:
            type_setup = _generate_use_block(type_clause, type_map, frontmatter)
            parts.append(type_setup if type_setup else f'@Use {{ @{type_clause} }}')
        else:
            parts.append(f'@Use {{ @{type_clause} }}')

        parts.append('')
        parts.append('@SysDatabase @FontDef { fontdefs }')
        parts.append('@SysDatabase @RefStyle { refstyle }')

    parts.append('')

    # Document entry point
    if doc_type == 'doc':
        parts.append('@Doc @Text @Begin')
    elif doc_type == 'report':
        title = frontmatter.get('title', '')
        author = frontmatter.get('author', '')
        institution = frontmatter.get('institution', '')
        abstract = frontmatter.get('abstract', '')
        entry = '@Report'
        if title:
            entry += f'\n  @Title {{ {title} }}'
        if author:
            entry += f'\n  @Author {{ {author} }}'
        if institution:
            entry += f'\n  @Institution {{ {institution} }}'
        if abstract:
            # Convert markdown inline formatting in the abstract; paragraphs
            # separated by blank lines become @PP-joined.
            abs_lout = _abstract_to_lout(abstract)
            entry += f'\n  @Abstract {{ {abs_lout} }}'
        entry += '\n//'
        parts.append(entry)
    elif doc_type == 'book':
        title = frontmatter.get('title', '')
        author = frontmatter.get('author', '')
        abstract = frontmatter.get('abstract', '')
        entry = '@Book'
        if title:
            entry += f'\n  @Title {{ {title} }}'
        if author:
            entry += f'\n  @Author {{ {author} }}'
        if abstract:
            abs_lout = _abstract_to_lout(abstract)
            entry += f'\n  @Abstract {{ {abs_lout} }}'
        entry += '\n//'
        parts.append(entry)
    elif doc_type == 'slides':
        title = frontmatter.get('title', '')
        author = frontmatter.get('author', '')
        institution = frontmatter.get('institution', '')
        entry = '@OverheadTransparencies'
        if title:
            entry += f'\n  @Title {{ {title} }}'
        if author:
            entry += f'\n  @Author {{ {author} }}'
        if institution:
            entry += f'\n  @Institution {{ {institution} }}'
        entry += '\n//'
        parts.append(entry)

    parts.append('')
    return parts


def _generate_closing(frontmatter: dict) -> str:
    """Generate the document closing tag."""
    doc_type = frontmatter.get('type', 'doc').lower()
    if doc_type == 'doc':
        return '@End @Text'
    # report, book, slides don't need an explicit @End
    return ''


# ---------------------------------------------------------------------------
# Lout code generator
# ---------------------------------------------------------------------------

_HEADING_FONTS = {
    1: '{ Helvetica Bold } @Font { +6p } @Font',
    2: '{ Helvetica Bold } @Font { +4p } @Font',
    3: '{ Helvetica Bold } @Font { +2p } @Font',
    4: '{ Helvetica Bold } @Font { +1p } @Font',
    5: '{ Helvetica Bold } @Font',
    6: '{ Helvetica Base } @Font',
}

_HEADING_GAP = {1: '@DP', 2: '@DP', 3: '@LP', 4: '@LP', 5: '@LP', 6: '@LP'}


def generate_lout(blocks: list[Block], frontmatter: dict | None = None) -> str:
    fm = frontmatter or {}
    doc_type = fm.get('type', 'doc').lower()

    # Generate the body first so `_needs_svgmacros` accumulates from any
    # block that references @Math / @ABC / @SVG / @SVGFile. The preamble
    # then reads that flag to decide whether to @SysInclude { svgmacros }.
    global _needs_svgmacros
    _needs_svgmacros = False
    _set_table_ctx(fm)

    body_parts: list[str] = []
    if doc_type in ('report', 'book'):
        body_parts.extend(_generate_sectioned_body(blocks, doc_type))
    elif doc_type == 'slides':
        body_parts.extend(_generate_slides_body(blocks))
    else:
        for block in blocks:
            lout = _block_to_lout(block)
            if lout:
                body_parts.append(lout)
                body_parts.append('')

    parts: list[str] = _generate_preamble(fm, blocks)
    parts.extend(body_parts)

    closing = _generate_closing(fm)
    if closing:
        parts.append(closing)
    return '\n'.join(parts)


# Heading level → (Lout command name, Begin/End markers for child sections)
# For book: # → Chapter, ## → Section (children need @BeginSections/@EndSections),
#           ### → SubSection, #### → SubSubSection
# For report: # → Section, ## → SubSection, ### → SubSubSection

_REPORT_LEVELS = {
    1: 'Section',
    2: 'SubSection',
    3: 'SubSubSection',
}

_BOOK_LEVELS = {
    1: 'Chapter',
    2: 'Section',
    3: 'SubSection',
    4: 'SubSubSection',
}

# What @Begin/@End marker wraps child sections at each level
# e.g. Sections inside a Chapter need @BeginSections/@EndSections
_BOOK_CHILD_MARKERS = {
    1: ('Sections', 'Sections'),        # Chapter contains Sections
    2: ('SubSections', 'SubSections'),   # Section contains SubSections
    3: ('SubSubSections', 'SubSubSections'),
}

_REPORT_CHILD_MARKERS = {
    1: ('SubSections', 'SubSections'),   # Section contains SubSections
    2: ('SubSubSections', 'SubSubSections'),
}


def _generate_sectioned_body(blocks: list[Block], doc_type: str) -> list[str]:
    """Generate body with proper @Begin/@End and @BeginXxx/@EndXxx nesting."""
    levels = _BOOK_LEVELS if doc_type == 'book' else _REPORT_LEVELS
    child_markers = _BOOK_CHILD_MARKERS if doc_type == 'book' else _REPORT_CHILD_MARKERS
    parts: list[str] = []

    # Stack tracks (level, has_emitted_begin_children)
    # has_emitted_begin_children is True once we've emitted @BeginSections etc.
    open_stack: list[tuple[int, bool]] = []

    def _close_to(target_level: int) -> None:
        """Close all open levels >= target_level."""
        while open_stack and open_stack[-1][0] >= target_level:
            closed_level, had_children = open_stack.pop()
            cmd = levels[closed_level]
            if had_children and closed_level in child_markers:
                marker = child_markers[closed_level][1]
                parts.append(f'@End{marker}')
                parts.append('')
            parts.append(f'@End @{cmd}')
            parts.append('')

    def _ensure_child_begin(parent_level: int) -> None:
        """Emit @BeginSections etc. for the parent if not already done."""
        if not open_stack:
            return
        top_level, had_children = open_stack[-1]
        if top_level == parent_level and not had_children and parent_level in child_markers:
            marker = child_markers[parent_level][0]
            parts.append(f'@Begin{marker}')
            open_stack[-1] = (top_level, True)

    for block in blocks:
        if block.type == BlockType.HEADING and block.level in levels:
            level = block.level
            # Close sections at this level or deeper
            _close_to(level)
            # If there's a parent, ensure its child-begin marker is emitted
            if open_stack:
                _ensure_child_begin(open_stack[-1][0])
            # Open new section
            cmd = levels[level]
            title = convert_inline(block.content)
            parts.append(f'@{cmd} @Title {{ {title} }} @Begin')
            parts.append('')
            open_stack.append((level, False))
        elif block.type == BlockType.HEADING:
            lout = _block_to_lout(block)
            if lout:
                parts.append(lout)
                parts.append('')
        else:
            lout = _block_to_lout(block)
            if lout:
                parts.append(lout)
                parts.append('')

    # Close all remaining open sections
    _close_to(0)
    return parts


def _generate_slides_body(blocks: list[Block]) -> list[str]:
    """Generate slides body — # headings become @Overhead entries."""
    parts: list[str] = []
    overhead_open = False

    for block in blocks:
        if block.type == BlockType.HEADING and block.level == 1:
            if overhead_open:
                parts.append('@End @Overhead')
                parts.append('')
            title = convert_inline(block.content)
            parts.append(f'@Overhead @Title {{ {title} }} @Begin')
            parts.append('')
            overhead_open = True
        elif block.type == BlockType.HEADING:
            # Sub-headings within a slide render as display headings
            lout = _block_to_lout(block)
            if lout:
                parts.append(lout)
                parts.append('')
        else:
            lout = _block_to_lout(block)
            if lout:
                parts.append(lout)
                parts.append('')

    if overhead_open:
        parts.append('@End @Overhead')
        parts.append('')

    return parts


# A heading that carries its own number ("1.2 Scope", "A.3 Terms", "4. Results"): Lout measures a word to its last
# glyph's ink, so after a digit with a wide right side bearing (Helvetica's "1") the word space all but vanishes
# ("1.1Purpose"). The number and the title are set apart by a fixed half-em gap instead.
_HEADING_NUMBER = re.compile(r'^(\*{0,3})((?:[A-Z]\.)?\d+(?:\.\d+)*\.?)\s+(\S.*)$')


def _heading_inline(content: str) -> str:
    # a bold or italic run that opens before the number ("**3.0 Title**") is moved past it, onto the title
    m = _HEADING_NUMBER.match(content.strip())
    if not m:
        return convert_inline(content)
    return f'{convert_inline(m.group(2))} &0.5f {convert_inline(m.group(1) + m.group(3))}'


# ---------------------------------------------------------------------------
# Mermaid diagrams as Lout drawings (the PDF): a browser draws mermaid in the HTML; a PDF has no browser, so the
# diagram is read here, laid out here (every box, line and word placed in centimetres, text measured with the
# Helvetica metrics Lout uses) and drawn with Lout's @Diag. Flowcharts (any direction, subgraphs drawn as frames),
# state, sequence, class and ER diagrams, pie charts and gantt charts are drawn; another kind returns None and the
# caller says in the text that the diagram is on the web page.
# ---------------------------------------------------------------------------
import math as _mmath
import unicodedata as _mm_udata

_MM_SHAPES = (            # opening, closing, shape: longest openings first
    ('(((', ')))', 'dcircle'), ('([', '])', 'stadium'), ('[[', ']]', 'subroutine'), ('[(', ')]', 'cyl'),
    ('((', '))', 'circle'), ('{{', '}}', 'hexagon'), ('[/', '/]', 'lean_r'), ('[\\', '\\]', 'lean_l'),
    ('[/', '\\]', 'trap'), ('[\\', '/]', 'trap_alt'), ('>', ']', 'odd'),
    ('[', ']', 'rect'), ('(', ')', 'round'), ('{', '}', 'diamond'),
)
_MM_AT_SHAPES = {          # mermaid 11's A@{ shape: ... } names
    'diamond': ('diam', 'diamond', 'decision', 'question'),
    'hexagon': ('hex', 'hexagon', 'prepare'),
    'circle': ('circle', 'circ'),
    'dcircle': ('dbl-circ', 'double-circle'),
    'dot': ('f-circ', 'filled-circle', 'junction', 'sm-circ', 'small-circle', 'start'),
    'stopcircle': ('fr-circ', 'framed-circle', 'stop'),
    'round': ('rounded', 'event'),
    'stadium': ('stadium', 'pill', 'terminal'),
    'cyl': ('cyl', 'cylinder', 'db', 'database', 'das', 'h-cyl', 'lin-cyl', 'disk', 'horizontal-cylinder'),
    'subroutine': ('subproc', 'subprocess', 'subroutine', 'framed-rectangle', 'fr-rect', 'div-rect'),
    'lean_r': ('lean-r', 'lean-right', 'in-out'),
    'lean_l': ('lean-l', 'lean-left', 'out-in'),
    'trap': ('trap-b', 'trapezoid', 'priority', 'trapezoid-bottom'),
    'trap_alt': ('trap-t', 'inv-trapezoid', 'manual', 'trapezoid-top'),
    'odd': ('odd',),
    'text': ('text',),
}
# an id: a dash or dot inside it only when a letter or digit follows (so A-->B and n-1-.->x end the id at the arrow)
_MM_ID = r'\w+(?:[.\-]\w+)*'
_MM_EDGE = re.compile(
    r'\s*(?P<op>'
    r'--\s+(?P<l7>[^-|>][^>|]*?)\s+-{3,}(?![->])|'     # -- text ---   (no arrow; before -- text --> on purpose)
    r'-\.\s+(?P<l8>[^.|][^>|]*?)\s+\.-(?![->])|'       # -. text .-
    r'<?--\s+(?P<l4>[^-|>][^>|]*?)\s+-{2,}[>ox]|'      # -- text -->
    r'<?==\s+(?P<l5>[^=|>][^>|]*?)\s+={2,}[>ox]?|'     # == text ==>
    r'<?-\.\s+(?P<l6>[^.|][^>|]*?)\s+\.-+[>ox]|'       # -. text .->
    r'(?:<|[ox](?=-|=))?(?:-{2,}|={2,}|-\.+-|~{3,})[>ox]?(?:\s*\|(?P<l1>[^|]*)\|)?'   # --> --- -.-> ==> <--> ~~~ |text|
    r')\s*')

# Helvetica and Helvetica-Bold advance widths (Adobe AFM, 1/1000 em) for ASCII 32..126: the drawing is laid out with
# the widths Lout sets its words with, so a box fits its text
_MM_HELV = tuple(int(x) for x in (
    '278 278 355 556 556 889 667 222 333 333 389 584 278 333 278 278 556 556 556 556 556 556 556 556 556 556 278 278 '
    '584 584 584 556 1015 667 667 722 722 667 611 778 722 278 500 667 556 833 722 778 667 778 722 667 611 722 667 944 '
    '667 667 611 278 278 278 469 556 222 556 556 500 556 556 278 556 556 222 222 500 222 833 556 556 556 556 333 500 '
    '278 556 500 722 500 500 500 334 260 334 584').split())
_MM_HELVB = tuple(int(x) for x in (
    '278 333 474 556 556 889 722 278 333 333 389 584 278 333 278 278 556 556 556 556 556 556 556 556 556 556 333 333 '
    '584 584 584 611 975 722 722 722 722 667 611 778 722 278 556 722 611 833 722 778 667 778 722 667 611 722 667 944 '
    '667 667 611 333 278 333 584 556 278 556 611 556 611 556 333 611 611 278 278 556 278 889 611 611 611 611 389 556 '
    '333 611 556 778 556 556 500 389 280 389 584').split())
_MM_PT = 0.0352778                 # a point in cm
_MM_INK = 'rgb 0.20 0.22 0.27'     # lines and arrows
_MM_NODE_FILL = 'rgb 0.925 0.945 0.980'
_MM_NODE_LINE = 'rgb 0.30 0.38 0.55'
_MM_FRAME_FILL = ('rgb 0.965 0.970 0.980', 'rgb 0.925 0.935 0.955', 'rgb 0.965 0.970 0.980')
_MM_FRAME_LINE = 'rgb 0.62 0.66 0.74'
_MM_TEXT_PT = 10.0
_MM_LABEL_PT = 9.0
_MM_ROOM_W, _MM_ROOM_H = 15.3, 19.5   # cm: the column (A4 or US Letter) and a page less headers, with a margin


def _mm_text(t: str) -> str:
    t = t.strip()
    if len(t) >= 2 and t[0] == t[-1] == '"':
        t = t[1:-1]
    t = re.sub(r'#(\w+);', lambda m: {'quot': '"', 'amp': '&', 'lt': '<', 'gt': '>', 'nbsp': ' '}.get(m.group(1), m.group(0)), t)
    t = re.sub(r'#(\d+);', lambda m: chr(int(m.group(1))) if int(m.group(1)) < 0x110000 else m.group(0), t)
    t = re.sub(r'</?(?:b|strong|i|em|u|span|small|sup|sub)\b[^>]*>', '', t, flags=re.I)
    t = re.sub(r'`', '', t)
    t = re.sub(r'\bfa[bsrlk]?:fa-[\w-]+\s*', '', t)            # a Font Awesome icon: no such font in the PDF
    # a symbol or emoji the fonts have not (a check mark, a clock, a pictogram) is left out rather than printed
    # as a question mark; a letter stays (so a missing letter is still seen)
    t = ''.join(c for c in t if ord(c) < 256 or c in _LOUT_GLYPH or not _mm_udata.category(c).startswith(('S', 'C')))
    t = re.sub(r'(?<=\S) {2,}', ' ', t)
    return t.strip() if t.strip() else t


def _mm_statements(line: str) -> list:
    """one source line as its statements: split at semicolons and cut at a %% comment, except inside a quoted label,
    a bracketed label or an entity such as #quot;"""
    out, cur, quote, depth, i = [], [], False, 0, 0
    while i < len(line):
        c = line[i]
        if c == '"':
            quote = not quote
        elif not quote:
            if c in '[({':
                depth += 1
            elif c in '])}':
                depth = max(0, depth - 1)
            elif line.startswith('%%', i) and depth == 0:
                break
            elif c == ';' and depth == 0 and not re.search(r'#\w+$', ''.join(cur)):
                out.append(''.join(cur))
                cur = []
                i += 1
                continue
        cur.append(c)
        i += 1
    out.append(''.join(cur))
    return [x.strip() for x in out if x.strip()]


def _mm_node(s: str, nodes: dict, order: list):
    """one node reference at the start of s: (id, rest) or None. Records its label and shape when given."""
    m = re.match(r'\s*(' + _MM_ID + r')', s)
    if not m:
        return None
    nid, rest = m.group(1), s[m.end():]
    label = shape = None
    for op, cl, sh in _MM_SHAPES:
        if rest.startswith(op):
            body = rest[len(op):]
            if body.startswith('"'):                      # a quoted label may hold the closing characters
                q = body.find('"', 1)
                end = body.find(cl, q + 1) if q > 0 else -1
            else:
                end = body.find(cl)
            if end >= 0:
                label, shape, rest = body[:end], sh, body[end + len(cl):]
                break
    if label is None:                                     # mermaid 11: A@{ shape: diamond, label: "text" }
        am = re.match(r'@\{((?:"[^"]*"|[^}])*)\}', rest)
        if am:
            rest = rest[am.end():]
            sm = re.search(r'\bshape\s*:\s*([\w-]+)', am.group(1))
            lm = re.search(r'\blabel\s*:\s*("[^"]*"|[^,]*)', am.group(1))
            kind = sm.group(1).lower() if sm else 'rect'
            shape = next((k for k, names in _MM_AT_SHAPES.items() if kind in names), 'rect')
            label = lm.group(1) if lm else (nodes[nid]['label'] if nid in nodes else nid)
    if nid not in nodes:
        nodes[nid] = {'label': nid, 'shape': 'rect', 'style': {}, 'named': False}
        order.append(nid)
    if label is not None:
        nodes[nid]['label'] = _mm_text(label) or ' '
        nodes[nid]['shape'] = shape
        nodes[nid]['named'] = True
    rest = re.sub(r'^:::\s*([\w-]+)', lambda mm: (nodes[nid].setdefault('classes', []).append(mm.group(1)) or ''), rest)
    return nid, rest


def _mm_style(spec: str) -> dict:
    out = {}
    for part in spec.split(','):
        if ':' in part:
            k, v = part.split(':', 1)
            out[k.strip().lower()] = v.strip().rstrip(';')
    return out


def _mm_colour(v: str | None) -> str | None:
    """a CSS colour as Lout's `rgb r g b`, or None"""
    if not v:
        return None
    v = v.strip().lower().replace('!important', '').strip()
    named = {'white': '#ffffff', 'black': '#000000', 'red': '#ff0000', 'green': '#008000', 'blue': '#0000ff',
             'yellow': '#ffff00', 'orange': '#ffa500', 'grey': '#808080', 'gray': '#808080', 'lightgrey': '#d3d3d3',
             'lightgray': '#d3d3d3', 'lightblue': '#add8e6', 'lightgreen': '#90ee90', 'pink': '#ffc0cb',
             'purple': '#800080', 'navy': '#000080', 'teal': '#008080', 'gold': '#ffd700', 'silver': '#c0c0c0',
             'darkgreen': '#006400', 'darkblue': '#00008b', 'darkred': '#8b0000', 'lightyellow': '#ffffe0',
             'lavender': '#e6e6fa', 'beige': '#f5f5dc', 'brown': '#a52a2a', 'cyan': '#00ffff', 'magenta': '#ff00ff',
             'darkgrey': '#a9a9a9', 'darkgray': '#a9a9a9', 'whitesmoke': '#f5f5f5', 'ivory': '#fffff0',
             'salmon': '#fa8072', 'tomato': '#ff6347', 'coral': '#ff7f50', 'khaki': '#f0e68c', 'olive': '#808000',
             'maroon': '#800000', 'aqua': '#00ffff', 'lime': '#00ff00', 'violet': '#ee82ee', 'indigo': '#4b0082',
             'crimson': '#dc143c', 'skyblue': '#87ceeb', 'steelblue': '#4682b4', 'royalblue': '#4169e1',
             'transparent': None, 'none': None}
    if v in named:
        v = named[v]
        if v is None:
            return None
    m = re.fullmatch(r'#([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})', v)
    if m:
        h = m.group(1)
        if len(h) in (3, 4):
            h = ''.join(c * 2 for c in h[:3])
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    else:
        m = re.fullmatch(r'rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)[^)]*\)', v)
        if not m:
            return None
        r, g, b = (min(255, int(x)) / 255 for x in m.groups())
    return 'rgb %.3f %.3f %.3f' % (r, g, b)


def _mm_tint(c: str | None, k: float) -> str | None:
    """a Lout colour mixed with white (k of white): a background behind lines and text"""
    if not c:
        return c
    r, g, b = (float(x) for x in c.split()[1:4])
    return 'rgb %.3f %.3f %.3f' % tuple(v + (1 - v) * k for v in (r, g, b))


def _mm_px(v: str | None, default: float) -> float:
    """a CSS width such as 2px as cm (a pixel drawn as 0.75 point)"""
    m = re.match(r'\s*([\d.]+)\s*(px)?', v or '')
    return float(m.group(1)) * 0.75 * _MM_PT if m else default


def _mermaid_parse(src: str):
    """a flowchart -> a dict (dir, nodes, order, edges, groups, node_group), or None when src is not a flowchart"""
    text = src.replace('\r', '')
    text = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', text, flags=re.S)   # a YAML front matter (title, config)
    text = re.sub(r'%%\{.*?\}%%', '', text, flags=re.S)                     # an init directive
    body = []
    for l in text.split('\n'):
        body.extend(_mm_statements(l))
    if not body:
        return None
    m = re.match(r'(?:graph|flowchart(?:-elk)?)\b\s*(TB|TD|BT|LR|RL|<|>|\^|v)?\s*$', body[0], re.I)
    if not m:
        return None
    direction = {'<': 'RL', '>': 'LR', '^': 'BT', 'V': 'TD', 'TB': 'TD'}.get((m.group(1) or 'TD').upper(), (m.group(1) or 'TD').upper())
    nodes: dict = {}
    order: list = []
    edges: list = []
    classes: dict = {}
    class_lines: list = []
    groups: dict = {}                                 # subgraph id -> title, parent, direction
    node_group: dict = {}                             # node -> the innermost subgraph it was named in first
    link_styles: list = []
    open_groups: list = []
    for st in body[1:]:
        low = st.lower()
        if re.match(r'subgraph\b', low):
            rest = st[8:].strip()
            gm = re.match(r'(' + _MM_ID + r')\s*\[(.*)\]\s*$', rest)
            if gm:
                gid, title = gm.group(1), _mm_text(gm.group(2))
            elif rest.startswith('"'):
                gid = title = _mm_text(rest)
            elif rest:
                gid, title = rest, _mm_text(rest)
            else:
                gid, title = '#%d' % len(groups), ''
            while gid in groups:
                gid += "'"
            groups[gid] = {'title': title, 'parent': open_groups[-1] if open_groups else None, 'dir': None}
            open_groups.append(gid)
            continue
        if low == 'end':
            if open_groups:
                open_groups.pop()
            continue
        if low.startswith('direction '):
            if open_groups:
                groups[open_groups[-1]]['dir'] = low.split()[1].upper()
            continue
        if low.startswith('linkstyle '):
            p = st.split(None, 2)
            if len(p) == 3:
                link_styles.append((p[1], _mm_style(p[2])))
            continue
        if low.startswith(('click ', 'acctitle', 'accdescr', 'title ')):
            continue
        if low.startswith('style '):
            p = st.split(None, 2)
            if len(p) == 3:
                for nid in p[1].split(','):
                    if nid in groups:
                        groups[nid]['style'] = _mm_style(p[2])
                        continue
                    if nid not in nodes:
                        nodes[nid] = {'label': nid, 'shape': 'rect', 'style': {}, 'named': False}
                        order.append(nid)
                    nodes[nid]['style'].update(_mm_style(p[2]))
            continue
        if low.startswith('classdef '):
            p = st.split(None, 2)
            if len(p) == 3:
                for c in p[1].split(','):
                    classes[c] = _mm_style(p[2])
            continue
        if low.startswith('class '):
            p = st.split()
            if len(p) >= 3:
                class_lines.append((p[1].split(','), p[2]))   # applied at the end: a node may be named later
            continue
        # a chain: A & B --> C -- text --> D
        rest, prev = st, None
        while rest:
            group = []
            while True:
                r = _mm_node(rest, nodes, order)
                if not r:
                    break
                group.append(r[0])
                if open_groups and r[0] not in node_group and r[0] not in groups:
                    node_group[r[0]] = open_groups[-1]
                rest = r[1]
                mm = re.match(r'\s*&\s*', rest)
                if not mm:
                    break
                rest = rest[mm.end():]
            if not group:
                break
            if prev:
                for a in prev[0]:
                    for b in group:
                        edges.append(dict(zip(('a', 'b', 'label', 'dashed', 'thick', 'arrow'), (a, b) + prev[1])))
            em = _MM_EDGE.match(rest)
            if not em:
                break
            op = em.group('op')
            key = next((k for k in ('l1', 'l4', 'l5', 'l6', 'l7', 'l8') if em.group(k) is not None), None)
            label = em.group(key) if key else ''
            base = op
            if key:                                   # the arrow itself, without its text (which may hold = or .)
                s0, s1 = em.span(key)
                base = em.string[em.start('op'):s0] + em.string[s1:em.end('op')]
            base = base.replace('|', '').replace(' ', '')
            dashed = '.' in base
            thick = '=' in base
            head = base[-1:]
            both = base[:1] == '<' or (base[:1] in ('o', 'x') and head in ('>', 'o', 'x'))
            arrow = 'both' if both else 'yes' if head in ('>', 'o', 'x') else 'no'
            if '~' in base:
                arrow = 'hidden'                      # ~~~: an invisible link, kept for the ranks only
            elif head == 'o':
                arrow += ':circle'
            elif head == 'x':
                arrow += ':cross'
            prev = (group, (_mm_text(label), dashed, thick, arrow))
            rest = rest[em.end():]
    for ids, c in class_lines:
        for nid in ids:
            if nid in nodes:
                nodes[nid].setdefault('classes', []).append(c)
    for idx, spec in link_styles:                    # linkStyle 0,2 stroke:#f00  /  linkStyle default ...
        for i in (range(len(edges)) if idx.lower() == 'default' else
                  [int(x) for x in idx.split(',') if x.strip().isdigit()]):
            if 0 <= i < len(edges):
                edges[i].setdefault('style', {}).update(spec)
    # a subgraph's id used as a node: an arrow to or from the whole group (drawn to its frame). A subgraph with no
    # node of its own is a box with its title instead
    members_of = {g: [] for g in groups}
    for n in order:
        g = node_group.get(n)
        while g is not None:
            members_of[g].append(n)
            g = groups[g]['parent']
    grefs = set()
    for g in groups:
        if g in nodes and not nodes[g]['named']:
            if members_of[g]:
                del nodes[g]
                order.remove(g)
                grefs.add(g)
            else:
                nodes[g]['label'] = groups[g]['title'] or g
    for g in [g for g in groups if not members_of[g] and g not in grefs]:
        if g not in nodes:                             # an empty subgraph: a frame with nothing in it is not drawn
            pass
    edges = [e for e in edges if (e['a'] in nodes or e['a'] in grefs) and (e['b'] in nodes or e['b'] in grefs)]
    for nid in nodes:                                 # classDef colours (default first), then the node's own style
        st = dict(classes.get('default', {}))
        for c in nodes[nid].get('classes', []):
            st.update(classes.get(c, {}))
        st.update(nodes[nid]['style'])
        nodes[nid]['style'] = st
    if not nodes:
        return None
    return {'dir': direction, 'nodes': nodes, 'order': order, 'edges': edges, 'groups': groups,
            'node_group': {n: g for n, g in node_group.items() if n in nodes}, 'grefs': grefs,
            'members': members_of}


# --- text: measured and set --------------------------------------------------------------------------------

def _mm_w(s: str, pt: float, bold: bool = False) -> float:
    tab = _MM_HELVB if bold else _MM_HELV
    t = 0
    for ch in s:
        o = ord(ch)
        t += tab[o - 32] if 32 <= o <= 126 else 1000 if o >= 0x2e80 else 600
    return t * pt * _MM_PT / 1000


_MM_EMPH = re.compile(r'\*\*(.+?)\*\*|(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])')


def _mm_line_w(line: str, pt: float, bold: bool = False) -> float:
    """a label line's width in cm, with its **bold** and *italic* parts"""
    w, pos = 0.0, 0
    for m in _MM_EMPH.finditer(line):
        w += _mm_w(line[pos:m.start()], pt, bold)
        w += _mm_w(m.group(1), pt, True) if m.group(1) is not None else _mm_w(m.group(2), pt, bold)
        pos = m.end()
    w += _mm_w(line[pos:], pt, bold)
    return w * 1.02 + 0.03


def _mm_text_size(lines: list, pt: float, bold: bool = False) -> tuple:
    w = max([_mm_line_w(l, pt, bold) for l in lines] or [0.0])
    n = max(1, len(lines))
    return w, (n + 0.2 * (n - 1)) * pt * _MM_PT


def _mm_text_obj(lines: list, pt: float, bold: bool = False, colour: str | None = None, align: str = 'c') -> str:
    """lines of text as a Lout object: each line a strut high (so lines are evenly spaced whatever their letters)"""
    gap = {'c': '|0.5rt ', 'r': '|1rt ', 'l': ''}[align]
    parts = ['%s@VStrut { %s }' % (gap, _mm_inline(l) if l.strip() else '{}') for l in (lines or [''])]
    obj = '{ Helvetica %s %gp } @Font @OneCol { %s }' % ('Bold' if bold else 'Base', pt, ' //0.2f '.join(parts))
    if colour:
        obj = '{ %s } @Colour { %s }' % (colour, obj)
    return obj


def _mm_label_lines(label: str, width: int = 26) -> list:
    """a label's lines: its own breaks (<br>, \\n), and a long line wrapped at a space near width characters"""
    out = []
    for part in re.split(r'<br\s*/?>|\\n|\n', label, flags=re.I):
        cur = ''
        for w in part.split():
            if cur and len(_mm_plain(cur)) + 1 + len(_mm_plain(w)) > width:
                out.append(cur)
                cur = w
            else:
                cur = (cur + ' ' + w) if cur else w
        out.append(cur)
    # markdown emphasis wrapped onto two lines is closed at the end of the one and opened again on the next
    for mark in ('**', '*'):
        on = False
        for i, l in enumerate(out):
            if on:
                l = mark + l
            n = len(re.findall(re.escape(mark) if mark == '**' else r'(?<!\*)\*(?!\*)', l))
            on = n % 2 == 1
            out[i] = l + mark if on else l
    while len(out) > 1 and not out[-1].strip():
        out.pop()
    return out or ['']


def _mm_plain(t: str) -> str:
    """a label line as printed: without its markdown emphasis marks"""
    return re.sub(r'\*\*(.+?)\*\*|\*(.+?)\*', lambda m: m.group(1) or m.group(2), t)


def _mm_inline(t: str) -> str:
    """a label line as Lout: escaped, with markdown **bold** and *italic* (mermaid's markdown strings) drawn so"""
    out, pos = [], 0
    for m in _MM_EMPH.finditer(t):
        out.append(lout_escape(t[pos:m.start()]))
        out.append('@B { %s }' % lout_escape(m.group(1)) if m.group(1) is not None else '@I { %s }' % lout_escape(m.group(2)))
        pos = m.end()
    out.append(lout_escape(t[pos:]))
    return ''.join(out)


# --- shapes ----------------------------------------------------------------------------------------------------

def _mm_arc(cx: float, cy: float, r: float, a0: float, a1: float, step: float = 15.0) -> list:
    """points along a circle's arc from angle a0 to a1 (degrees, anticlockwise, y upwards)"""
    n = max(1, int(_mmath.ceil(abs(a1 - a0) / step)))
    return [(cx + r * _mmath.cos(_mmath.radians(a0 + (a1 - a0) * k / n)),
             cy + r * _mmath.sin(_mmath.radians(a0 + (a1 - a0) * k / n))) for k in range(n + 1)]


def _mm_shape_size(shape: str, tw: float, th: float) -> tuple:
    """a node's (width, height) in cm round text tw by th"""
    if shape in ('circle', 'dcircle'):
        d = max(_mmath.hypot(tw, th) + 0.3, 0.9)
        return (d + 0.24, d + 0.24) if shape == 'dcircle' else (d, d)
    if shape == 'dot':
        return 0.32, 0.32
    if shape == 'stopcircle':
        return 0.46, 0.46
    if shape == 'diamond':
        h = 2 * th + 0.6
        w = tw / (1 - th / h) + 0.5
        return max(w, h * 1.3), h
    w, h = tw + 0.64, max(th + 0.44, 0.85)
    if shape == 'stadium':
        w += h * 0.45
    elif shape == 'hexagon':
        w += h * 0.55
    elif shape in ('lean_r', 'lean_l', 'trap', 'trap_alt'):
        w += h * 0.7
    elif shape == 'odd':
        w += h * 0.35
    elif shape == 'subroutine':
        w += 0.3
    elif shape == 'cyl':
        h += 0.36
    elif shape == 'text':
        w, h = tw + 0.2, th + 0.2
    return max(w, 1.3 if shape != 'text' else 0.2), h


def _mm_inside(shape: str, w: float, h: float, dx: float, dy: float) -> bool:
    """is the point (dx, dy) from the centre of a shape w by h inside it (dy downwards)"""
    hw, hh = w / 2, h / 2
    if abs(dx) > hw + 1e-9 or abs(dy) > hh + 1e-9:
        return False
    u = (hh - dy) / h if h else 0                   # 0 at the bottom, 1 at the top
    if shape in ('circle', 'dcircle', 'dot', 'stopcircle', 'start', 'end', 'ring'):
        return dx * dx + dy * dy <= hw * hw
    if shape in ('diamond', 'choice'):
        return abs(dx) / hw + abs(dy) / hh <= 1
    if shape == 'stadium':
        ax = max(0.0, abs(dx) - (hw - hh))
        return ax * ax + dy * dy <= hh * hh
    if shape in ('round', 'state'):
        r = min(0.16, hh, hw)
        ax, ay = max(0.0, abs(dx) - (hw - r)), max(0.0, abs(dy) - (hh - r))
        return ax * ax + ay * ay <= r * r
    if shape == 'hexagon':
        return abs(dx) <= hw - h * 0.3 * abs(dy) / hh
    s = h * 0.35
    if shape == 'lean_r':
        return -hw + s * u <= dx <= hw - s + s * u
    if shape == 'lean_l':
        return -hw + s - s * u <= dx <= hw - s * u
    if shape == 'trap':
        return -hw + s * u <= dx <= hw - s * u
    if shape == 'trap_alt':
        return -hw + s - s * u <= dx <= hw - s + s * u
    if shape == 'cyl':
        e = 0.14
        for cy in (-hh + e, hh - e):                 # the round top and bottom
            if (dy < -hh + e and cy < 0) or (dy > hh - e and cy > 0):
                return (dx / hw) ** 2 + ((dy - cy) / e) ** 2 <= 1
        return True
    return True


def _mm_clip(p_out: tuple, c_in: tuple, shape: str, cx: float, cy: float, w: float, h: float) -> tuple:
    """where the segment from p_out (outside) to c_in (inside the shape centred at cx, cy) crosses its outline"""
    if _mm_inside(shape, w, h, p_out[0] - cx, p_out[1] - cy):
        return p_out
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        x = p_out[0] + (c_in[0] - p_out[0]) * mid
        y = p_out[1] + (c_in[1] - p_out[1]) * mid
        if _mm_inside(shape, w, h, x - cx, y - cy):
            hi = mid
        else:
            lo = mid
    return (p_out[0] + (c_in[0] - p_out[0]) * hi, p_out[1] + (c_in[1] - p_out[1]) * hi)


def _mm_ow(width: float) -> str:
    """a node outline's width as Lout: PostScript strokes it twice as wide and clips it to the inside, the SVG
    route (no Ghostscript) strokes it as given, centred: half as much there, so both print the same"""
    return '@BackEnd @Case { SVG @Yield { %.4fc } else @Yield { %.4fc } }' % (width / 2, width)


class _MMCanvas:
    """a drawing in cm, y downwards; lout() sets it as one Lout @Diag object of its exact size"""

    def __init__(self):
        self.items = []

    def shape(self, kind, cx, cy, w, h, fill=None, stroke=None, width=0.026, dash=False, z=2, radius=0.16):
        self.items.append((z, len(self.items), 'shape', (kind, cx, cy, w, h, fill, stroke, width, dash, radius)))

    def text(self, cx, cy, lines, pt, bold=False, colour=None, bg=None, align='c', z=5, angle=0):
        tw, th = _mm_text_size(lines, pt, bold)
        self.items.append((z, len(self.items), 'text', (cx, cy, lines, pt, bold, colour, bg, align, tw, th, angle)))
        return tw, th

    def line(self, pts, head=None, tail=None, dash=None, width=0.026, colour=None, z=1, arrow=(0.24, 0.17)):
        """a polyline; head / tail: None, 'solid', 'open', 'circle' or 'cross' at its last / first point"""
        pts = [p for i, p in enumerate(pts) if i == 0 or abs(p[0] - pts[i - 1][0]) + abs(p[1] - pts[i - 1][1]) > 1e-4]
        if len(pts) < 2:
            return
        for end, (p, q) in (('head', (pts[-1], pts[-2])), ('tail', (pts[0], pts[1]))):
            if (head if end == 'head' else tail) == 'cross':   # an X across the line near its end
                L = _mmath.hypot(p[0] - q[0], p[1] - q[1]) or 1
                ux, uy = (p[0] - q[0]) / L, (p[1] - q[1]) / L
                cx, cy = p[0] - ux * 0.14, p[1] - uy * 0.14
                for sx in (1, -1):
                    dx, dy = (ux + sx * -uy) * 0.1, (uy + sx * ux) * 0.1
                    self.items.append((z, len(self.items), 'line', ([(cx - dx, cy - dy), (cx + dx, cy + dy)],
                                                                     None, None, None, max(width, 0.03), colour, arrow)))
                if end == 'head':
                    head = None
                else:
                    tail = None
        self.items.append((z, len(self.items), 'line', (pts, head, tail, dash, width, colour, arrow)))

    def curve(self, p0, p1, p2, p3, head=None, tail=None, dash=None, width=0.026, colour=None, z=1, arrow=(0.24, 0.17)):
        self.items.append((z, len(self.items), 'curve', ((p0, p1, p2, p3), head, tail, dash, width, colour, arrow)))

    def bbox(self):
        xs, ys = [], []
        for _z, _i, kind, a in self.items:
            if kind == 'shape':
                _k, cx, cy, w, h = a[:5]
                xs += [cx - w / 2, cx + w / 2]
                ys += [cy - h / 2, cy + h / 2]
            elif kind == 'text':
                cx, cy, tw, th, bg = a[0], a[1], a[8], a[9], a[6]
                m = 0.06 if bg else 0
                if a[10]:                              # turned: its box round the turned text, centred
                    t = _mmath.radians(a[10])
                    tw, th = (abs(tw * _mmath.cos(t)) + abs(th * _mmath.sin(t)),
                              abs(tw * _mmath.sin(t)) + abs(th * _mmath.cos(t)))
                    x0 = cx - tw / 2
                else:
                    x0 = cx - tw / 2 if a[7] == 'c' else cx if a[7] == 'l' else cx - tw
                xs += [x0 - m, x0 + tw + m]
                ys += [cy - th / 2 - m, cy + th / 2 + m]
            else:
                for p in a[0]:
                    xs.append(p[0])
                    ys.append(p[1])
        if not xs:
            return 0, 0, 1, 1
        return min(xs), min(ys), max(xs), max(ys)

    def lout(self, pad: float = 0.08) -> tuple:
        """(the Lout @Diag object, its width, its height) in cm"""
        x0, y0, x1, y1 = self.bbox()
        W, H = x1 - x0 + 2 * pad, y1 - y0 + 2 * pad

        def P(x, y):
            return '{%.3fc %.3fc}' % (x - x0 + pad, y1 - y + pad)
        out = ['@Diag arrowlength { 0.26c } {', '%.3fc @Wide %.3fc @High {}' % (W, H), '//']
        # the words are laid over the drawing, each at its place (inside @Diag a translated object is set twice,
        # once clipped away: its words would be in the PDF twice, the hidden copy found by search and copy)
        words = []
        for _z, _i, kind, a in sorted(self.items, key=lambda t: (t[0], t[1])):
            if kind == 'shape':
                out.extend(self._shape_lout(P, *a))
            elif kind == 'text':
                cx, cy, lines, pt, bold, colour, bg, align, tw, th, angle = a
                if angle:
                    align = 'c'
                elif align == 'l':
                    cx += tw / 2
                elif align == 'r':
                    cx -= tw / 2
                obj = '@HContract @VContract { %s }' % _mm_text_obj(lines, pt, bold, colour, align)
                bw, bh = tw, th
                if angle:
                    obj = '%gd @Rotate { %s }' % (angle, obj)
                    t = _mmath.radians(angle)
                    bw, bh = (abs(tw * _mmath.cos(t)) + abs(th * _mmath.sin(t)),
                              abs(tw * _mmath.sin(t)) + abs(th * _mmath.cos(t)))
                if bg:
                    out.append('@Box translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } margin { 0c } '
                               'outlinestyle { noline } paint { %s } {}' % (P(cx, cy), bw + 0.12, bh + 0.12, bg))
                X, Y = cx - x0 + pad, cy - y0 + pad
                hx, hy = max(min(X, W - X), bw / 2 + 0.02), max(min(Y, H - Y), bh / 2 + 0.02)
                obj = '{ //%.3fc { %.3fc @High { /0.5rt %s } } }' % (max(0.0, Y - hy), 2 * hy, obj)
                words.append('{ |%.3fc { %.3fc @Wide { |0.5rt %s } } }' % (max(0.0, X - hx), 2 * hx, obj))
            else:
                pts, head, tail, dash, width, colour, (alen, awid) = a
                common = 'pathwidth { %.3fc } pathcolour { %s }' % (width, colour or _MM_INK)
                if dash == 'dashed':
                    common += ' pathstyle { dashed } pathdashlength { 0.14c }'
                elif dash == 'dotted':
                    common += ' pathstyle { dashed } pathdashlength { 0.05c }'
                common += ' arrowlength { %.3fc } arrowwidth { %.3fc }' % (alen, awid)

                def arrow_opts(fwd, back):
                    o = []
                    if fwd and back:
                        o.append('arrow { both }')
                    elif fwd:
                        o.append('arrow { yes }')
                    elif back:
                        o.append('arrow { back }')
                    else:
                        o.append('arrow { no }')
                    sty = {'solid': 'solid', 'open': 'open', 'circle': 'circle', 'cross': 'solid', 'halfopen': 'halfopen'}
                    if fwd:
                        o.append('arrowstyle { %s }' % sty.get(fwd, 'solid'))
                    if back:
                        o.append('backarrowstyle { %s }' % sty.get(back, 'solid'))
                    return ' '.join(o)
                if kind == 'curve':
                    p0, p1, p2, p3 = pts
                    out.append('@Link path { bezier } from { %s } to { %s } frompt { %s } topt { %s } %s %s' % (
                        P(*p0), P(*p3), P(*p1), P(*p2), common, arrow_opts(head, tail)))
                    continue
                n = len(pts) - 1
                for i in range(n):
                    fwd = head if i == n - 1 else None
                    back = tail if i == 0 else None
                    out.append('@Link path { line } from { %s } to { %s } %s %s' % (
                        P(*pts[i]), P(*pts[i + 1]), common, arrow_opts(fwd, back)))
        out.append('}')
        if words:
            # (an object overstruck takes the size of the last one: the drawing's own size comes last)
            return '@OneRow { { %s }\n//0io %s\n//0io { %.3fc @Wide %.3fc @High {} } }' % (
                '\n'.join(out), '\n//0io '.join(words), W, H), W, H
        return '\n'.join(out), W, H

    @staticmethod
    def _shape_lout(P, kind, cx, cy, w, h, fill, stroke, width, dash, radius):
        opts = 'margin { 0c } outlinewidth { %s } outlinecolour { %s }' % (_mm_ow(width), stroke or _MM_NODE_LINE)
        opts += ' paint { %s }' % fill if fill else ''
        if dash:
            opts += ' outlinestyle { dashed } outlinedashlength { 0.12c }'
        if kind == 'none':
            return []
        if kind in ('rect', 'subroutine', 'odd_rect', 'note', 'text_box'):
            out = ['@Box translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } %s {}' % (P(cx, cy), w, h, opts)]
            if kind == 'subroutine':
                for dx in (-w / 2 + 0.13, w / 2 - 0.13):
                    out.append('@Link path { line } from { %s } to { %s } pathwidth { %.3fc } pathcolour { %s }' % (
                        P(cx + dx, cy - h / 2), P(cx + dx, cy + h / 2), width, stroke or _MM_NODE_LINE))
            return out
        if kind in ('circle', 'dot', 'stopcircle', 'dcircle'):
            out = ['@Circle translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } %s {}' % (P(cx, cy), w, w, opts)]
            if kind == 'dcircle':
                out.append('@Circle translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } margin { 0c } '
                           'outlinewidth { %s } outlinecolour { %s } {}' % (P(cx, cy), w - 0.24, w - 0.24, _mm_ow(width),
                                                                                stroke or _MM_NODE_LINE))
            if kind == 'stopcircle':
                out.append('@Circle translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } margin { 0c } '
                           'outlinestyle { noline } paint { %s } {}' % (P(cx, cy), w * 0.55, w * 0.55, stroke or _MM_INK))
            return out
        if kind == 'diamond':
            return ['@Diamond translate { CTR to %s } hsize { %.3fc } vsize { %.3fc } %s {}' % (P(cx, cy), w, h, opts)]
        # an outline of its own: points from the bottom left corner, y upwards; [c] an arc about c
        s = h * 0.35
        if kind == 'pie':                             # a slice: its outline given (in the radius's place)
            pts = radius
        elif kind in ('round', 'state', 'frame'):
            r = min(radius, h / 2, w / 2)
            pts = (_mm_arc(w - r, r, r, -90, 0) + _mm_arc(w - r, h - r, r, 0, 90) + _mm_arc(r, h - r, r, 90, 180)
                   + _mm_arc(r, r, r, 180, 270))
            pts.append(pts[0])
        elif kind == 'stadium':
            r = h / 2
            pts = _mm_arc(w - r, r, r, -90, 90) + _mm_arc(r, r, r, 90, 270)
            pts.append(pts[0])
        elif kind == 'hexagon':
            i = h * 0.3
            pts = [(i, 0), (w - i, 0), (w, h / 2), (w - i, h), (i, h), (0, h / 2), (i, 0)]
        elif kind == 'lean_r':
            pts = [(0, 0), (w - s, 0), (w, h), (s, h), (0, 0)]
        elif kind == 'lean_l':
            pts = [(s, 0), (w, 0), (w - s, h), (0, h), (s, 0)]
        elif kind == 'trap':
            pts = [(0, 0), (w, 0), (w - s, h), (s, h), (0, 0)]
        elif kind == 'trap_alt':
            pts = [(s, 0), (w - s, 0), (w, h), (0, h), (s, 0)]
        elif kind == 'odd':
            pts = [(0, 0), (w, 0), (w, h), (0, h), (h * 0.3, h / 2), (0, 0)]
        elif kind == 'cyl':
            e = 0.14
            pts = [(w / 2 * (1 - _mmath.cos(_mmath.pi * k / 12)), e * (1 - _mmath.sin(_mmath.pi * k / 12))) for k in range(13)]
            pts += [(w / 2 * (1 - _mmath.cos(_mmath.pi * k / 12)), h - e + e * _mmath.sin(_mmath.pi * k / 12)) for k in range(12, -1, -1)]
            pts.append(pts[0])
        elif kind == 'folded':                       # a note: its top right corner folded
            f = min(0.25, h / 3)
            pts = [(0, 0), (w, 0), (w, h - f), (w - f, h), (0, h), (0, 0)]
        else:
            pts = [(0, 0), (w, 0), (w, h), (0, h), (0, 0)]
        # (arcs as short lines: the SVG route draws a run of arcs in one outline wrongly; eight points a line)
        words = [p if isinstance(p, str) else '%.3fc %.3fc' % p for p in pts]
        outline = '\n'.join(' '.join(words[i:i + 8]) for i in range(0, len(words), 8))
        # (a node with an outline of its own has no CTR tag; its translate point {0 0} is taken at its centre)
        out = ['@Node translate { {0 0} to %s } hsize { %.3fc } vsize { %.3fc } outline { %s } %s {}' % (P(cx, cy), w, h, outline, opts)]
        if kind == 'cyl':                             # the front of the top
            e = 0.14
            front = [(cx - w / 2 * _mmath.cos(_mmath.pi * k / 12), cy - h / 2 + e + e * _mmath.sin(_mmath.pi * k / 12)) for k in range(13)]
            for a, b in zip(front, front[1:]):
                out.append('@Link path { line } from { %s } to { %s } pathwidth { %.3fc } pathcolour { %s }' % (
                    P(*a), P(*b), width, stroke or _MM_NODE_LINE))
        if kind == 'folded':
            f = min(0.25, h / 3)
            out.append('@Link path { line } from { %s } to { %s } pathwidth { %.3fc } pathcolour { %s }' % (
                P(cx + w / 2 - f, cy - h / 2), P(cx + w / 2 - f, cy - h / 2 + f), width, stroke or _MM_NODE_LINE))
            out.append('@Link path { line } from { %s } to { %s } pathwidth { %.3fc } pathcolour { %s }' % (
                P(cx + w / 2 - f, cy - h / 2 + f), P(cx + w / 2, cy - h / 2 + f), width, stroke or _MM_NODE_LINE))
        return out


# --- layered layout (flowcharts, state, class and ER diagrams) --------------------------------------------------

def _mm_crossings(segs, pos) -> int:
    """crossings between two layers: segs are (upper, lower) pairs"""
    seq = [pos[b] for _a, b in sorted(segs, key=lambda s: (pos[s[0]], pos[s[1]]))]
    count = 0

    def sort(a):
        nonlocal count
        if len(a) <= 1:
            return a
        m = len(a) // 2
        left, right = sort(a[:m]), sort(a[m:])
        out, i, j = [], 0, 0
        while i < len(left) and j < len(right):
            if right[j] < left[i]:
                out.append(right[j])
                count += len(left) - i
                j += 1
            else:
                out.append(left[i])
                i += 1
        return out + left[i:] + right[j:]
    sort(seq)
    return count


def _mm_pav(targets: list, weights: list, gaps: list) -> list:
    """places x minimising sum w (x - t)^2 with x[i+1] - x[i] >= gaps[i] (pool adjacent violators)"""
    S = [0.0]
    for g in gaps:
        S.append(S[-1] + g)
    blocks = []                                       # [sum w*y, sum w, count]
    for t, w, s in zip(targets, weights, S):
        blocks.append([w * (t - s), w, 1])
        while len(blocks) > 1 and blocks[-2][0] * blocks[-1][1] >= blocks[-1][0] * blocks[-2][1]:
            b = blocks.pop()
            blocks[-1][0] += b[0]
            blocks[-1][1] += b[1]
            blocks[-1][2] += b[2]
    out = []
    for sw, w, c in blocks:
        out += [sw / w] * c
    return [y + s for y, s in zip(out, S)]


def _mm_layered(sizes: dict, edges: list, groups: dict, node_group: dict, direction: str,
                grefs=frozenset(), loops: dict | None = None, gap: float = 1.0) -> dict:
    """a layered (Sugiyama) layout. sizes: node -> (width, height) cm; edges: dicts with a, b and lsize (the
    label's (w, h) or None); groups: id -> {parent, tw, th} (title size); node_group: node -> innermost group;
    grefs: group ids used as edge ends; loops: node -> room beside it for a loop. Returns centres, edge paths
    (page points from a to b, ends at the nodes' centres or on a group's frame), label centres and frames."""
    horiz = direction in ('LR', 'RL')
    ids = list(sizes)
    index = {n: i for i, n in enumerate(ids)}
    osz = {n: sizes[n][1] if horiz else sizes[n][0] for n in ids}
    rsz = {n: sizes[n][0] if horiz else sizes[n][1] for n in ids}
    loops = loops or {}

    def gpath(g):
        p = []
        while g is not None:
            p.append(g)
            g = groups[g]['parent']
        return p[::-1]
    mem = {g: [n for n in ids if g in gpath(node_group.get(n))] for g in groups}
    groups = {g: v for g, v in groups.items() if mem[g]}       # a frame round nothing is not drawn

    def gpath2(g):
        return [x for x in gpath(g) if x in groups]
    ingroup = {n: (gpath2(node_group.get(n)) or [None])[-1] for n in ids}

    def lca(g1, g2):
        p1, p2 = gpath2(g1), gpath2(g2)
        k = 0
        while k < len(p1) and k < len(p2) and p1[k] == p2[k]:
            k += 1
        return p1[k - 1] if k else None

    # the edges as the layout sees them: a group's end is its first node (arrow in) or last (arrow out)
    lay = []
    for ei, e in enumerate(edges):
        a, b = e['a'], e['b']
        if a in grefs:
            a = mem[a][-1] if a in mem and mem[a] else None
        if b in grefs:
            b = mem[b][0] if b in mem and mem[b] else None
        if a is None or b is None or a not in sizes or b not in sizes or a == b:
            lay.append(None)
            continue
        lay.append((a, b))
    # cycles: the edges back (found depth first, in the order written) are turned round for the ranks
    succ = {n: [] for n in ids}
    for ei, ab in enumerate(lay):
        if ab:
            succ[ab[0]].append((ab[1], ei))
    state, back = {}, set()
    for root in ids:
        if root in state:
            continue
        stack = [(root, iter(succ[root]))]
        state[root] = 1
        while stack:
            u, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[u] = 2
                stack.pop()
                continue
            v, ei = nxt
            if state.get(v) == 1:
                back.add(ei)
            elif v not in state:
                state[v] = 1
                stack.append((v, iter(succ[v])))
    dag = []                                          # (upper, lower, edge index)
    for ei, ab in enumerate(lay):
        if ab:
            dag.append((ab[1], ab[0], ei) if ei in back else (ab[0], ab[1], ei))
    # ranks: longest path from the sources, then each source moved down next to its first successor
    preds = {n: [] for n in ids}
    succs = {n: [] for n in ids}
    for u, v, _ in dag:
        preds[v].append(u)
        succs[u].append(v)
    indeg = {n: len(preds[n]) for n in ids}
    topo = [n for n in ids if indeg[n] == 0]
    k = 0
    while k < len(topo):
        u = topo[k]
        k += 1
        for v in succs[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                topo.append(v)
    topo += [n for n in ids if n not in set(topo)]
    rank = {n: 0 for n in ids}
    for u in topo:
        for v in succs[u]:
            rank[v] = max(rank[v], rank[u] + 1)
    for u in reversed(topo):
        if not preds[u] and succs[u]:
            rank[u] = min(rank[v] for v in succs[u]) - 1
    if ids:
        base = min(rank.values())
        for n in ids:
            rank[n] -= base
    R = max(rank.values()) + 1 if ids else 1
    if direction in ('BT', 'RL'):
        for n in ids:
            rank[n] = R - 1 - rank[n]
    # chains: an edge over several ranks passes through a dummy point in each rank between
    chains = {}
    items_rank = dict(rank)
    igroup = dict(ingroup)
    isize = dict(osz)
    kind = {n: 'n' for n in ids}
    for u, v, ei in dag:
        ru, rv = rank[u], rank[v]
        step = 1 if rv > ru else -1
        chain = [u]
        g = lca(ingroup[u], ingroup[v])
        for r in range(ru + step, rv, step):
            d = ('d', ei, r)
            items_rank[d] = r
            igroup[d] = g
            isize[d] = 0.0
            kind[d] = 'd'
            chain.append(d)
        chain.append(v)
        chains[ei] = chain
    # a group holds a place in every rank it spans, so that its frame is a rectangle nothing else enters
    span = {}
    for g in groups:
        rs_ = [rank[n] for n in mem[g]]
        span[g] = (min(rs_), max(rs_))
    present = set()
    for it, r in items_rank.items():
        for g in gpath2(igroup[it]):
            present.add((g, r))
    for g, (r0, r1) in span.items():
        for r in range(r0, r1 + 1):
            if (g, r) not in present:
                s = ('s', g, r)
                items_rank[s] = r
                igroup[s] = g
                isize[s] = 0.0
                kind[s] = 's'
                for g2 in gpath2(g):
                    present.add((g2, r))
    layers = [[] for _ in range(R)]
    up = {it: [] for it in items_rank}
    down = {it: [] for it in items_rank}
    segs = [[] for _ in range(R)]
    for chain in chains.values():
        for a, b in zip(chain, chain[1:]):
            if items_rank[a] > items_rank[b]:
                a, b = b, a
            down[a].append(b)
            up[b].append(a)
            segs[items_rank[a]].append((a, b))
    # first order: as written, a dummy after the node it leaves
    key0 = {}
    for it in items_rank:
        if kind[it] == 'n':
            key0[it] = index[it]
        elif kind[it] == 'd':
            key0[it] = index[chains[it[1]][0]] + 0.5
        else:
            key0[it] = sum(index[n] for n in mem[it[1]]) / len(mem[it[1]])
    for it in sorted(items_rank, key=lambda t: key0[t]):
        layers[items_rank[it]].append(it)

    def tree_sort(layer, key, gkey):
        kids = {}
        seen = set()
        for x in layer:
            kids.setdefault(igroup[x], []).append(('n', x))
            p = gpath2(igroup[x])
            for i in range(len(p) - 1, -1, -1):
                if p[i] in seen:
                    break
                seen.add(p[i])
                kids.setdefault(p[i - 1] if i else None, []).append(('g', p[i]))
        out = []

        def flat(p):
            for t, x in sorted(kids.get(p, []), key=lambda it: key[it[1]] if it[0] == 'n' else gkey[it[1]]):
                if t == 'n':
                    out.append(x)
                else:
                    flat(x)
        flat(None)
        return out

    def positions():
        return {x: i for layer in layers for i, x in enumerate(layer)}

    def total_cross(pos):
        return sum(_mm_crossings(segs[r], pos) for r in range(R - 1))

    def group_keys(pos):
        acc = {g: [0.0, 0] for g in groups}
        for it in items_rank:
            nb = up[it] + down[it]
            val = sum(pos[y] for y in nb) / len(nb) if nb else pos[it]
            for g in gpath2(igroup[it]):
                acc[g][0] += val
                acc[g][1] += 1
        return {g: (s / c if c else 0) for g, (s, c) in acc.items()}

    gk = {g: sum(key0[n] for n in mem[g]) / len(mem[g]) for g in groups}
    for r in range(R):
        layers[r] = tree_sort(layers[r], key0, gk)
    pos = positions()
    best = (total_cross(pos), [l[:] for l in layers])
    n_items = len(items_rank)
    sweeps = 24 if n_items < 150 else 12 if n_items < 400 else 6
    for sw in range(sweeps):
        if best[0] == 0:
            break
        gk = group_keys(pos)
        rng = range(1, R) if sw % 2 == 0 else range(R - 2, -1, -1)
        for r in rng:
            nbrs = up if sw % 2 == 0 else down
            key = {}
            for x in layers[r]:
                nb = nbrs[x]
                if nb:
                    ps = sorted(pos[y] for y in nb)
                    m = len(ps)
                    # the median of the neighbours (their mean when two), as a tie-break the mean
                    key[x] = (ps[m // 2] if m % 2 else (ps[m // 2 - 1] + ps[m // 2]) / 2) + 0.001 * pos[x]
                else:
                    key[x] = pos[x]
            layers[r] = tree_sort(layers[r], key, gk)
            for i, x in enumerate(layers[r]):
                pos[x] = i
        # transposition: two neighbours in the same group swapped when that crosses fewer lines
        for _ in range(4):
            improved = False
            for r in range(R):
                L = layers[r]
                for i in range(len(L) - 1):
                    a, b = L[i], L[i + 1]
                    if igroup[a] != igroup[b]:
                        continue

                    def cross(p, q):
                        c = 0
                        for nb in (up, down):
                            for y in nb[p]:
                                for z in nb[q]:
                                    if pos[y] > pos[z]:
                                        c += 1
                        return c
                    if cross(b, a) < cross(a, b):
                        L[i], L[i + 1] = b, a
                        pos[a], pos[b] = i + 1, i
                        improved = True
            if not improved:
                break
        c = total_cross(pos)
        if c < best[0]:
            best = (c, [l[:] for l in layers])
    layers = best[1]
    pos = positions()
    # sibling groups in one order in every rank (each rank was sorted alone): their frames cannot then overlap
    gfinal = {}
    for g in groups:
        ps = [pos[it] / max(1, len(layers[items_rank[it]])) for it in items_rank if g in gpath2(igroup[it])]
        gfinal[g] = sum(ps) / len(ps) if ps else 0
    for r in range(R):
        cur = {x: i for i, x in enumerate(layers[r])}
        kids = {}
        seen = set()
        for x in layers[r]:
            kids.setdefault(igroup[x], []).append(('n', x))
            p = gpath2(igroup[x])
            for i in range(len(p) - 1, -1, -1):
                if p[i] in seen:
                    break
                seen.add(p[i])
                kids.setdefault(p[i - 1] if i else None, []).append(('g', p[i]))
        out = []

        def first(t):
            return cur[t[1]] if t[0] == 'n' else min(cur[x] for x in layers[r] if t[1] in gpath2(igroup[x]))

        def flat(p):
            ch = sorted(kids.get(p, []), key=first)
            slots = [i for i, t in enumerate(ch) if t[0] == 'g']
            gs = sorted((t for t in ch if t[0] == 'g'), key=lambda t: gfinal[t[1]])
            for i, t in zip(slots, gs):
                ch[i] = t
            for t, x in ch:
                if t == 'n':
                    out.append(x)
                else:
                    flat(x)
        flat(None)
        layers[r] = out
    pos = positions()

    # places across the ranks: the lines pull their ends together (long lines hardest, so they run straight),
    # every rank keeps its order and its gaps, and each group's frame keeps outside things out
    pad_in, gap_out = 0.3, 0.3
    if horiz:
        pad_lo = {g: pad_in + groups[g]['th'] + 0.12 for g in groups}
    else:
        pad_lo = {g: pad_in for g in groups}
    pad_hi = pad_in
    gap_nn = (0.45 if horiz else 0.6) * max(0.7, gap)

    def ext_hi(x):
        return isize[x] / 2 + (loops.get(x, 0) if kind[x] == 'n' else 0)

    def sep(a, b):
        ka, kb = kind[a], kind[b]
        if ka == 's' or kb == 's':
            return 0.05
        if ka == 'n' and kb == 'n':
            return gap_nn
        if ka == 'n' or kb == 'n':
            return 0.3
        return 0.2
    cons = []
    seqs = []                                         # each rank: its places in order, and the gaps between
    contiguous = True
    for r in range(R):
        toks, stack, opened = [], [], set()
        for x in layers[r]:
            path = gpath2(igroup[x])
            c = 0
            while c < len(stack) and c < len(path) and stack[c] == path[c]:
                c += 1
            while len(stack) > c:
                toks.append(('c', stack.pop()))
            for g in path[c:]:
                if g in opened:
                    contiguous = False
                opened.add(g)
                toks.append(('o', g))
                stack.append(g)
            toks.append(('n', x))
        while stack:
            toks.append(('c', stack.pop()))
        for t1, t2 in zip(toks, toks[1:]):
            d = 0.0
            if t1[0] == 'n':
                d += ext_hi(t1[1])
            elif t1[0] == 'o':
                d += pad_lo[t1[1]]
            if t2[0] == 'n':
                d += isize[t2[1]] / 2
            elif t2[0] == 'c':
                d += pad_hi
            if t1[0] == 'n' and t2[0] == 'n':
                d += sep(t1[1], t2[1])
            elif t1[0] in 'nc' and t2[0] == 'o' or t1[0] == 'c' and t2[0] == 'n':
                d += gap_out
            va = ('x', t1[1]) if t1[0] == 'n' else ('L' if t1[0] == 'o' else 'R', t1[1])
            vb = ('x', t2[1]) if t2[0] == 'n' else ('L' if t2[0] == 'o' else 'R', t2[1])
            cons.append((va, vb, d))
        seqs.append(([('x', t[1]) if t[0] == 'n' else ('L' if t[0] == 'o' else 'R', t[1]) for t in toks],
                     [c[2] for c in cons[len(cons) - max(0, len(toks) - 1):]]))
    if not contiguous and groups:                     # cannot happen; if it did, draw without the frames
        return _mm_layered(sizes, edges, {}, {}, direction, grefs, loops)
    if not horiz:
        for g in groups:
            cons.append((('L', g), ('R', g), groups[g]['tw'] + 0.5))
    var = set()
    for a, b, _ in cons:
        var.add(a)
        var.add(b)
    for x in items_rank:
        var.add(('x', x))
    outs = {v: [] for v in var}
    ins = {v: 0 for v in var}
    for a, b, d in cons:
        outs[a].append((b, d))
        ins[b] += 1
    order = [v for v in var if ins[v] == 0]
    k = 0
    while k < len(order):
        v = order[k]
        k += 1
        for b, _d in outs[v]:
            ins[b] -= 1
            if ins[b] == 0:
                order.append(b)
    if len(order) < len(var):                         # a cycle (cannot happen): draw without the frames
        if groups:
            return _mm_layered(sizes, edges, {}, {}, direction, grefs, loops)
        order += [v for v in var if v not in set(order)]
    X = {v: 0.0 for v in var}

    def push():
        for v in order:
            for b, d in outs[v]:
                if X[b] < X[v] + d:
                    X[b] = X[v] + d
    push()
    nbr = {x: [] for x in items_rank}
    for chain in chains.values():
        for a, b in zip(chain, chain[1:]):
            w = 1.0 if kind[a] == 'n' and kind[b] == 'n' else 6.0 if kind[a] != 'n' and kind[b] != 'n' else 2.0
            nbr[a].append((b, w))
            nbr[b].append((a, w))
    inner_L = {g: [] for g in groups}
    inner_R = {g: [] for g in groups}
    for a, b, d in cons:
        if a[0] == 'L' and b != ('R', a[1]):
            inner_L[a[1]].append((b, d))
        if b[0] == 'R' and a != ('L', b[1]):
            inner_R[b[1]].append((a, d))
    # block coordinate descent: each rank in turn placed exactly (weighted isotonic regression with gaps) where
    # its lines pull it, the others held; a frame's sides held where the group's members put them
    sweeps = 40 if len(var) < 400 else 16
    for sw_ in range(sweeps):
        copies = {}
        for r in (range(R) if sw_ % 2 == 0 else range(R - 1, -1, -1)):
            vs, gaps = seqs[r]
            if not vs:
                continue
            tg, wt = [], []
            for v in vs:
                if v[0] == 'x' and nbr[v[1]]:
                    W = sum(w for _y, w in nbr[v[1]])
                    tg.append(sum(X[('x', y)] * w for y, w in nbr[v[1]]) / W)
                    wt.append(W)
                else:
                    tg.append(X[v])
                    wt.append(0.5 if v[0] != 'x' else 1e-3)
            for v, x in zip(vs, _mm_pav(tg, wt, gaps)):
                if v[0] == 'x':
                    X[v] = x
                else:
                    copies.setdefault(v, []).append(x)
        for v, xs in copies.items():
            X[v] = min(xs) if v[0] == 'L' else max(xs)
        for g in groups:
            if inner_L[g]:
                X[('L', g)] = max(X[('L', g)], min(X[b] - d for b, d in inner_L[g]))
            if inner_R[g]:
                X[('R', g)] = min(X[('R', g)], max(X[a] + d for a, d in inner_R[g]))
    push()
    for g in groups:                                  # frames as tight as their contents allow
        if inner_L[g]:
            X[('L', g)] = max(X[('L', g)], min(X[b] - d for b, d in inner_L[g]))
        if inner_R[g]:
            X[('R', g)] = min(X[('R', g)], max(X[a] + d for a, d in inner_R[g]))
    lo_o = min([X[('x', x)] - isize[x] / 2 for x in items_rank] + [X[('L', g)] for g in groups] or [0])
    ox = {x: X[('x', x)] - lo_o for x in items_rank}
    gL = {g: X[('L', g)] - lo_o for g in groups}
    gR = {g: X[('R', g)] - lo_o for g in groups}

    # places along the ranks: each rank as deep as its deepest box, with room between for the labels of the
    # lines crossing there and for the frames that start or end there (a title above the first rank)
    rs = [0.0] * R
    for n in ids:
        rs[rank[n]] = max(rs[rank[n]], rsz[n])
    rtop = {g: span[g][0] for g in groups}
    rbot = {g: span[g][1] for g in groups}
    children = {g: [h for h in groups if groups[h]['parent'] == g] for g in groups}
    extra_bot = {g: 0.0 for g in groups}
    lab_gap = {}                                       # edge -> the gap its label is in
    for ei, chain in chains.items():
        if edges[ei].get('lsize'):
            k = len(chain) - 1
            s = (k - 1) // 2
            lab_gap[ei] = min(items_rank[chain[s]], items_rank[chain[s + 1]])
    rows = {}                                          # gap -> rows of labels needed (when they would overlap)
    base_gap = (1.3 if horiz else 1.0) * gap
    for _attempt in range(4):
        def dtop(g):
            return pad_in + (0 if horiz else groups[g]['th'] + 0.12) + max(
                [dtop(h) for h in children[g] if rtop[h] == rtop[g]] or [0.0])

        def dbot(g):
            return pad_in + extra_bot[g] + max([dbot(h) for h in children[g] if rbot[h] == rbot[g]] or [0.0])
        top_x = [0.0] * R
        bot_x = [0.0] * R
        for g in groups:
            top_x[rtop[g]] = max(top_x[rtop[g]], dtop(g))
            bot_x[rbot[g]] = max(bot_x[rbot[g]], dbot(g))
        room = [0.0] * R
        for ei, r in lab_gap.items():
            lw, lh = edges[ei]['lsize']
            room[r] = max(room[r], (lw + 0.6 if horiz else lh + 0.45) * rows.get(r, 1))
        band = [max(base_gap, room[r]) + (0.15 if (r + 1 < R and top_x[r + 1]) or bot_x[r] else 0) for r in range(R)]
        rp = [0.0] * R
        rp[0] = top_x[0] + rs[0] / 2
        for r in range(R - 1):
            rp[r + 1] = rp[r] + rs[r] / 2 + bot_x[r] + band[r] + top_x[r + 1] + rs[r + 1] / 2
        glo = {g: rp[rtop[g]] - rs[rtop[g]] / 2 - dtop(g) for g in groups}
        ghi = {g: rp[rbot[g]] + rs[rbot[g]] / 2 + dbot(g) for g in groups}
        again = False
        if horiz:                                      # a frame as long as its title
            for g in groups:
                need = groups[g]['tw'] + 0.5 - (ghi[g] - glo[g])
                if need > 1e-3:
                    extra_bot[g] += need
                    again = True

        # the drawn paths, in (across, along) coordinates
        def path(ei):
            chain = chains[ei]
            pts = [(ox[chain[0]], rp[items_rank[chain[0]]])]
            for d in chain[1:-1]:
                r = items_rank[d]
                if rs[r] > 0:
                    a, b = rp[r] - rs[r] / 2, rp[r] + rs[r] / 2
                    if items_rank[chain[0]] > r:
                        a, b = b, a
                    pts += [(ox[d], a), (ox[d], b)]
                else:
                    pts.append((ox[d], rp[r]))
            pts.append((ox[chain[-1]], rp[items_rank[chain[-1]]]))
            return pts
        paths = {ei: path(ei) for ei in chains}
        labels = {}
        by_gap = {}
        for ei, r in lab_gap.items():
            mid = rp[r] + rs[r] / 2 + bot_x[r] + band[r] / 2
            pts = paths[ei]
            at = pts[0][0]
            for p, q in zip(pts, pts[1:]):
                if min(p[1], q[1]) - 1e-9 <= mid <= max(p[1], q[1]) + 1e-9 and p[1] != q[1]:
                    at = p[0] + (q[0] - p[0]) * (mid - p[1]) / (q[1] - p[1])
                    break
            labels[ei] = [at, mid]
            by_gap.setdefault(r, []).append(ei)
        for r, eis in by_gap.items():                  # labels side by side that would overlap: rows
            eis.sort(key=lambda e: labels[e][0])
            n_rows = rows.get(r, 1)
            if n_rows > 1:
                lw_max = max(edges[e]['lsize'][0 if horiz else 1] for e in eis)
                for i, e in enumerate(eis):
                    k = i % n_rows
                    labels[e][1] += (k - (n_rows - 1) / 2) * (lw_max + (0.45 if horiz else 0.12))
                    pts = paths[e]                     # back onto its line at its row
                    for p, q in zip(pts, pts[1:]):
                        if min(p[1], q[1]) <= labels[e][1] <= max(p[1], q[1]) and p[1] != q[1]:
                            labels[e][0] = p[0] + (q[0] - p[0]) * (labels[e][1] - p[1]) / (q[1] - p[1])
                            break
            else:
                for e1, e2 in zip(eis, eis[1:]):
                    w1 = edges[e1]['lsize'][1 if horiz else 0]
                    w2 = edges[e2]['lsize'][1 if horiz else 0]
                    if labels[e2][0] - labels[e1][0] < (w1 + w2) / 2 + 0.15:
                        rows[r] = min(3, len(eis))
                        again = True
                        break
        if not again:
            break

    def page(p):
        return (p[1], p[0]) if horiz else (p[0], p[1])
    centres = {n: page((ox[n], rp[rank[n]])) for n in ids}
    out_paths = {}
    for ei, pts in paths.items():
        pts = [page(p) for p in pts]
        if ei in back:
            pts = pts[::-1]
        out_paths[ei] = pts
    frames = {}
    for g in groups:
        a, b = page((gL[g], glo[g])), page((gR[g], ghi[g]))
        frames[g] = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
    # an edge to or from a whole group ends on its frame
    for ei, e in enumerate(edges):
        if ei not in out_paths:
            continue
        for end in ('b', 'a'):
            g = e[end]
            if g in grefs and g in frames:
                pts = out_paths[ei] if end == 'b' else out_paths[ei][::-1]
                x0, y0, x1, y1 = frames[g]
                for i in range(len(pts) - 1):
                    p, q = pts[i], pts[i + 1]
                    if x0 <= q[0] <= x1 and y0 <= q[1] <= y1 and not (x0 <= p[0] <= x1 and y0 <= p[1] <= y1):
                        lo, hi = 0.0, 1.0
                        for _ in range(40):
                            m = (lo + hi) / 2
                            x, y = p[0] + (q[0] - p[0]) * m, p[1] + (q[1] - p[1]) * m
                            if x0 <= x <= x1 and y0 <= y <= y1:
                                hi = m
                            else:
                                lo = m
                        pts = pts[:i + 1] + [(p[0] + (q[0] - p[0]) * hi, p[1] + (q[1] - p[1]) * hi)]
                        break
                out_paths[ei] = pts if end == 'b' else pts[::-1]
    return {'centres': centres, 'paths': out_paths, 'labels': {e: page(tuple(v)) for e, v in labels.items()},
            'frames': frames, 'rank': rank, 'horiz': horiz, 'back': back,
            'depth': {g: len(gpath2(g)) - 1 for g in groups}}


# --- flowcharts --------------------------------------------------------------------------------------------------

def _mm_edge_look(e: dict) -> dict:
    """an edge's line: dash, width, colour, heads (from its arrow, dashes, thickness and linkStyle)"""
    st = e.get('style', {})
    arrow = e.get('arrow', 'yes')
    kind, _, end = arrow.partition(':')
    head_style = {'circle': 'circle', 'cross': 'cross'}.get(end, 'solid')
    look = {'dash': 'dashed' if e.get('dashed') else None,
            'width': 0.055 if e.get('thick') else 0.026,
            'colour': _mm_colour(st.get('stroke')),
            'head': head_style if kind in ('yes', 'both') else None,
            'tail': head_style if kind == 'both' else None}
    if 'stroke-width' in st:
        look['width'] = max(0.015, min(0.12, _mm_px(st['stroke-width'], 0.026)))
    if 'stroke-dasharray' in st:
        look['dash'] = 'dashed'
    return look


def _mm_node_look(nd: dict) -> dict:
    st = nd.get('style', {})
    return {'fill': _mm_colour(st.get('fill')) or (_MM_INK if nd['shape'] == 'dot' else _MM_NODE_FILL),
            'stroke': _mm_colour(st.get('stroke')) or _MM_NODE_LINE,
            'width': max(0.015, min(0.12, _mm_px(st.get('stroke-width'), 0.026))) if 'stroke-width' in st else 0.026,
            'dash': 'stroke-dasharray' in st,
            'colour': _mm_colour(st.get('color')),
            'bold': 'bold' in st.get('font-weight', '') or st.get('font-weight', '').strip() in ('600', '700', '800', '900')}


def _mm_draw_layered(cv, nodes, order, edges, groups, node_group, direction, grefs=frozenset(), text_of=None,
                     draw_node=None, side_room=None, gap=1.0):
    """lay out and draw a graph of boxes: nodes id -> {label, shape, style}; edges dicts a, b, label, arrow, ...;
    groups id -> {title, parent}. text_of(n) gives a node's lines; draw_node(cv, n, cx, cy, w, h) draws a node
    of a kind of its own (and sizes come from nodes[n]['size'] then)."""
    pt = _MM_TEXT_PT
    lines, sizes, looks = {}, {}, {}
    for n in order:
        nd = nodes[n]
        looks[n] = _mm_node_look(nd)
        if 'size' in nd:
            sizes[n] = nd['size']
            continue
        lines[n] = text_of(n) if text_of else _mm_label_lines(nd['label'])
        tw, th = _mm_text_size(lines[n], pt, looks[n]['bold'])
        if nd['shape'] in ('dot', 'stopcircle', 'start', 'end'):
            lines[n] = []
        sizes[n] = _mm_shape_size(nd['shape'], tw, th)
    gdefs = {}
    for g, v in groups.items():
        tl = _mm_label_lines(v.get('title', ''), 40) if v.get('title', '').strip() else []
        tw, th = _mm_text_size(tl, _MM_LABEL_PT, True) if tl else (0.0, 0.0)
        gdefs[g] = {'parent': v.get('parent'), 'tw': tw, 'th': th if tl else 0.0, 'lines': tl}
    horiz = direction in ('LR', 'RL')
    edefs = []
    loops = {}
    loop_labels = {}
    for e in edges:
        ll = _mm_label_lines(e['label'], 24) if e.get('label', '').strip() else []
        lsize = None
        if ll:
            tw, th = _mm_text_size(ll, _MM_LABEL_PT)
            lsize = (tw + 0.12, th + 0.12)
        if e.get('room'):                             # more room between the ranks (words at the line's ends)
            lw, lh = lsize or (0.1, 0.1)
            lsize = (lw + e['room'], lh) if horiz else (lw, lh + e['room'])
        if e['a'] == e['b'] and e['a'] in sizes:
            loops[e['a']] = 0.8 + ((lsize[0] if not horiz else lsize[1]) + 0.1 if lsize else 0)
            if ll:
                loop_labels.setdefault(e['a'], []).extend(ll)
        edefs.append(dict(e, lsize=lsize, llines=ll))
    self_room = dict(loops)
    for n, room in (side_room or {}).items():
        loops[n] = loops.get(n, 0) + room
    lay = _mm_layered(sizes, edefs, gdefs, node_group, direction, grefs, loops, gap)
    lay['self_room'] = self_room
    C = lay['centres']
    # the frames, outer ones first, each title at its top left
    for g, (x0, y0, x1, y1) in sorted(lay['frames'].items(), key=lambda t: lay['depth'][t[0]]):
        st = groups[g].get('style', {})
        fill = _mm_colour(st.get('fill')) or _MM_FRAME_FILL[min(2, lay['depth'][g])]
        stroke = _mm_colour(st.get('stroke')) or _MM_FRAME_LINE
        cv.shape('frame', (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0, fill, stroke, 0.022,
                 'stroke-dasharray' in st, z=0, radius=0.2)
        if gdefs[g]['lines']:
            cv.text(x0 + 0.22, y0 + 0.14 + gdefs[g]['th'] / 2, gdefs[g]['lines'], _MM_LABEL_PT, bold=True,
                    colour=_mm_colour(st.get('color')) or 'rgb 0.22 0.25 0.32', align='l', z=5, bg=fill)
    # parallel edges between the same two nodes are drawn side by side
    pairs = {}
    for ei, e in enumerate(edefs):
        if ei in lay['paths'] and len(lay['paths'][ei]) == 2 and e.get('arrow') != 'hidden':
            pairs.setdefault(frozenset((e['a'], e['b'])), []).append(ei)
    offset = {}
    for eis in pairs.values():
        for i, ei in enumerate(eis):
            offset[ei] = (i - (len(eis) - 1) / 2) * 0.44
    label_at = {ei: tuple(lay['labels'][ei]) + _mm_text_size(e['llines'], _MM_LABEL_PT)
                for ei, e in enumerate(edefs) if e['llines'] and ei in lay['labels']}
    for ei, e in enumerate(edefs):
        if e.get('arrow') == 'hidden':
            continue
        look = _mm_edge_look(e)
        if e['a'] == e['b']:
            continue
        if ei not in lay['paths']:
            continue
        pts = [tuple(p) for p in lay['paths'][ei]]
        if offset.get(ei):
            (ax, ay), (bx, by) = pts
            L = _mmath.hypot(bx - ax, by - ay) or 1
            o = offset[ei] if e['a'] < e['b'] or True else -offset[ei]
            if str(e['a']) > str(e['b']):
                o = -o
            nx, ny = -(by - ay) / L * o, (bx - ax) / L * o
            pts = [(ax + nx, ay + ny), (bx + nx, by + ny)]
        if e['a'] in sizes and e['a'] not in grefs:
            w, h = sizes[e['a']]
            pts[0] = _mm_clip(pts[1], pts[0], nodes[e['a']]['shape'], C[e['a']][0], C[e['a']][1], w, h)
        if e['b'] in sizes and e['b'] not in grefs:
            w, h = sizes[e['b']]
            pts[-1] = _mm_clip(pts[-2], pts[-1], nodes[e['b']]['shape'], C[e['b']][0], C[e['b']][1], w, h)
        cv.line(pts, head=look['head'], tail=look['tail'], dash=look['dash'], width=look['width'],
                colour=look['colour'])
        if e['llines'] and ei in lay['labels']:
            lx, ly = lay['labels'][ei]
            if offset.get(ei):
                lx += (pts[0][0] + pts[-1][0]) / 2 - (lay['paths'][ei][0][0] + lay['paths'][ei][-1][0]) / 2
                ly += (pts[0][1] + pts[-1][1]) / 2 - (lay['paths'][ei][0][1] + lay['paths'][ei][-1][1]) / 2
                # beside its own line, away from the other one, unless another label is there
                tw, th = _mm_text_size(e['llines'], _MM_LABEL_PT)
                L = _mmath.hypot(nx, ny) or 1
                for k in (1, 0, -1, 2):
                    px, py = lx + k * nx / L * (tw / 2 + 0.08), ly + k * ny / L * (th / 2 + 0.08)
                    if not any(abs(px - ox) < (tw + ow) / 2 + 0.12 and abs(py - oy) < (th + oh) / 2 + 0.06
                               for ej, (ox, oy, ow, oh) in label_at.items() if ej != ei):
                        lx, ly = px, py
                        break
            if ei in label_at:
                label_at[ei] = (lx, ly) + label_at[ei][2:]
            cv.text(lx, ly, e['llines'], _MM_LABEL_PT, bg='white', colour=_mm_colour(e.get('style', {}).get('color')))
    # loops: a box's way back to itself, beside it
    done = set()
    for ei, e in enumerate(edefs):
        n = e['a']
        if e['a'] != e['b'] or n not in sizes or n in done or e.get('arrow') == 'hidden':
            continue
        done.add(n)
        look = _mm_edge_look(e)
        (cx, cy), (w, h) = C[n], sizes[n]
        sh = nodes[n]['shape']
        if not horiz:
            p0 = _mm_clip((cx + w, cy - h * 0.22), (cx, cy - h * 0.22), sh, cx, cy, w, h)
            p3 = _mm_clip((cx + w, cy + h * 0.22), (cx, cy + h * 0.22), sh, cx, cy, w, h)
            cv.curve(p0, (cx + w / 2 + 0.8, cy - h / 2 - 0.25), (cx + w / 2 + 0.8, cy + h / 2 + 0.25), p3,
                     head=look['head'], tail=look['tail'], dash=look['dash'], width=look['width'], colour=look['colour'])
            if n in loop_labels:
                tw, _th = _mm_text_size(loop_labels[n], _MM_LABEL_PT)
                cv.text(cx + w / 2 + 0.66 + tw / 2, cy, loop_labels[n], _MM_LABEL_PT, bg='white')
        else:
            p0 = _mm_clip((cx - w * 0.22, cy + h), (cx - w * 0.22, cy), sh, cx, cy, w, h)
            p3 = _mm_clip((cx + w * 0.22, cy + h), (cx + w * 0.22, cy), sh, cx, cy, w, h)
            cv.curve(p0, (cx - w / 2 - 0.25, cy + h / 2 + 0.8), (cx + w / 2 + 0.25, cy + h / 2 + 0.8), p3,
                     head=look['head'], tail=look['tail'], dash=look['dash'], width=look['width'], colour=look['colour'])
            if n in loop_labels:
                _tw, th = _mm_text_size(loop_labels[n], _MM_LABEL_PT)
                cv.text(cx, cy + h / 2 + 0.66 + th / 2, loop_labels[n], _MM_LABEL_PT, bg='white')
    # the boxes and their text
    for n in order:
        (cx, cy), (w, h) = C[n], sizes[n]
        if draw_node and draw_node(cv, n, cx, cy, w, h):
            continue
        nd, lk = nodes[n], looks[n]
        sh = nd['shape']
        cv.shape('none' if sh == 'text' else sh, cx, cy, w, h, lk['fill'], lk['stroke'], lk['width'], lk['dash'])
        if lines.get(n):
            tx = cx + (h * 0.15 if sh == 'odd' else 0)
            ty = cy + (0.08 if sh == 'cyl' else 0)
            cv.text(tx, ty, lines[n], pt, bold=lk['bold'], colour=lk['colour'])
    return lay, sizes


def _mm_flowchart(src: str):
    g = _mermaid_parse(src)
    if not g:
        return None

    def draw(direction, gap=1.0):
        cv = _MMCanvas()
        _mm_draw_layered(cv, g['nodes'], g['order'], g['edges'], g['groups'], g['node_group'], direction, g['grefs'],
                         gap=gap)
        return cv
    cv = draw(g['dir'])
    _b, W, H = cv.lout()
    f = min(1.0, _MM_ROOM_W / W, _MM_ROOM_H / H)
    if f < 0.95:                                      # scaled down: closer ranks first, so the words stay bigger
        cv_c = draw(g['dir'], 0.6)
        _b, Wc, Hc = cv_c.lout()
        fc = min(1.0, _MM_ROOM_W / Wc, _MM_ROOM_H / Hc)
        if fc > f * 1.04:
            cv, W, H, f = cv_c, Wc, Hc, fc
    if f < 0.75:
        # far too wide one way (a wide tree drawn down, a long chain drawn across): the other way when that is
        # much bigger on the page, so the boxes stay readable
        other = {'TD': 'LR', 'LR': 'TD', 'BT': 'RL', 'RL': 'BT'}[g['dir']]
        cv2 = draw(other)
        _b, W2, H2 = cv2.lout()
        if min(1.0, _MM_ROOM_W / W2, _MM_ROOM_H / H2) > 1.3 * f:
            cv = cv2
    _mm_add_title(cv, _mm_title(src))
    return cv



# --- sequence diagrams -------------------------------------------------------------------------------------------

_MM_NOTE_FILL = 'rgb 1.0 0.976 0.835'
_MM_NOTE_LINE = 'rgb 0.78 0.72 0.42'


def _mm_body_lines(src: str) -> list:
    """the statements of a diagram after its first line (front matter, directives and comments dropped)"""
    text = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', src.replace('\r', ''), flags=re.S)
    text = re.sub(r'%%\{.*?\}%%', '', text, flags=re.S)
    out = []
    for l in text.split('\n'):
        s = l.strip()
        if not s or s.startswith('%%'):
            continue
        out.append(s)
    return out[1:]


def _mm_title(src: str) -> str:
    m = re.match(r'\A\s*---\n(.*?)\n---', src.replace('\r', ''), flags=re.S)
    if m:
        t = re.search(r'^\s*title\s*:\s*(.+?)\s*$', m.group(1), re.M)
        if t:
            return _mm_text(t.group(1))
    return ''


def _mm_add_title(cv, title: str):
    """a diagram's title, centred above it"""
    if not title:
        return
    x0, y0, x1, _y1 = cv.bbox()
    lines = _mm_label_lines(title, 60)
    _tw, th = _mm_text_size(lines, 11, True)
    cv.text((x0 + x1) / 2, y0 - 0.3 - th / 2, lines, 11, bold=True)


def _mm_actor(cv, cx, top, colour=None):
    """a stick figure 1.1cm high from top, centred at cx"""
    c = colour or _MM_NODE_LINE
    cv.shape('circle', cx, top + 0.15, 0.3, 0.3, _MM_NODE_FILL, c, 0.026)
    cv.line([(cx, top + 0.3), (cx, top + 0.72)], colour=c, z=2)
    cv.line([(cx - 0.3, top + 0.45), (cx + 0.3, top + 0.45)], colour=c, z=2)
    cv.line([(cx - 0.25, top + 1.05), (cx, top + 0.72), (cx + 0.25, top + 1.05)], colour=c, z=2)


def _mm_sequencediagram(src: str):
    body = _mm_body_lines(src)
    parts, order = {}, []                            # id -> {label, actor}
    boxes = []                                       # participant groups: title, fill, members
    events = []
    title = _mm_title(src)
    cur_box = None
    open_blocks = 0

    def part(pid, label=None, actor=False):
        pid = pid.strip()
        if pid not in parts:
            parts[pid] = {'label': pid, 'actor': actor}
            order.append(pid)
            if cur_box is not None:
                cur_box['members'].append(pid)
        if label is not None:
            parts[pid]['label'] = label
        if actor:
            parts[pid]['actor'] = True
        return pid
    arrows = ('<<-->>', '<<->>', '-->>', '->>', '--x', '-x', '--)', '-)', '-->', '->')
    msg_re = re.compile(r'^(.+?)\s*(' + '|'.join(re.escape(a) for a in arrows) + r')\s*([+-]?)\s*([^:]+?)\s*(?::(.*))?$')
    for st in body:
        low = st.lower()
        m = re.match(r'(?:create\s+)?(participant|actor)\s+(.+?)(?:\s+as\s+(.+))?$', st, re.I)
        if m:
            pid = re.sub(r'@\{.*\}$', '', m.group(2)).strip()
            part(pid, _mm_text(m.group(3)) if m.group(3) else None, m.group(1).lower() == 'actor')
            continue
        if low.startswith('box') and (low == 'box' or low[3] in ' \t'):
            rest = st[3:].strip()
            fill = None
            cm = re.match(r'(rgba?\([^)]*\)|#[0-9a-fA-F]{3,8}\b|[A-Za-z]+)\s*(.*)$', rest)
            if cm and _mm_colour(cm.group(1)) is not None or (cm and cm.group(1).lower() == 'transparent'):
                fill, rest = _mm_tint(_mm_colour(cm.group(1)), 0.75), cm.group(2)
            cur_box = {'title': _mm_text(rest), 'fill': fill, 'members': []}
            boxes.append(cur_box)
            continue
        if low == 'end' and cur_box is not None and open_blocks == 0:
            cur_box = None
            continue
        if low.startswith(('title', 'acctitle', 'accdescr')):
            if low.startswith('title'):
                title = _mm_text(st[5:].lstrip(' :'))
            continue
        if low.startswith('autonumber'):
            events.append(('auto',))
            continue
        if low.startswith(('activate ', 'deactivate ')):
            w, p = st.split(None, 1)
            events.append(('act' if w.lower() == 'activate' else 'deact', part(p)))
            continue
        if low.startswith('destroy '):
            continue
        m = re.match(r'note\s+(left of|right of|over)\s+([^:]+?)\s*:\s*(.*)$', st, re.I)
        if m:
            ps = [part(p) for p in m.group(2).split(',')]
            events.append(('note', m.group(1).lower().split()[0], ps, _mm_text(m.group(3))))
            continue
        m = re.match(r'(loop|alt|opt|par|par_over|critical|break|rect)\b\s*(.*)$', st, re.I)
        if m:
            events.append(('block', m.group(1).lower(), _mm_text(m.group(2))))
            open_blocks += 1
            continue
        m = re.match(r'(else|and|option)\b\s*(.*)$', st, re.I)
        if m:
            events.append(('else', m.group(1).lower(), _mm_text(m.group(2))))
            continue
        if low == 'end':
            events.append(('end',))
            open_blocks = max(0, open_blocks - 1)
            continue
        m = msg_re.match(st)
        if m:
            a, arrow, sign, b, text = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5) or ''
            a, b = part(a), part(b)
            events.append(('msg', a, b, _mm_text(text), arrow, sign))
    if not order:
        return None
    col = {p: i for i, p in enumerate(order)}
    PT, MPT = _MM_TEXT_PT, 9.5
    # the heads: boxes, or stick figures with the name below
    head = {}
    for p in order:
        lines = _mm_label_lines(parts[p]['label'], 24)
        tw, th = _mm_text_size(lines, PT)
        if parts[p]['actor']:
            head[p] = (lines, max(tw, 1.0), 1.15 + th + 0.08, tw, th)
        else:
            head[p] = (lines, max(tw + 0.7, 2.0), max(th + 0.45, 0.9), tw, th)
    head_h = max(h[2] for h in head.values())
    # the room between the lifelines: for each message, note and self message, as the text needs
    n = len(order)
    need = []                                        # (i, j, distance between their centres)
    for i in range(n - 1):
        need.append((i, i + 1, (head[order[i]][1] + head[order[i + 1]][1]) / 2 + 0.5))
    num = False
    for e in events:
        if e[0] == 'auto':
            num = True
        if e[0] == 'msg':
            lines = _mm_label_lines(e[3], 40)
            tw = _mm_text_size(lines, MPT)[0] + (0.5 if num else 0)
            i, j = sorted((col[e[1]], col[e[2]]))
            if i == j:
                if i + 1 < n:
                    need.append((i, i + 1, tw + 1.0))
            else:
                need.append((i, j, tw + 0.8))
        elif e[0] == 'note':
            lines = _mm_label_lines(e[3], 30)
            tw = _mm_text_size(lines, 9)[0] + 0.4
            i = col[e[2][0]]
            if e[1] == 'right' and i + 1 < n:
                need.append((i, i + 1, tw + 0.5))
            elif e[1] == 'left' and i > 0:
                need.append((i - 1, i, tw + 0.5))
            elif e[1] == 'over' and len(e[2]) == 1:
                if i + 1 < n:
                    need.append((i, i + 1, tw / 2 + head[order[i + 1]][1] / 2 + 0.2))
                if i > 0:
                    need.append((i - 1, i, tw / 2 + head[order[i - 1]][1] / 2 + 0.2))
    gap = [0.0] * max(0, n - 1)
    for i, j, d in sorted(need, key=lambda t: t[1] - t[0]):
        have = sum(gap[i:j])
        if have < d:
            for k in range(i, j):
                gap[k] += (d - have) / (j - i)
    xs = [0.0]
    for g in gap:
        xs.append(xs[-1] + g)
    X = {p: xs[col[p]] for p in order}
    cv = _MMCanvas()
    box_top = 0.0
    if any(b['title'] for b in boxes):
        box_top = 0.5
    y = box_top
    # play the events down the page
    acts = {p: [] for p in order}                   # open activations: start y
    act_bars = []                                    # (participant, depth, y0, y1)
    frames = []                                      # open blocks
    done_frames = []
    rects = []
    number = 0
    y = box_top + head_h + 0.55

    def act_off(p, toward):
        d = len(acts[p])
        if not d:
            return 0.0
        return (0.13 + 0.12 * (d - 1)) * (1 if toward > X[p] else -1)

    def touch(*cols):
        for f in frames:
            f['cols'].update(cols)

    for e in events:
        if e[0] == 'auto':
            num = True
        elif e[0] == 'msg':
            _k, a, b, text, arrow, sign = e
            lines = _mm_label_lines(text, 40) if text.strip() else []
            _tw, th = _mm_text_size(lines, MPT) if lines else (0, 0)
            dashed = arrow.startswith('--') or arrow.startswith('<<--')
            headk = {'>>': 'solid', 'x': 'cross', ')': 'open', '>': None}
            end = arrow.lstrip('<').lstrip('-')
            hk = headk.get(end, 'solid')
            tail = 'solid' if arrow.startswith('<<') else None
            touch(col[a], col[b])
            if num:
                number += 1
            if a == b:
                if sign == '+':
                    acts[b].append(y)
                x = X[a] + act_off(a, X[a] + 1)
                top = y + th + 0.1
                for f in frames:
                    f['self'] = max(f.get('self', 0), X[a] + 0.6 + _tw)
                cv.line([(x, top), (x + 0.6, top), (x + 0.6, top + 0.45), (x + 0.05, top + 0.45)], head=hk,
                        dash='dashed' if dashed else None, colour=_MM_INK)
                if lines:
                    cv.text(x + 0.12, y + th / 2, lines, MPT, align='l')
                y = top + 0.75
            else:
                if sign == '+':
                    acts[b].append(y + th + 0.15)
                ya = y + th + 0.15
                xa = X[a] + act_off(a, X[b])
                xb = X[b] + act_off(b, X[a])
                cv.line([(xa, ya), (xb, ya)], head=hk, tail=tail, dash='dashed' if dashed else None, colour=_MM_INK)
                if lines:
                    cv.text((X[a] + X[b]) / 2, y + th / 2, lines, MPT)
                if num:
                    cv.shape('circle', xa, ya, 0.34, 0.34, _MM_INK, _MM_INK, 0.02, z=6)
                    cv.text(xa, ya, [str(number)], 7, bold=True, colour='rgb 1 1 1', z=7)
                y = ya + 0.5
            if sign == '-' and acts[a]:
                act_bars.append((a, len(acts[a]), acts[a].pop(), y - 0.35))
        elif e[0] == 'act':
            acts[e[1]].append(y - 0.3)
        elif e[0] == 'deact':
            if acts[e[1]]:
                act_bars.append((e[1], len(acts[e[1]]), acts[e[1]].pop(), y - 0.3))
        elif e[0] == 'note':
            _k, where, ps, text = e
            lines = _mm_label_lines(text, 30)
            tw, th = _mm_text_size(lines, 9)
            w, h = tw + 0.4, th + 0.3
            i = col[ps[0]]
            if where == 'right':
                cx = X[ps[0]] + 0.25 + w / 2
            elif where == 'left':
                cx = X[ps[0]] - 0.25 - w / 2
            else:
                xa, xb = X[ps[0]], X[ps[-1]]
                if len(ps) > 1:
                    w = max(w, abs(xb - xa) + 1.0)
                cx = (xa + xb) / 2
            touch(*[col[p] for p in ps])
            for f in frames:
                f['xmin'] = min(f.get('xmin', 1e9), cx - w / 2)
                f['xmax'] = max(f.get('xmax', -1e9), cx + w / 2)
            cv.shape('folded', cx, y + h / 2, w, h, _MM_NOTE_FILL, _MM_NOTE_LINE, 0.022, z=3)
            cv.text(cx, y + h / 2, lines, 9, z=5)
            y += h + 0.35
        elif e[0] == 'block':
            _k, kind, text = e
            f = {'kind': kind, 'text': text, 'y0': y, 'cols': set(), 'seps': [], 'depth': len(frames)}
            frames.append(f)
            if kind == 'rect':
                y += 0.2
            else:
                lines = _mm_label_lines('[%s]' % text, 50) if text.strip() else []
                th = _mm_text_size(lines, 9)[1] if lines else 0.3
                f['label'] = lines
                y += max(0.55, th + 0.25) + 0.25
        elif e[0] == 'else':
            if frames:
                f = frames[-1]
                lines = _mm_label_lines('[%s]' % e[2], 50) if e[2].strip() else []
                f['seps'].append((y, lines))
                th = _mm_text_size(lines, 9)[1] if lines else 0
                y += th + 0.35
        elif e[0] == 'end':
            if frames:
                f = frames.pop()
                f['y1'] = y + 0.05
                done_frames.append(f)
                for g in frames:
                    g['cols'].update(f['cols'])
                    if 'xmin' in f:
                        g['xmin'] = min(g.get('xmin', 1e9), f['xmin'])
                        g['xmax'] = max(g.get('xmax', -1e9), f['xmax'])
                    if 'self' in f:
                        g['self'] = max(g.get('self', 0), f['self'])
                y += 0.3
    for f in frames:                                  # a block left open: closed at the foot
        f['y1'] = y
        done_frames.append(f)
    for p in order:
        while acts[p]:
            act_bars.append((p, len(acts[p]), acts[p].pop(), y - 0.2))
    y_end = y + 0.1
    # the frames of the blocks (loop, alt, ...), widest first; nested ones inside their parents' sides
    maxd = max([f['depth'] for f in done_frames] or [0])
    for f in sorted(done_frames, key=lambda f: f['depth']):
        cols = f['cols'] or {0}
        inset = 0.55 + 0.16 * (maxd - f['depth'])
        x0 = min(xs[c] for c in cols) - inset
        x1 = max(xs[c] for c in cols) + inset
        if 'xmin' in f:
            x0, x1 = min(x0, f['xmin'] - 0.15), max(x1, f['xmax'] + 0.15)
        if 'self' in f:
            x1 = max(x1, f['self'] + 0.2)
        if f['kind'] == 'rect':
            fill = _mm_colour(f['text']) or 'rgb 0.93 0.95 0.98'
            cv.shape('rect', (x0 + x1) / 2, (f['y0'] + f['y1']) / 2, x1 - x0, f['y1'] - f['y0'], fill, fill, 0.01, z=-1)
            continue
        cv.shape('rect', (x0 + x1) / 2, (f['y0'] + f['y1']) / 2, x1 - x0, f['y1'] - f['y0'], None, _MM_FRAME_LINE, 0.022, z=0)
        kw = _mm_w(f['kind'], 8.5, True) + 0.3
        cv.shape('folded', x0 + kw / 2, f['y0'] + 0.24, kw, 0.48, 'rgb 0.90 0.92 0.96', _MM_FRAME_LINE, 0.022, z=0)
        cv.text(x0 + kw / 2, f['y0'] + 0.24, [f['kind']], 8.5, bold=True, colour='rgb 0.22 0.25 0.32', z=5)
        if f.get('label'):
            cv.text(x0 + kw + 0.2, f['y0'] + 0.24 + (_mm_text_size(f['label'], 9)[1] - 0.32) / 2, f['label'], 9,
                    align='l', z=5)
        for sy, lines in f['seps']:
            cv.line([(x0, sy), (x1, sy)], dash='dashed', colour=_MM_FRAME_LINE, width=0.022, z=0)
            if lines:
                cv.text(x0 + 0.2, sy + 0.1 + _mm_text_size(lines, 9)[1] / 2, lines, 9, align='l', z=5)
    # participant groups (box ... end): a frame behind their heads and lifelines
    for b in boxes:
        if not b['members']:
            continue
        x0 = min(X[p] - head[p][1] / 2 for p in b['members']) - 0.25
        x1 = max(X[p] + head[p][1] / 2 for p in b['members']) + 0.25
        y0, y1 = 0.0, y_end + head_h + 0.2
        cv.shape('rect', (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0, b['fill'] or 'rgb 0.96 0.965 0.975',
                 _MM_FRAME_LINE, 0.02, z=-2)
        if b['title']:
            lines = _mm_label_lines(b['title'], 40)
            cv.text((x0 + x1) / 2, 0.25, lines, 9, bold=True, colour='rgb 0.22 0.25 0.32', z=5)
    # lifelines, activation bars, and the heads at the top and the foot
    for p in order:
        cv.line([(X[p], box_top + head_h), (X[p], y_end)], dash='dashed', colour='rgb 0.55 0.58 0.65', width=0.02, z=-1)
    for p, depth, y0, y1 in act_bars:
        x = X[p] + 0.12 * (depth - 1)
        cv.shape('rect', x, (y0 + y1) / 2, 0.24, max(0.2, y1 - y0), 'rgb 0.93 0.93 0.95', _MM_NODE_LINE, 0.022, z=0)
    for top in (box_top, y_end):
        for p in order:
            lines, w, h, tw, th = head[p]
            if parts[p]['actor']:
                t = top + (head_h - h) if top == box_top else top
                _mm_actor(cv, X[p], t)
                cv.text(X[p], t + 1.15 + th / 2, lines, PT)
            else:
                t = top + (head_h - h) if top == box_top else top
                cv.shape('rect', X[p], t + h / 2, w, h, _MM_NODE_FILL, _MM_NODE_LINE, 0.026, z=2)
                cv.text(X[p], t + h / 2, lines, PT)
    _mm_add_title(cv, title)
    return cv



# --- state diagrams ----------------------------------------------------------------------------------------------

def _mm_statediagram(src: str):
    body = _mm_body_lines(src)
    nodes, order, edges, groups, node_group = {}, [], [], {}, {}
    classes, class_lines, notes, desc = {}, [], [], {}
    direction = 'TD'
    scope = [None]

    def node(nid, as_target=False):
        nid = nid.strip()
        if nid == '[*]':
            sc = scope[-1] or ''
            nid = ('__end_' if as_target else '__start_') + sc
            if nid not in nodes:
                nodes[nid] = {'label': '', 'shape': 'ring' if as_target else 'dot', 'style': {},
                              'size': (0.42, 0.42) if as_target else (0.36, 0.36)}
                order.append(nid)
                if scope[-1]:
                    node_group[nid] = scope[-1]
            return nid
        m = re.match(r'(.*?):::\s*([\w-]+)$', nid)
        if m:
            nid = m.group(1).strip()
            class_lines.append(([nid], m.group(2)))
        if nid not in nodes:
            nodes[nid] = {'label': nid, 'shape': 'round', 'style': {}}
            order.append(nid)
            if scope[-1] and nid not in groups:
                node_group[nid] = scope[-1]
        return nid
    i = 0
    while i < len(body):
        st = body[i]
        i += 1
        low = st.lower()
        if low.startswith('direction '):
            if len(scope) == 1:
                d = st.split()[1].upper()
                direction = {'TB': 'TD'}.get(d, d)
            continue
        if low.startswith(('hide ', 'scale ', 'acctitle', 'accdescr', 'title')) or st == '--':
            continue
        if st == '}':
            if len(scope) > 1:
                scope.pop()
            continue
        if low.startswith('classdef '):
            p = st.split(None, 2)
            if len(p) == 3:
                for c in p[1].split(','):
                    classes[c] = _mm_style(p[2])
            continue
        if low.startswith('class '):
            p = st.split()
            if len(p) >= 3:
                class_lines.append((p[1].split(','), p[2]))
            continue
        if low.startswith('style '):
            p = st.split(None, 2)
            if len(p) == 3:
                for nid in p[1].split(','):
                    nodes[node(nid)]['style'].update(_mm_style(p[2]))
            continue
        m = re.match(r'note\s+(left of|right of)\s+([^:]+?)\s*(?::\s*(.*))?$', st, re.I)
        if m:
            text = m.group(3)
            if text is None:                          # a note over several lines, up to "end note"
                lines = []
                while i < len(body) and body[i].lower() != 'end note':
                    lines.append(body[i])
                    i += 1
                i += 1
                text = '<br>'.join(lines)
            notes.append((node(m.group(2)), m.group(1).lower().split()[0], _mm_text(text)))
            continue
        m = re.match(r'state\s+(?:"([^"]*)"\s+as\s+(\S+)|(\S+?))\s*(<<\s*(fork|join|choice)\s*>>)?\s*(\{)?\s*$', st, re.I)
        if m:
            label, nid = (m.group(1), m.group(2)) if m.group(2) else (None, m.group(3))
            if m.group(5):
                kind = m.group(5).lower()
                n = node(nid)
                nodes[n]['shape'] = 'choice' if kind == 'choice' else 'bar'
                nodes[n]['label'] = ''
            elif m.group(6):                          # a composite state: a frame round its states
                groups[nid] = {'title': _mm_text(label) if label else nid, 'parent': scope[-1]}
                if nid in node_group:
                    del node_group[nid]
                scope.append(nid)
            else:
                n = node(nid)
                if label:
                    nodes[n]['label'] = _mm_text(label)
            continue
        m = re.match(r'(.+?)\s*(-->|<--)\s*(.+?)\s*(?::\s*(.*))?$', st)
        if m:
            a, op, b, label = m.group(1), m.group(2), m.group(3), m.group(4) or ''
            if op == '<--':
                a, b = b, a
            a, b = node(a), node(b, as_target=True)
            edges.append({'a': a, 'b': b, 'label': _mm_text(label), 'arrow': 'yes'})
            continue
        m = re.match(r'([\w.\-]+)\s*:\s*(.*)$', st)
        if m:                                         # a state's description
            n = node(m.group(1))
            desc.setdefault(n, []).append(_mm_text(m.group(2)))
            continue
        if re.match(r'^[\w.\-]+$', st):
            node(st)
    for ids, c in class_lines:
        for nid in ids:
            if nid in nodes:
                nodes[nid]['style'] = dict(classes.get(c, {}), **nodes[nid]['style'])
    # a composite state with states inside is a frame; an arrow to it ends on the frame
    grefs = set()
    for g in groups:
        has = any(node_group.get(n) == g or (node_group.get(n) and _mm_in_group(node_group[n], g, groups))
                  for n in order)
        if g in nodes:
            if has:
                del nodes[g]
                order.remove(g)
                grefs.add(g)
        elif not has:
            nodes[g] = {'label': groups[g]['title'], 'shape': 'round', 'style': {}}
            order.append(g)
    if not order:
        return None
    horiz = direction in ('LR', 'RL')
    for n in order:
        nd = nodes[n]
        if nd['shape'] == 'bar':
            nd['size'] = (0.14, 1.8) if horiz else (1.8, 0.14)
            nd['style'] = dict({'fill': '#333844', 'stroke': '#333844'}, **nd['style'])
            nd['shape'] = 'rect'
        elif nd['shape'] == 'choice':
            nd['size'] = (0.6, 0.6)
            nd['shape'] = 'diamond'
        elif nd['shape'] == 'round' and n in desc:
            name = _mm_label_lines(nd['label'], 30)
            dl = [l for d in desc[n] for l in _mm_label_lines(d, 36)]
            tw1, th1 = _mm_text_size(name, _MM_TEXT_PT, True)
            tw2, th2 = _mm_text_size(dl, 9)
            nd['size'] = (max(tw1, tw2) + 0.6, th1 + th2 + 0.65)
            nd['desc'] = (name, dl, th1, th2)
    note_room = {}
    note_sizes = []
    for n, where, text in notes:
        lines = _mm_label_lines(text, 30)
        tw, th = _mm_text_size(lines, 9)
        note_sizes.append((n, where, lines, tw + 0.4, th + 0.3))
        note_room[n] = note_room.get(n, 0) + 0.5 + ((th + 0.3) if horiz else (tw + 0.4))

    def draw_node(cv, n, cx, cy, w, h):
        nd = nodes[n]
        lk = _mm_node_look(nd)
        if nd['shape'] == 'dot':
            cv.shape('dot', cx, cy, w, h, lk['fill'] if 'fill' in nd['style'] else _MM_INK, _MM_INK, 0.02)
            return True
        if nd['shape'] == 'ring':
            cv.shape('circle', cx, cy, w, h, 'rgb 1 1 1', _MM_INK, 0.03)
            cv.shape('dot', cx, cy, w * 0.55, h * 0.55, _MM_INK, _MM_INK, 0.02)
            return True
        if 'desc' in nd:
            name, dl, th1, th2 = nd['desc']
            cv.shape('round', cx, cy, w, h, lk['fill'], lk['stroke'], lk['width'], lk['dash'])
            top = cy - h / 2
            cv.text(cx, top + 0.22 + th1 / 2, name, _MM_TEXT_PT, bold=True, colour=lk['colour'])
            cv.line([(cx - w / 2, top + th1 + 0.42), (cx + w / 2, top + th1 + 0.42)], colour=lk['stroke'], width=0.02, z=3)
            cv.text(cx, top + th1 + 0.42 + 0.2 + th2 / 2, dl, 9, colour=lk['colour'])
            return True
        return False
    cv = _MMCanvas()
    lay, sizes = _mm_draw_layered(cv, nodes, order, edges, groups, node_group, direction, grefs,
                                  draw_node=draw_node, side_room=note_room)
    placed = {}
    for n, where, lines, w, h in note_sizes:
        (cx, cy), (nw, nh) = lay['centres'][n], sizes[n]
        k = placed.get(n, lay['self_room'].get(n, 0))
        if horiz:
            x, y = cx, cy + nh / 2 + 0.5 + k + h / 2
            a, b = (cx, cy + nh / 2), (x, y - h / 2)
            placed[n] = k + h + 0.5
        else:
            x, y = cx + nw / 2 + 0.5 + k + w / 2, cy
            a, b = (cx + nw / 2, cy), (x - w / 2, y)
            placed[n] = k + w + 0.5
        cv.line([a, b], dash='dashed', colour=_MM_NOTE_LINE, width=0.02)
        cv.shape('folded', x, y, w, h, _MM_NOTE_FILL, _MM_NOTE_LINE, 0.022, z=3)
        cv.text(x, y, lines, 9)
    _mm_add_title(cv, _mm_title(src))
    return cv


def _mm_in_group(g, top, groups) -> bool:
    while g is not None:
        if g == top:
            return True
        g = groups[g]['parent'] if g in groups else None
    return False


_mm_statediagram_v2 = _mm_statediagram



# --- pie and gantt charts -----------------------------------------------------------------------------------------

_MM_PALETTE = ('#4E79A7', '#F28E2B', '#59A14F', '#E15759', '#76B7B2', '#EDC948', '#B07AA1', '#FF9DA7',
               '#9C755F', '#BAB0AC')
_MM_LIGHT = {'#76B7B2', '#EDC948', '#FF9DA7', '#BAB0AC', '#F28E2B'}


def _mm_num(s: str) -> str:
    """a number as printed: no trailing zeros"""
    v = float(s)
    return ('%d' % v) if v == int(v) and abs(v) < 1e15 else ('%.4g' % v if abs(v) < 1e5 else '%.0f' % v)


def _mm_pie(src: str):
    body = _mm_body_lines(src)
    first = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', src.replace('\r', ''), flags=re.S).strip().split('\n')[0]
    show = 'showdata' in first.lower()
    title = _mm_title(src)
    m = re.search(r'\btitle\s+(.+)$', first, re.I)
    if m:
        title = _mm_text(m.group(1))
    data = []
    for st in body:
        m = re.match(r'"([^"]*)"\s*:\s*([-+]?[\d.]+(?:e[-+]?\d+)?)\s*$', st, re.I) or \
            re.match(r"'([^']*)'\s*:\s*([-+]?[\d.]+)\s*$", st)
        if m:
            data.append((_mm_text(m.group(1)), float(m.group(2)), m.group(2)))
            continue
        if st.lower().startswith('title'):
            title = _mm_text(st[5:].strip())
        elif st.lower().startswith('showdata'):
            show = True
    data = [d for d in data if d[1] > 0]
    if not data:
        return None
    total = sum(v for _l, v, _s in data)
    cv = _MMCanvas()
    R = 2.6
    cx, cy = R, R
    ang = 90.0                                       # from twelve o'clock, clockwise as mermaid draws it
    for i, (label, v, _s) in enumerate(data):
        col = _MM_PALETTE[i % len(_MM_PALETTE)]
        sweep = 360.0 * v / total
        a0, a1 = ang - sweep, ang                    # drawn anticlockwise from a0 to a1
        if len(data) == 1:
            cv.shape('circle', cx, cy, 2 * R, 2 * R, _mm_colour(col), 'rgb 1 1 1', 0.03, z=1)
        else:
            pts = [(R, R)] + _mm_arc(R, R, R, a0, a1, 2.0) + [(R, R)]
            cv.items.append((1, len(cv.items), 'shape', ('pie', cx, cy, 2 * R, 2 * R, _mm_colour(col), 'rgb 1 1 1',
                                                          0.03, False, pts)))
        mid = _mmath.radians((a0 + a1) / 2)
        pct = 100.0 * v / total
        if pct >= 4:
            txt = '%.0f%%' % pct if pct >= 10 else '%.1f%%' % pct
            r = 0.66 * R if len(data) > 1 else 0
            cv.text(cx + r * _mmath.cos(mid), cy - r * _mmath.sin(mid), [txt], 9, bold=True,
                    colour='rgb 0.12 0.12 0.14' if col in _MM_LIGHT else 'rgb 1 1 1', z=5)
        ang = a0
    # the legend: a swatch, the label, its value and share
    lx, ly = 2 * R + 0.8, R - (len(data) * 0.55) / 2 + 0.275
    for i, (label, v, s) in enumerate(data):
        col = _MM_PALETTE[i % len(_MM_PALETTE)]
        y = ly + i * 0.55
        cv.shape('rect', lx + 0.15, y, 0.3, 0.3, _mm_colour(col), _mm_colour(col), 0.01, z=2)
        pct = 100.0 * v / total
        extra = ('%s, ' % _mm_num(s) if show else '') + ('%.1f%%' % pct)
        lines = _mm_label_lines('%s (%s)' % (label, extra), 44)
        cv.text(lx + 0.45, y + (_mm_text_size(lines, 9.5)[1] - 0.335) / 2, lines, 9.5, align='l')
    _mm_add_title(cv, title)
    return cv


def _mm_gantt(src: str):
    import datetime as _dt
    body = _mm_body_lines(src)
    title, fmt, axis_fmt, excludes = _mm_title(src), 'YYYY-MM-DD', None, set()
    sections, tasks = [], []
    cur = None
    for st in body:
        low = st.lower()
        if low.startswith('title'):
            title = _mm_text(st[5:].strip())
        elif low.startswith('dateformat'):
            fmt = st[10:].strip()
        elif low.startswith('axisformat'):
            axis_fmt = st[10:].strip()
        elif low.startswith('excludes'):
            excludes |= {x.strip().lower() for x in st[8:].split(',')}
        elif low.startswith(('todaymarker', 'tickinterval', 'includes', 'weekday', 'acctitle', 'accdescr',
                             'inclusiveenddates', 'topaxis', 'displaymode')):
            continue
        elif low.startswith('section'):
            cur = _mm_text(st[7:].strip())
            sections.append(cur)
        elif ':' in st:
            name, meta = st.split(':', 1)
            tasks.append({'name': _mm_text(name), 'meta': [x.strip() for x in meta.split(',')], 'section': cur})
    if not tasks:
        return None
    pyfmt = fmt
    for a, b in (('YYYY', '%Y'), ('YY', '%y'), ('MM', '%m'), ('DD', '%d'), ('HH', '%H'), ('mm', '%M'), ('ss', '%S'),
                 ('Do', '%d')):
        pyfmt = pyfmt.replace(a, b)

    def parse_date(s):
        s = s.strip()
        for f in (pyfmt, '%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M'):
            try:
                return _dt.datetime.strptime(s, f)
            except ValueError:
                pass
        if fmt.strip() in ('X', 'x') and re.fullmatch(r'\d+', s):
            return _dt.datetime.fromtimestamp(int(s) / (1000 if fmt.strip() == 'x' else 1), _dt.timezone.utc).replace(tzinfo=None)
        return None
    skip_we = 'weekends' in excludes
    skip_days = set()
    for x in excludes:
        d = parse_date(x)
        if d:
            skip_days.add(d.date())

    def excluded(d):
        return (skip_we and d.weekday() >= 5) or d.date() in skip_days

    def add(start, dur):
        m = re.fullmatch(r'([\d.]+)\s*(ms|s|m|h|d|w|M|y)', dur.strip())
        if not m:
            return None
        n, u = float(m.group(1)), m.group(2)
        if u == 'd' and (skip_we or skip_days):
            d, left = start, n
            while left > 1e-9:
                d += _dt.timedelta(days=1)
                if not excluded(d - _dt.timedelta(days=1)):
                    left -= 1
            return d
        delta = {'ms': _dt.timedelta(milliseconds=n), 's': _dt.timedelta(seconds=n), 'm': _dt.timedelta(minutes=n),
                 'h': _dt.timedelta(hours=n), 'd': _dt.timedelta(days=n), 'w': _dt.timedelta(weeks=n),
                 'M': _dt.timedelta(days=30.44 * n), 'y': _dt.timedelta(days=365.25 * n)}[u]
        return start + delta
    ids, prev_end = {}, None
    for t in tasks:
        meta = list(t['meta'])
        tags = set()
        while meta and meta[0].lower() in ('done', 'active', 'crit', 'milestone'):
            tags.add(meta.pop(0).lower())
        tid = None
        if len(meta) >= 3:
            tid = meta.pop(0)
        start = end = None
        if len(meta) == 2:
            s0, e0 = meta
            if re.fullmatch(r'[A-Za-z_][\w-]*', s0) and not parse_date(s0) and not s0.lower().startswith('after'):
                tid, s0 = s0, None                    # id, duration
            if s0 is None:
                start = prev_end
            elif s0.lower().startswith('after'):
                ends = [ids[x]['end'] for x in s0.split()[1:] if x in ids]
                start = max(ends) if ends else prev_end
            else:
                start = parse_date(s0)
        elif len(meta) == 1:
            e0 = meta[0]
            start = prev_end
        else:
            continue
        if start is None:
            continue
        if e0.lower().startswith('until'):
            sts = [ids[x]['start'] for x in e0.split()[1:] if x in ids]
            end = min(sts) if sts else None
        else:
            end = add(start, e0) if re.fullmatch(r'[\d.]+\s*(ms|s|m|h|d|w|M|y)', e0.strip()) else parse_date(e0)
        if end is None:
            end = start
        if parse_date(e0) and end == parse_date(e0) and fmt.strip() in ('YYYY-MM-DD',) and end > start:
            pass
        t.update(start=start, end=end, tags=tags)
        if tid:
            ids[tid] = t
        prev_end = end
    tasks = [t for t in tasks if 'start' in t]
    if not tasks:
        return None
    t0 = min(t['start'] for t in tasks)
    t1 = max(t['end'] for t in tasks)
    if t1 <= t0:
        t1 = t0 + _dt.timedelta(days=1)
    span = (t1 - t0).total_seconds()
    NPT = 9.0
    name_lines = {id(t): _mm_label_lines(t['name'], 34) for t in tasks}
    name_w = min(6.0, max(_mm_text_size(l, NPT)[0] for l in name_lines.values()) + 0.3)
    sec_lines = {s: _mm_label_lines(s, 40) for s in sections if s}
    chart_w = max(6.0, _MM_ROOM_W - name_w - 0.2)
    x0 = name_w + 0.2

    def X(d):
        return x0 + chart_w * (d - t0).total_seconds() / span
    # ticks: a round step giving 5 to 12 of them
    days = span / 86400
    steps = [(1 / 24, 'h'), (3 / 24, 'h'), (6 / 24, 'h'), (12 / 24, 'h'), (1, 'd'), (2, 'd'), (7, 'w'), (14, 'w'),
             (30.44, 'M'), (91.3, 'M'), (182.6, 'M'), (365.25, 'y')]
    step = next((s for s in steps if days / s[0] <= 10), steps[-1])
    ticks = []
    if step[1] in ('M', 'y'):
        months = max(1, round(step[0] / 30.44))
        d = _dt.datetime(t0.year, t0.month, 1)
        while d <= t1:
            if d >= t0:
                ticks.append(d)
            mo = d.month - 1 + months
            d = _dt.datetime(d.year + mo // 12, mo % 12 + 1, 1)
    else:
        d = _dt.datetime(t0.year, t0.month, t0.day)
        if step[1] == 'w':
            d -= _dt.timedelta(days=d.weekday())
        while d <= t1:
            if d >= t0:
                ticks.append(d)
            d += _dt.timedelta(days=step[0])
    pyax = axis_fmt or ('%H:%M' if step[1] == 'h' else '%b %Y' if step[1] in ('M', 'y') else '%Y-%m-%d' if days > 60 else '%b %d')
    cv = _MMCanvas()
    ROW = 0.58
    y = 0.75
    rows = []
    last_sec = object()
    for t in tasks:
        if t['section'] != last_sec:
            last_sec = t['section']
            if t['section']:
                rows.append(('sec', t['section'], y))
                y += 0.55
        nl = name_lines[id(t)]
        h = max(ROW, _mm_text_size(nl, NPT)[1] + 0.22)
        rows.append(('task', t, y, h))
        y += h
    y_end = y + 0.1
    # bands for the sections, alternately shaded
    band_starts = [i for i, r in enumerate(rows) if r[0] == 'sec']
    for k, i in enumerate(band_starts):
        top = rows[i][2]
        bot = rows[band_starts[k + 1]][2] if k + 1 < len(band_starts) else y_end
        if k % 2 == 0:
            cv.shape('rect', (x0 + chart_w + 0.0) / 2, (top + bot) / 2, x0 + chart_w, bot - top, 'rgb 0.955 0.962 0.975',
                     'rgb 0.955 0.962 0.975', 0.005, z=-2)
    for d in ticks:
        x = X(d)
        cv.line([(x, 0.6), (x, y_end)], colour='rgb 0.82 0.84 0.88', width=0.015, z=-1)
        try:
            lab = d.strftime(pyax)
        except ValueError:
            lab = d.strftime('%Y-%m-%d')
        cv.text(x, 0.35, [lab], 8, colour='rgb 0.35 0.38 0.45')
    cv.line([(x0, 0.6), (x0 + chart_w, 0.6)], colour='rgb 0.55 0.58 0.65', width=0.02, z=-1)
    styles = {'crit': ('rgb 0.89 0.45 0.45', 'rgb 0.70 0.20 0.20'), 'active': ('rgb 0.76 0.81 0.96', 'rgb 0.30 0.40 0.75'),
              'done': ('rgb 0.80 0.81 0.83', 'rgb 0.50 0.52 0.56'), '': ('rgb 0.50 0.61 0.82', 'rgb 0.27 0.36 0.58')}
    for r in rows:
        if r[0] == 'sec':
            cv.text(0.0, r[2] + 0.28, sec_lines.get(r[1], [r[1]]), 9.5, bold=True, align='l', colour='rgb 0.15 0.18 0.25')
            continue
        _k, t, top, h = r
        cy = top + h / 2
        cv.text(name_w, cy, name_lines[id(t)], NPT, align='r')
        if 'milestone' in t['tags']:
            mx = X(t['start'] + (t['end'] - t['start']) / 2)
            cv.shape('diamond', mx, cy, 0.36, 0.36, 'rgb 0.20 0.22 0.27', 'rgb 0.20 0.22 0.27', 0.02, z=2)
            continue
        key = 'crit' if 'crit' in t['tags'] else 'active' if 'active' in t['tags'] else 'done' if 'done' in t['tags'] else ''
        fill, stroke = styles[key]
        if 'crit' in t['tags'] and 'done' in t['tags']:
            fill = 'rgb 0.93 0.75 0.75'
        xa, xb = X(t['start']), X(t['end'])
        cv.shape('round', (xa + xb) / 2, cy, max(0.08, xb - xa), h - 0.18, fill, stroke, 0.02, z=2, radius=0.06)
    _mm_add_title(cv, title)
    return cv



# --- class and ER diagrams ----------------------------------------------------------------------------------------

def _mm_poly(cv, pts, fill, stroke, width=0.022, z=3):
    """a closed polygon through page points"""
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    w, h = max(x1 - x0, 0.01), max(y1 - y0, 0.01)
    rel = [(x - x0, y1 - y) for x, y in pts] + [(pts[0][0] - x0, y1 - pts[0][1])]
    cv.items.append((z, len(cv.items), 'shape', ('pie', (x0 + x1) / 2, (y0 + y1) / 2, w, h, fill, stroke, width,
                                                  False, rel)))


def _mm_end_marker(cv, p, q, kind, colour=None):
    """a marker at p of the line from q: returns the point the line should stop at"""
    L = _mmath.hypot(p[0] - q[0], p[1] - q[1]) or 1
    ux, uy = (p[0] - q[0]) / L, (p[1] - q[1]) / L        # towards p
    nx, ny = -uy, ux
    c = colour or _MM_INK

    def at(a, b):                                     # a back along the line, b across it
        return (p[0] - ux * a + nx * b, p[1] - uy * a + ny * b)
    if kind == 'triangle':
        _mm_poly(cv, [p, at(0.3, 0.17), at(0.3, -0.17)], 'rgb 1 1 1', c, 0.022)
        return at(0.3, 0)
    if kind in ('diamond', 'odiamond'):
        _mm_poly(cv, [p, at(0.2, 0.11), at(0.4, 0), at(0.2, -0.11)], c if kind == 'diamond' else 'rgb 1 1 1', c, 0.022)
        return at(0.4, 0)
    if kind == 'vee':
        cv.line([at(0.26, 0.13), p, at(0.26, -0.13)], colour=c, width=0.026, z=3)
        return p
    if kind == 'lollipop':
        cv.shape('circle', *at(0.12, 0), 0.24, 0.24, 'rgb 1 1 1', c, 0.022, z=3)
        return at(0.24, 0)
    # crow's foot ends (ER): '1' one, '01' zero or one, '1n' one or more, '0n' zero or more
    if kind in ('1', '01', '1n', '0n'):
        if kind in ('1n', '0n'):
            cv.line([at(0.3, 0), at(0, 0.15)], colour=c, width=0.026, z=3)
            cv.line([at(0.3, 0), at(0, -0.15)], colour=c, width=0.026, z=3)
        else:
            cv.line([at(0.14, 0.13), at(0.14, -0.13)], colour=c, width=0.026, z=3)
        if kind in ('1', '1n'):
            cv.line([at(0.38, 0.13), at(0.38, -0.13)], colour=c, width=0.026, z=3)
        else:
            cv.shape('circle', *at(0.47, 0), 0.18, 0.18, 'rgb 1 1 1', c, 0.022, z=3)
        return p
    return p


def _mm_classdiagram(src: str):
    body = _mm_body_lines(src)
    classes, order, rels, notes = {}, [], [], []
    styles, cdefs, direction = {}, {}, 'TD'
    groups, node_group, ns = {}, {}, [None]

    def cls(name):
        name = name.strip()
        m = re.match(r'(.*?):::\s*([\w-]+)$', name)
        if m:
            name = m.group(1).strip()
            styles.setdefault(name, []).append(m.group(2))
        generic = ''
        g = re.match(r'(.*?)~(.+)~$', name)
        if g:
            name, generic = g.group(1), g.group(2)
        name = name.strip('`" ')
        if name not in classes:
            classes[name] = {'attrs': [], 'methods': [], 'ann': [], 'generic': '', 'label': name}
            order.append(name)
            if ns[-1]:
                node_group[name] = ns[-1]
        if generic:
            classes[name]['generic'] = generic
        return name

    def member(c, text):
        text = text.strip().rstrip(';')
        if not text:
            return
        m = re.match(r'<<(.+)>>$', text)
        if m:
            classes[c]['ann'].append(m.group(1))
            return
        text = text.replace('~', '<', 1).replace('~', '>', 1) if text.count('~') >= 2 else text
        (classes[c]['methods'] if '(' in text else classes[c]['attrs']).append(text)
    rel_re = re.compile(r'^(\S+?)\s*(?:"([^"]*)"\s*)?(<\|--|\*--|o--|<--|--\|>|--\*|--o|-->|<\.\.|\.\.\|>|\.\.>|<\|\.\.|'
                        r'\(\)--|--\(\)|--|\.\.)\s*(?:"([^"]*)"\s*)?(\S+?)\s*(?::\s*(.*))?$')
    i = 0
    while i < len(body):
        st = body[i]
        i += 1
        low = st.lower()
        if low.startswith('direction '):
            d = st.split()[1].upper()
            direction = {'TB': 'TD'}.get(d, d)
            continue
        if low.startswith(('acctitle', 'accdescr', 'title', 'callback', 'link ', 'click ', 'cssclass')):
            if low.startswith('cssclass'):
                m = re.match(r'cssClass\s+"([^"]+)"\s+(\S+)', st, re.I)
                if m:
                    for n in m.group(1).split(','):
                        styles.setdefault(cls(n), []).append(m.group(2))
            continue
        if low.startswith('classdef '):
            p = st.split(None, 2)
            if len(p) == 3:
                for c in p[1].split(','):
                    cdefs[c] = _mm_style(p[2])
            continue
        if low.startswith('style '):
            p = st.split(None, 2)
            if len(p) == 3:
                styles.setdefault(cls(p[1]), []).append(_mm_style(p[2]))
            continue
        m = re.match(r'namespace\s+(\S+)\s*\{?$', st, re.I)
        if m:
            groups[m.group(1)] = {'title': m.group(1), 'parent': ns[-1]}
            ns.append(m.group(1))
            continue
        if st == '}':
            if len(ns) > 1:
                ns.pop()
            continue
        m = re.match(r'class\s+(\S+?)(?:\s*\[\s*"([^"]*)"\s*\])?\s*(\{)?\s*(\})?$', st, re.I)
        if m:
            c = cls(m.group(1))
            if m.group(2):
                classes[c]['label'] = _mm_text(m.group(2))
            if m.group(3) and not m.group(4):
                while i < len(body) and body[i] != '}':
                    member(c, body[i])
                    i += 1
                i += 1
            continue
        m = re.match(r'<<(.+?)>>\s*(\S+)$', st)
        if m:
            classes[cls(m.group(2))]['ann'].append(m.group(1))
            continue
        m = re.match(r'note\s+for\s+(\S+)\s+"(.*)"$', st, re.I)
        if m:
            notes.append((cls(m.group(1)), _mm_text(m.group(2))))
            continue
        if re.match(r'note\s+"', st, re.I):
            continue
        m = rel_re.match(st)
        if m:
            a, ca, op, cb, b, label = m.groups()
            rels.append({'a': cls(a), 'b': cls(b), 'op': op, 'ca': ca, 'cb': cb, 'label': _mm_text(label or '')})
            continue
        m = re.match(r'(\S+?)\s*:\s*(.+)$', st)
        if m:
            member(cls(m.group(1)), m.group(2))
    if not order:
        return None
    APT = 9.0
    nodes = {}
    for c in order:
        d = classes[c]
        head = ['<<%s>>' % a for a in d['ann']]
        name = d['label'] + ('<%s>' % d['generic'] if d['generic'] else '')
        hw = max([_mm_w(h, APT) for h in head] + [_mm_w(name, _MM_TEXT_PT, True)])
        hh = len(head) * 1.2 * APT * _MM_PT + _MM_TEXT_PT * _MM_PT
        aw, ah = _mm_text_size(d['attrs'], APT) if d['attrs'] else (0, 0)
        mw, mh = _mm_text_size(d['methods'], APT) if d['methods'] else (0, 0)
        w = max(hw, aw, mw) + 0.5
        h = hh + 0.36 + (ah + 0.24 if d['attrs'] else 0.16) + (mh + 0.24 if d['methods'] else 0.16)
        st = {}
        for s in styles.get(c, []):
            st.update(cdefs.get(s, {}) if isinstance(s, str) else s)
        nodes[c] = {'label': name, 'shape': 'rect', 'style': st, 'size': (max(w, 1.8), h),
                    'parts': (head, name, hh, d['attrs'], ah, d['methods'], mh)}

    def draw_node(cv, n, cx, cy, w, h):
        head, name, hh, attrs, ah, methods, mh = nodes[n]['parts']
        lk = _mm_node_look(nodes[n])
        x0, top = cx - w / 2, cy - h / 2
        cv.shape('rect', cx, cy, w, h, lk['fill'], lk['stroke'], lk['width'], lk['dash'])
        y = top + 0.18
        for a in head:
            cv.text(cx, y + APT * _MM_PT / 2, [a], APT, colour=lk['colour'])
            y += 1.2 * APT * _MM_PT
        cv.text(cx, y + _MM_TEXT_PT * _MM_PT / 2, [name], _MM_TEXT_PT, bold=True, colour=lk['colour'])
        y = top + hh + 0.36
        cv.line([(x0, y), (x0 + w, y)], colour=lk['stroke'], width=0.02, z=3)
        if attrs:
            cv.text(x0 + 0.25, y + 0.12 + ah / 2, attrs, APT, align='l', colour=lk['colour'])
            y += ah + 0.24
        else:
            y += 0.16
        cv.line([(x0, y), (x0 + w, y)], colour=lk['stroke'], width=0.02, z=3)
        if methods:
            cv.text(x0 + 0.25, y + 0.12 + mh / 2, methods, APT, align='l', colour=lk['colour'])
        return True
    ops = {   # operator: (dashed, marker at a, marker at b)
        '<|--': (False, 'triangle', None), '--|>': (False, None, 'triangle'), '*--': (False, 'diamond', None),
        '--*': (False, None, 'diamond'), 'o--': (False, 'odiamond', None), '--o': (False, None, 'odiamond'),
        '<--': (False, 'vee', None), '-->': (False, None, 'vee'), '<..': (True, 'vee', None), '..>': (True, None, 'vee'),
        '..|>': (True, None, 'triangle'), '<|..': (True, 'triangle', None), '--': (False, None, None),
        '..': (True, None, None), '()--': (False, 'lollipop', None), '--()': (False, None, 'lollipop')}
    edges = []
    for r in rels:
        dashed, ma, mb = ops[r['op']]
        edges.append({'a': r['a'], 'b': r['b'], 'label': r['label'], 'arrow': 'no', 'dashed': dashed,
                      'ma': ma, 'mb': mb, 'ca': r['ca'], 'cb': r['cb']})
    return _mm_draw_rel(src, nodes, order, edges, groups, node_group, direction, draw_node, notes)


def _mm_draw_rel(src, nodes, order, edges, groups, node_group, direction, draw_node, notes=()):
    """class and ER diagrams: the layered layout, then each line's end markers and the words at its ends"""
    cv = _MMCanvas()
    plain = [dict(e, ma=None, mb=None, room=1.0 if e.get('ca') or e.get('cb') else 0.4 if e.get('ma') or e.get('mb') else 0)
             for e in edges]
    horiz = direction in ('LR', 'RL')
    note_room = {}
    note_sz = []
    for n, text in notes:
        lines = _mm_label_lines(text, 30)
        tw, th = _mm_text_size(lines, 9)
        note_sz.append((n, lines, tw + 0.4, th + 0.3))
        note_room[n] = note_room.get(n, 0) + 0.5 + ((th + 0.3) if horiz else (tw + 0.4))
    lay, sizes = _mm_draw_layered(cv, nodes, order, plain, groups, node_group, direction, draw_node=draw_node,
                                  side_room=note_room)
    # the lines were drawn plain: draw them again with their markers (the plain ones removed)
    cv.items = [it for it in cv.items if it[2] != 'line' or it[0] != 1]
    C = lay['centres']
    pairs = {}
    for ei, e in enumerate(edges):
        if ei in lay['paths'] and len(lay['paths'][ei]) == 2:
            pairs.setdefault(frozenset((e['a'], e['b'])), []).append(ei)
    offset = {}
    for eis in pairs.values():
        for k, ei in enumerate(eis):
            offset[ei] = (k - (len(eis) - 1) / 2) * 0.3
    for ei, e in enumerate(edges):
        if ei not in lay['paths'] or e['a'] == e['b']:
            continue
        pts = [tuple(p) for p in lay['paths'][ei]]
        if offset.get(ei):
            (ax, ay), (bx, by) = pts
            L = _mmath.hypot(bx - ax, by - ay) or 1
            o = offset[ei] * (-1 if str(e['a']) > str(e['b']) else 1)
            pts = [(ax - (by - ay) / L * o, ay + (bx - ax) / L * o), (bx - (by - ay) / L * o, by + (bx - ax) / L * o)]
        for k, end in ((0, 'a'), (-1, 'b')):
            n = e[end]
            w, h = sizes[n]
            nb = pts[1] if k == 0 else pts[-2]
            pts[k] = _mm_clip(nb, pts[k], 'rect', C[n][0], C[n][1], w, h)
        a_stop = _mm_end_marker(cv, pts[0], pts[1], e['ma']) if e['ma'] else pts[0]
        b_stop = _mm_end_marker(cv, pts[-1], pts[-2], e['mb']) if e['mb'] else pts[-1]
        cv.line([a_stop] + pts[1:-1] + [b_stop], dash='dashed' if e['dashed'] else None)
        for k, key in ((0, 'ca'), (-1, 'cb')):        # the words at the ends (cardinalities)
            if e.get(key):
                p, q = pts[k], pts[1] if k == 0 else pts[-2]
                L = _mmath.hypot(q[0] - p[0], q[1] - p[1]) or 1
                ux, uy = (q[0] - p[0]) / L, (q[1] - p[1]) / L
                tw, th = _mm_text_size([e[key]], 8.5)
                side = 0.12 + max(tw, th) / 2
                cv.text(p[0] + ux * (0.55 + th / 2) - uy * side, p[1] + uy * (0.55 + th / 2) + ux * side, [e[key]], 8.5,
                        colour='rgb 0.25 0.28 0.35')
    placed = {}
    for n, lines, w, h in note_sz:                   # notes beside their boxes, in the room left for them
        if n not in C:
            continue
        (cx, cy), (nw, nh) = C[n], sizes[n]
        k = placed.get(n, lay['self_room'].get(n, 0))
        if horiz:
            x, y = cx, cy + nh / 2 + 0.5 + k + h / 2
            a, b = (cx, cy + nh / 2), (x, y - h / 2)
            placed[n] = k + h + 0.5
        else:
            x, y = cx + nw / 2 + 0.5 + k + w / 2, cy
            a, b = (cx + nw / 2, cy), (x - w / 2, y)
            placed[n] = k + w + 0.5
        cv.line([a, b], dash='dashed', colour=_MM_NOTE_LINE, width=0.02)
        cv.shape('folded', x, y, w, h, _MM_NOTE_FILL, _MM_NOTE_LINE, 0.022, z=3)
        cv.text(x, y, lines, 9)
    _mm_add_title(cv, _mm_title(src))
    return cv


def _mm_erdiagram(src: str):
    body = _mm_body_lines(src)
    ents, order, rels, direction = {}, [], [], 'TD'
    styles, cdefs = {}, {}

    def ent(name):
        name = name.strip().strip('"')
        m = re.match(r'(.*?)\s*\[\s*"?(.*?)"?\s*\]$', name)
        alias = None
        if m:
            name, alias = m.group(1), m.group(2)
        m = re.match(r'(.*?):::\s*([\w-]+)$', name)
        if m:
            name = m.group(1).strip()
            styles.setdefault(name, []).append(m.group(2))
        if name not in ents:
            ents[name] = {'attrs': [], 'label': name}
            order.append(name)
        if alias:
            ents[name]['label'] = alias
        return name
    card = {'||': '1', '|o': '01', 'o|': '01', '}|': '1n', '|{': '1n', '}o': '0n', 'o{': '0n'}
    words = {'only one': '1', 'one': '1', '1': '1', 'zero or one': '01', 'one or zero': '01',
             'one or more': '1n', 'one or many': '1n', 'many(1)': '1n', '1+': '1n',
             'zero or more': '0n', 'zero or many': '0n', 'many(0)': '0n', '0+': '0n'}
    rel_re = re.compile(r'^(.+?)\s+(\|\||\|o|o\||\}\||\}o)(--|\.\.)(\|\||\|o|o\||\|\{|o\{)\s+(.+?)\s*:\s*(.*)$')
    i = 0
    while i < len(body):
        st = body[i]
        i += 1
        low = st.lower()
        if low.startswith('direction '):
            d = st.split()[1].upper()
            direction = {'TB': 'TD'}.get(d, d)
            continue
        if low.startswith(('acctitle', 'accdescr', 'title')):
            continue
        if low.startswith('classdef '):
            p = st.split(None, 2)
            if len(p) == 3:
                for c in p[1].split(','):
                    cdefs[c] = _mm_style(p[2])
            continue
        if low.startswith('style '):
            p = st.split(None, 2)
            if len(p) == 3:
                for n in p[1].split(','):
                    styles.setdefault(ent(n), []).append(_mm_style(p[2]))
            continue
        if low.startswith('class '):
            p = st.split()
            if len(p) >= 3:
                for n in p[1].split(','):
                    styles.setdefault(ent(n), []).append(p[2])
            continue
        m = re.match(r'(.+?)\s*\{\s*$', st)
        if m:
            e = ent(m.group(1))
            while i < len(body) and body[i] != '}':
                parts = re.match(r'(\S+)\s+(\S+)((?:\s+(?:PK|FK|UK)\s*,?)*)\s*(?:"(.*)")?\s*$', body[i])
                if parts:
                    keys = re.sub(r'\s+', '', parts.group(3) or '').replace(',', ', ')
                    ents[e]['attrs'].append((parts.group(1), parts.group(2), keys, _mm_text(parts.group(4) or '')))
                i += 1
            i += 1
            continue
        m = rel_re.match(st)
        if m:
            a, ca, line, cb, b, label = m.groups()
            rels.append((ent(a), card[ca], line == '..', card[cb], ent(b), _mm_text(label.strip().strip('"'))))
            continue
        m = re.match(r'(.+?)\s+(only one|zero or one|one or zero|one or more|one or many|many\(1\)|1\+|zero or more|'
                     r'zero or many|many\(0\)|0\+|one|1)\s+(to|optionally to)\s+(only one|zero or one|one or zero|'
                     r'one or more|one or many|many\(1\)|1\+|zero or more|zero or many|many\(0\)|0\+|one|1)\s+(.+?)\s*:\s*(.*)$',
                     st, re.I)
        if m:
            a, ca, to, cb, b, label = m.groups()
            rels.append((ent(a), words[ca.lower()], to.lower() != 'to', words[cb.lower()], ent(b),
                         _mm_text(label.strip().strip('"'))))
            continue
        if re.match(r'^[\w-]+$', st):
            ent(st)
    if not order:
        return None
    APT = 9.0
    nodes = {}
    for n in order:
        d = ents[n]
        cols = [[a[k] for a in d['attrs']] for k in range(4)]
        cw = [max([_mm_line_w(x, APT, k == 2) for x in col] + [0]) for k, col in enumerate(cols)]
        name_w = _mm_w(d['label'], _MM_TEXT_PT, True) + 0.6
        rows_w = sum(c + 0.3 for c in cw if c > 0) + 0.2
        w = max(name_w, rows_w, 1.8)
        hh = _MM_TEXT_PT * _MM_PT + 0.36
        h = hh + len(d['attrs']) * 0.46 + (0.12 if d['attrs'] else 0)
        st = {}
        for s in styles.get(n, []):
            st.update(cdefs.get(s, {}) if isinstance(s, str) else s)
        nodes[n] = {'label': d['label'], 'shape': 'rect', 'style': st, 'size': (w, h), 'cw': cw, 'hh': hh}

    def draw_node(cv, n, cx, cy, w, h):
        nd = nodes[n]
        lk = _mm_node_look(nd)
        x0, top = cx - w / 2, cy - h / 2
        cv.shape('rect', cx, cy, w, h, 'rgb 1 1 1' if ents[n]['attrs'] else lk['fill'], lk['stroke'], lk['width'], lk['dash'])
        if ents[n]['attrs']:
            cv.shape('rect', cx, top + nd['hh'] / 2, w, nd['hh'], lk['fill'], lk['stroke'], lk['width'], z=2)
        cv.text(cx, top + nd['hh'] / 2, [nd['label']], _MM_TEXT_PT, bold=True, colour=lk['colour'])
        y = top + nd['hh'] + 0.06
        for k, a in enumerate(ents[n]['attrs']):
            if k % 2 == 1:
                cv.shape('rect', cx, y + 0.23, w - 0.06, 0.46, 'rgb 0.96 0.965 0.98', 'rgb 0.96 0.965 0.98', 0.005, z=2)
            x = x0 + 0.2
            for j, txt in enumerate(a):
                if nd['cw'][j] <= 0:
                    continue
                if txt:
                    cv.text(x, y + 0.23, [txt], APT, bold=(j == 2), align='l',
                            colour='rgb 0.35 0.38 0.45' if j in (0, 3) else None)
                x += nd['cw'][j] + 0.3
            y += 0.46
        return True
    edges = [{'a': a, 'b': b, 'label': label, 'arrow': 'no', 'dashed': dashed, 'ma': ca, 'mb': cb}
             for a, ca, dashed, cb, b, label in rels]
    return _mm_draw_rel(src, nodes, order, edges, {}, {}, direction, draw_node)



# --- xy charts and git graphs -------------------------------------------------------------------------------------

def _mm_nice_ticks(lo: float, hi: float, n: int = 6) -> list:
    """round tick values covering lo..hi, about n of them"""
    if hi <= lo:
        hi = lo + 1
    raw = (hi - lo) / max(1, n)
    mag = 10 ** _mmath.floor(_mmath.log10(raw))
    step = next(s * mag for s in (1, 2, 2.5, 5, 10) if s * mag >= raw)
    t = _mmath.floor(lo / step + 1e-9) * step
    out = []
    while t <= hi + step * 1e-6:
        out.append(round(t, 10))
        t += step
    return out


def _mm_xychart_beta(src: str):
    body = _mm_body_lines(src)
    title, xcats, xtitle, ytitle, yr, series = _mm_title(src), None, '', '', None, []
    xr = None
    for st in body:
        low = st.lower()
        if low.startswith('title'):
            title = _mm_text(st[5:].strip())
        elif low.startswith('x-axis'):
            rest = st[6:].strip()
            m = re.match(r'("[^"]*"|[^\s\[]+)?\s*(\[.*\])?\s*(?:([-\d.]+)\s*-->\s*([-\d.]+))?\s*$', rest)
            if m:
                if m.group(1) and not re.fullmatch(r'[-\d.]+', m.group(1) or ''):
                    xtitle = _mm_text(m.group(1))
                if m.group(2):
                    xcats = [_mm_text(x) for x in re.findall(r'"[^"]*"|[^,\[\]]+', m.group(2)[1:-1]) if x.strip()]
                if m.group(3):
                    xr = (float(m.group(3)), float(m.group(4)))
        elif low.startswith('y-axis'):
            rest = st[6:].strip()
            m = re.match(r'("[^"]*"|[^\s]+?)?\s*(?:([-\d.]+)\s*-->\s*([-\d.]+))?\s*$', rest)
            if m:
                if m.group(1) and not re.fullmatch(r'[-\d.]+', m.group(1)):
                    ytitle = _mm_text(m.group(1))
                if m.group(2):
                    yr = (float(m.group(2)), float(m.group(3)))
        else:
            m = re.match(r'(line|bar)\s*(?:"[^"]*"\s*)?\[(.*)\]\s*$', st, re.I)
            if m:
                vals = [float(v) for v in re.findall(r'[-+]?\d*\.?\d+(?:e[-+]?\d+)?', m.group(2))]
                if vals:
                    series.append((m.group(1).lower(), vals))
    if not series:
        return None
    n = max(len(v) for _k, v in series)
    if not xcats:
        if xr:
            xcats = [_mm_num(str(xr[0] + (xr[1] - xr[0]) * i / max(1, n - 1))) for i in range(n)]
        else:
            xcats = [str(i + 1) for i in range(n)]
    n = max(n, len(xcats))
    allv = [v for _k, vs in series for v in vs]
    lo, hi = yr if yr else (min(0.0, min(allv)), max(allv))
    ticks = _mm_nice_ticks(lo, hi)
    if not yr:
        lo, hi = min(lo, ticks[0]), max(hi, ticks[-1])
    else:
        ticks = [t for t in ticks if lo - 1e-9 <= t <= hi + 1e-9]
    W, H = 12.5, 6.5
    tick_w = max(_mm_w(_mm_num(str(t)), 8) for t in ticks)
    x0 = tick_w + 0.25 + (0.6 if ytitle else 0)
    band = W / n
    cv = _MMCanvas()

    def Y(v):
        return H - (v - lo) / (hi - lo) * H if hi > lo else H

    def X(i):
        return x0 + band * (i + 0.5)
    for t in ticks:
        y = Y(t)
        cv.line([(x0, y), (x0 + W, y)], colour='rgb 0.86 0.87 0.90', width=0.015, z=-1)
        cv.text(x0 - 0.15, y, [_mm_num(str(t))], 8, align='r', colour='rgb 0.30 0.33 0.40')
    cv.line([(x0, 0), (x0, H)], colour='rgb 0.45 0.48 0.55', width=0.02, z=0)
    cv.line([(x0, Y(max(lo, 0)) if lo <= 0 <= hi else H), (x0 + W, Y(max(lo, 0)) if lo <= 0 <= hi else H)],
            colour='rgb 0.45 0.48 0.55', width=0.02, z=0)
    # category labels: slanted when they would not fit side by side
    lab_w = max(_mm_w(c, 8) for c in xcats)
    slant = lab_w > band - 0.1
    for i, c in enumerate(xcats):                     # labels too wide side by side: on two rows
        row = i % 2 if slant else 0
        if row:
            cv.line([(X(i), H + 0.05), (X(i), H + 0.5)], colour='rgb 0.75 0.77 0.82', width=0.012, z=-1)
        cv.text(X(i), H + 0.3 + row * 0.4, [c], 8, colour='rgb 0.30 0.33 0.40')
    bars = [vs for k, vs in series if k == 'bar']
    nb = len(bars)
    bi = 0
    for si, (kind, vs) in enumerate(series):
        col = _mm_colour(_MM_PALETTE[si % len(_MM_PALETTE)])
        if kind == 'bar':
            bw = band * 0.7 / nb
            for i, v in enumerate(vs):
                xc = X(i) - band * 0.35 + bw * (bi + 0.5)
                base = Y(max(lo, min(hi, 0))) if lo <= 0 <= hi else H
                y = Y(v)
                cv.shape('rect', xc, (y + base) / 2, bw * 0.92, max(0.01, abs(base - y)), col, col, 0.01, z=1)
            bi += 1
        else:
            pts = [(X(i), Y(v)) for i, v in enumerate(vs)]
            cv.line(pts, colour=col, width=0.045, z=2)
            for p in pts:
                cv.shape('circle', p[0], p[1], 0.13, 0.13, col, col, 0.01, z=3)
    if ytitle:
        lines = [ytitle]
        tw, th = _mm_text_size(lines, 9)
        cv.text(th / 2, H / 2, lines, 9, angle=90, colour='rgb 0.20 0.22 0.27')
    if xtitle:
        _x0, _y0, _x1, y1 = cv.bbox()
        cv.text(x0 + W / 2, y1 + 0.35, [xtitle], 9, colour='rgb 0.20 0.22 0.27')
    _mm_add_title(cv, title)
    return cv


def _mm_gitgraph(src: str):
    body = _mm_body_lines(src)
    branches = {'main': {'lane': 0, 'head': None, 'order': 0}}
    first = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', src.replace('\r', ''), flags=re.S).strip().split('\n')[0]
    m = re.search(r'mainBranchName\s*[\'"]?\s*:\s*[\'"]([^\'"]+)', src)
    main = m.group(1) if m else 'main'
    if main != 'main':
        branches = {main: {'lane': 0, 'head': None, 'order': 0}}
    cur = main
    commits = []

    def attrs(s):
        return {k.lower(): _mm_text(v) for k, v in re.findall(r'(\w+)\s*:\s*("[^"]*"|\S+)', s)}
    for st in body:
        low = st.lower()
        if low.startswith('commit'):
            a = attrs(st[6:])
            c = {'id': a.get('id', ''), 'tag': a.get('tag', ''), 'type': a.get('type', 'NORMAL').upper(),
                 'branch': cur, 'parents': [branches[cur]['head']] if branches[cur]['head'] is not None else []}
            commits.append(c)
            branches[cur]['head'] = len(commits) - 1
        elif low.startswith('branch '):
            parts = st.split(None, 1)[1]
            name = re.split(r'\s+order\s*:', parts)[0].strip().strip('"')
            om = re.search(r'order\s*:\s*(\d+)', parts)
            if name not in branches:
                branches[name] = {'lane': len(branches), 'head': branches[cur]['head'],
                                  'order': int(om.group(1)) if om else len(branches)}
            cur = name
        elif low.startswith(('checkout ', 'switch ')):
            name = st.split(None, 1)[1].strip().strip('"')
            if name not in branches:
                branches[name] = {'lane': len(branches), 'head': branches[cur]['head'], 'order': len(branches)}
            cur = name
        elif low.startswith('merge '):
            rest = st.split(None, 1)[1]
            name = rest.split()[0].strip('"')
            a = attrs(rest[len(name) + 1:])
            if name in branches:
                ps = [p for p in (branches[cur]['head'], branches[name]['head']) if p is not None]
                commits.append({'id': a.get('id', ''), 'tag': a.get('tag', ''), 'type': a.get('type', 'MERGE').upper(),
                                'branch': cur, 'parents': ps, 'merge': True})
                branches[cur]['head'] = len(commits) - 1
        elif low.startswith('cherry-pick'):
            a = attrs(st[11:])
            commits.append({'id': a.get('id', '') and 'cherry: ' + a.get('id', ''), 'tag': a.get('tag', ''),
                            'type': 'CHERRY', 'branch': cur,
                            'parents': [branches[cur]['head']] if branches[cur]['head'] is not None else []})
            branches[cur]['head'] = len(commits) - 1
    if not commits:
        return None
    lanes = sorted(branches, key=lambda b: (branches[b]['order'], branches[b]['lane']))
    used = [b for b in lanes if any(c['branch'] == b for c in commits)]
    lane_y = {b: i * 1.5 for i, b in enumerate(used)}
    colour = {b: _mm_colour(_MM_PALETTE[i % len(_MM_PALETTE)]) for i, b in enumerate(lanes)}
    name_w = max(_mm_w(b, 9, True) for b in used) + 0.5
    lab_w = max([_mm_w(c['id'], 7.5) for c in commits] or [0])
    step = max(1.1, (lab_w + 0.25) / 2)               # names under the commits, on two rows
    x0 = name_w + 0.6
    X = {i: x0 + i * step for i in range(len(commits))}
    cv = _MMCanvas()
    for b in used:                                    # the branch names, in a pill of the branch's colour
        y = lane_y[b]
        cv.shape('stadium', name_w / 2, y, name_w, 0.5, _mm_tint(colour[b], 0.7), colour[b], 0.022, z=2)
        cv.text(name_w / 2, y, [b], 9, bold=True, z=5)
        first_x = min(X[i] for i, c in enumerate(commits) if c['branch'] == b)
        last_x = max(X[i] for i, c in enumerate(commits) if c['branch'] == b)
        cv.line([(name_w, y), (first_x if b == used[0] else name_w + 0.3, y)], colour='rgb 0.80 0.82 0.86',
                dash='dashed', width=0.02, z=0)
        cv.line([(first_x, y), (last_x, y)], colour=colour[b], width=0.06, z=1)
    for i, c in enumerate(commits):
        x, y = X[i], lane_y[c['branch']]
        for k, p in enumerate(c['parents']):
            pc = commits[p]
            px, py = X[p], lane_y[pc['branch']]
            if py == y:
                continue
            col = colour[pc['branch']] if c.get('merge') and k > 0 else colour[c['branch']]
            mx = (px + x) / 2
            cv.curve((px, py), (mx, py), (mx, y), (x, y), colour=col, width=0.06, z=1)
        col = colour[c['branch']]
        if c['type'] == 'HIGHLIGHT':
            cv.shape('rect', x, y, 0.42, 0.42, col, 'rgb 0.2 0.22 0.27', 0.03, z=3)
        elif c['type'] == 'REVERSE':
            cv.shape('circle', x, y, 0.42, 0.42, col, 'rgb 0.2 0.22 0.27', 0.03, z=3)
            cv.line([(x - 0.12, y - 0.12), (x + 0.12, y + 0.12)], colour='rgb 1 1 1', width=0.035, z=4)
            cv.line([(x - 0.12, y + 0.12), (x + 0.12, y - 0.12)], colour='rgb 1 1 1', width=0.035, z=4)
        else:
            cv.shape('circle', x, y, 0.42, 0.42, col, 'rgb 1 1 1' if not c.get('merge') else col, 0.04, z=3)
            if c.get('merge'):
                cv.shape('circle', x, y, 0.2, 0.2, 'rgb 1 1 1', 'rgb 1 1 1', 0.01, z=4)
        if c['id']:                                   # the commit's name below it, every other one lower
            low = 0.36 if i % 2 else 0
            if low:
                cv.line([(x, y + 0.22), (x, y + 0.5)], colour='rgb 0.75 0.77 0.82', width=0.012, z=0)
            cv.text(x, y + 0.42 + low, [c['id']], 7.5, colour='rgb 0.25 0.28 0.35', bg='rgb 1 1 1', z=5)
        if c['tag']:
            tw, th = _mm_text_size([c['tag']], 7.5)
            cv.shape('folded', x, y - 0.55, tw + 0.3, th + 0.18, 'rgb 1.0 0.976 0.835', _MM_NOTE_LINE, 0.02, z=4)
            cv.text(x, y - 0.55, [c['tag']], 7.5, z=5)
    _mm_add_title(cv, _mm_title(src))
    return cv



# --- mind maps, timelines, quadrant charts, user journeys ---------------------------------------------------------

def _mm_mindmap(src: str):
    text = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', src.replace('\r', ''), flags=re.S)
    text = re.sub(r'%%\{.*?\}%%', '', text, flags=re.S)
    raw = [l for l in text.split('\n') if l.strip() and not l.strip().startswith('%%')][1:]
    nodes, order, edges, stack = {}, [], [], []
    shapes = (('((', '))', 'circle'), ('))', '((', 'round'), (')', '(', 'round'), ('{{', '}}', 'hexagon'),
              ('[', ']', 'rect'), ('(', ')', 'round'))
    branch = {}
    for l in raw:
        s = l.strip()
        if s.startswith('::icon') or s.startswith(':::'):
            continue
        s = re.sub(r':::\s*[\w\s-]+$', '', s).strip()
        indent = len(l) - len(l.lstrip())
        label, shape = s, 'round'
        m = re.match(r'([\w-]*)\s*(.*)$', s)
        for op, cl, sh in shapes:
            mm = re.match(r'^([\w-]*)' + re.escape(op) + r'(.*)' + re.escape(cl) + r'\s*$', s)
            if mm:
                label, shape = mm.group(2), sh
                break
        nid = 'm%d' % len(order)
        nodes[nid] = {'label': _mm_text(label.strip('"')) or ' ', 'shape': shape, 'style': {}}
        order.append(nid)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stack:
            parent = stack[-1][1]
            edges.append({'a': parent, 'b': nid, 'label': '', 'arrow': 'no'})
            branch[nid] = branch.get(parent, nid) if parent != order[0] else nid
        stack.append((indent, nid))
    if not order:
        return None
    tops = []
    for n in order[1:]:
        b = branch.get(n)
        if b and b not in tops:
            tops.append(b)
    for n in order:                                  # each main branch in a colour of its own
        if n == order[0]:
            nodes[n]['style'] = {'fill': '#dfe6f3', 'stroke': '#4e5d7a', 'font-weight': 'bold'}
        elif branch.get(n) in tops:
            c = _MM_PALETTE[tops.index(branch[n]) % len(_MM_PALETTE)]
            r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
            nodes[n]['style'] = {'fill': '#%02x%02x%02x' % tuple(int(v + (255 - v) * 0.78) for v in (r, g, b)),
                                 'stroke': c}
    cv = _MMCanvas()
    _mm_draw_layered(cv, nodes, order, edges, {}, {}, 'LR')
    _mm_add_title(cv, _mm_title(src))
    return cv


def _mm_timeline(src: str):
    body = _mm_body_lines(src)
    title, periods, sec = _mm_title(src), [], None
    for st in body:
        low = st.lower()
        if low.startswith('title'):
            title = _mm_text(st[5:].strip())
        elif low.startswith('section'):
            sec = _mm_text(st[7:].strip())
        elif st.startswith(':') and periods:
            periods[-1]['events'] += [_mm_text(e) for e in st[1:].split(':') if e.strip()]
        elif low.startswith(('acctitle', 'accdescr')):
            continue
        else:
            parts = [p.strip() for p in st.split(':')]
            periods.append({'name': _mm_text(parts[0]), 'events': [_mm_text(e) for e in parts[1:] if e], 'sec': sec})
    if not periods:
        return None
    PT = 9.0
    secs = []
    for p in periods:
        if not secs or secs[-1][0] != p['sec']:
            secs.append([p['sec'], []])
        secs[-1][1].append(p)
    colw = 3.0
    cv = _MMCanvas()
    has_sec = any(s for s, _ in secs)
    y_per = 0.9 if has_sec else 0.0
    x = 0.0
    col_x = {}
    for si, (s, ps) in enumerate(secs):
        c = _mm_colour(_MM_PALETTE[si % len(_MM_PALETTE)])
        x0 = x
        for p in ps:
            col_x[id(p)] = (x + colw / 2, c)
            x += colw + 0.2
        if s:
            lines = _mm_label_lines(s, int(colw * len(ps) * 4))
            cv.shape('round', (x0 + x - 0.2) / 2, 0.35, x - 0.2 - x0, 0.6, _mm_tint(c, 0.55), c, 0.022, radius=0.1)
            cv.text((x0 + x - 0.2) / 2, 0.35, lines, PT + 0.5, bold=True)
    axis_y = y_per + 1.05
    cv.line([(-0.2, axis_y), (x, axis_y)], head='solid', colour='rgb 0.45 0.48 0.55', width=0.03)
    for p in periods:
        cx, c = col_x[id(p)]
        lines = _mm_label_lines(p['name'], 18)
        tw, th = _mm_text_size(lines, PT + 0.5, True)
        cv.shape('round', cx, y_per + 0.4, colw - 0.1, max(0.6, th + 0.25), _mm_tint(c, 0.6), c, 0.022, radius=0.1)
        cv.text(cx, y_per + 0.4, lines, PT + 0.5, bold=True)
        y = axis_y + 0.35
        cv.line([(cx, y_per + 0.4 + max(0.6, th + 0.25) / 2), (cx, axis_y)], colour=c, width=0.03)
        for e in p['events']:
            el = _mm_label_lines(e, 20)
            ew, eh = _mm_text_size(el, PT)
            cv.line([(cx, y - 0.35), (cx, y)], colour=c, width=0.02, z=0)
            cv.shape('round', cx, y + (eh + 0.25) / 2, colw - 0.25, eh + 0.25, _mm_tint(c, 0.85), c, 0.02, radius=0.08)
            cv.text(cx, y + (eh + 0.25) / 2, el, PT)
            y += eh + 0.25 + 0.2
    _mm_add_title(cv, title)
    return cv


def _mm_quadrantchart(src: str):
    body = _mm_body_lines(src)
    title, xa, ya, quads, pts = _mm_title(src), ('', ''), ('', ''), {}, []
    for st in body:
        low = st.lower()
        if low.startswith('title'):
            title = _mm_text(st[5:].strip())
        elif low.startswith('x-axis'):
            p = st[6:].split('-->')
            xa = (_mm_text(p[0]), _mm_text(p[1]) if len(p) > 1 else '')
        elif low.startswith('y-axis'):
            p = st[6:].split('-->')
            ya = (_mm_text(p[0]), _mm_text(p[1]) if len(p) > 1 else '')
        elif re.match(r'quadrant-[1-4]\b', low):
            quads[int(low[9])] = _mm_text(st[10:].strip())
        else:
            m = re.match(r'(.+?)\s*(?::::\s*\S+\s*)?:\s*\[\s*([\d.]+)\s*,\s*([\d.]+)\s*\]', st)
            if m:
                pts.append((_mm_text(m.group(1)), float(m.group(2)), float(m.group(3))))
    S = 9.0
    cv = _MMCanvas()
    fills = {1: 'rgb 0.90 0.95 0.90', 2: 'rgb 0.92 0.94 0.98', 3: 'rgb 0.97 0.95 0.92', 4: 'rgb 0.96 0.93 0.95'}
    for q, (qx, qy) in {1: (1, 0), 2: (0, 0), 3: (0, 1), 4: (1, 1)}.items():
        cx, cy = qx * S / 2 + S / 4, qy * S / 2 + S / 4
        cv.shape('rect', cx, cy, S / 2, S / 2, fills[q], 'rgb 1 1 1', 0.03, z=-1)
        if q in quads:
            lines = _mm_label_lines(quads[q], 26)
            cv.text(cx, qy * S / 2 + 0.45, lines, 9.5, bold=True, colour='rgb 0.30 0.33 0.40')
    for label, px, py in pts:
        x, y = px * S, (1 - py) * S
        cv.shape('circle', x, y, 0.26, 0.26, _mm_colour(_MM_PALETTE[0]), 'rgb 1 1 1', 0.02, z=3)
        cv.text(x, y + 0.32, _mm_label_lines(label, 24), 8.5, bg=None)
    if xa[0]:
        cv.text(0.1, S + 0.35, [xa[0]], 9, align='l')
    if xa[1]:
        cv.text(S - 0.1, S + 0.35, [xa[1]], 9, align='r')
    if ya[0]:
        tw, th = _mm_text_size([ya[0]], 9)
        cv.text(-0.35, S - 0.1 - tw / 2, [ya[0]], 9, angle=90)
    if ya[1]:
        tw, th = _mm_text_size([ya[1]], 9)
        cv.text(-0.35, 0.1 + tw / 2, [ya[1]], 9, angle=90)
    _mm_add_title(cv, title)
    return cv


def _mm_journey(src: str):
    body = _mm_body_lines(src)
    title, sec, tasks = _mm_title(src), '', []
    for st in body:
        low = st.lower()
        if low.startswith('title'):
            title = _mm_text(st[5:].strip())
        elif low.startswith('section'):
            sec = _mm_text(st[7:].strip())
        elif ':' in st:
            p = [x.strip() for x in st.split(':')]
            try:
                score = max(1, min(5, int(float(p[1]))))
            except (ValueError, IndexError):
                score = 3
            tasks.append({'name': _mm_text(p[0]), 'score': score, 'who': _mm_text(p[2]) if len(p) > 2 else '', 'sec': sec})
    if not tasks:
        return None
    colw, PT = 2.6, 9.0
    cv = _MMCanvas()
    secs = []
    for t in tasks:
        if not secs or secs[-1][0] != t['sec']:
            secs.append([t['sec'], []])
        secs[-1][1].append(t)
    x = 0.0
    top_task = 0.9
    task_h = max(_mm_text_size(_mm_label_lines(t['name'], 16), PT)[1] for t in tasks) + 0.3
    track_top = top_task + task_h + 0.4
    track_h = 2.4
    for si, (s, ts) in enumerate(secs):
        c = _mm_colour(_MM_PALETTE[si % len(_MM_PALETTE)])
        x0 = x
        for t in ts:
            cx = x + colw / 2
            cv.shape('round', cx, top_task + task_h / 2, colw - 0.15, task_h, _mm_tint(c, 0.8), c, 0.022, radius=0.1)
            cv.text(cx, top_task + task_h / 2, _mm_label_lines(t['name'], 16), PT)
            y = track_top + track_h * (5 - t['score']) / 4
            cv.line([(cx, top_task + task_h), (cx, track_top + track_h + 0.3)], dash='dashed',
                    colour='rgb 0.75 0.77 0.82', width=0.015, z=-1)
            good = (t['score'] - 1) / 4
            face = 'rgb %.2f %.2f 0.35' % (0.85 - 0.45 * good, 0.40 + 0.40 * good)
            cv.shape('circle', cx, y, 0.5, 0.5, face, 'rgb 1 1 1', 0.02, z=3)
            cv.text(cx, y, [str(t['score'])], 9, bold=True, colour='rgb 1 1 1', z=4)
            if t['who']:
                cv.text(cx, track_top + track_h + 0.6, _mm_label_lines(t['who'], 18), 8, colour='rgb 0.35 0.38 0.45')
            x += colw
        if s:
            cv.shape('round', (x0 + x) / 2, 0.35, x - x0 - 0.15, 0.6, _mm_tint(c, 0.5), c, 0.022, radius=0.1)
            cv.text((x0 + x) / 2, 0.35, _mm_label_lines(s, int((x - x0) * 4)), PT + 0.5, bold=True)
    for k, lab in ((5, '5'), (3, '3'), (1, '1')):
        y = track_top + track_h * (5 - k) / 4
        cv.line([(-0.1, y), (x, y)], colour='rgb 0.88 0.89 0.92', width=0.012, z=-2)
        cv.text(-0.3, y, [lab], 8, colour='rgb 0.45 0.48 0.55')
    _mm_add_title(cv, title)
    return cv


# --- the diagram as Lout ----------------------------------------------------------------------------------------

def _mm_kind(src: str) -> str:
    text = re.sub(r'\A\s*---\n.*?\n---[ \t]*\n', '', src.replace('\r', ''), flags=re.S)
    text = re.sub(r'%%\{.*?\}%%', '', text, flags=re.S)
    for l in text.split('\n'):
        l = l.strip()
        if l and not l.startswith('%%'):
            return l.split()[0].rstrip(':;')
    return ''


def _mermaid_to_lout(src: str) -> str | None:
    """a mermaid diagram as a Lout drawing (a centred display, or a figure placed where it fits when it is tall),
    or None (a kind not drawn here, or a diagram this cannot read)"""
    kind = _mm_kind(src).lower()
    makers = {'graph': _mm_flowchart, 'flowchart': _mm_flowchart, 'flowchart-elk': _mm_flowchart}
    for name in ('sequencediagram', 'statediagram', 'statediagram-v2', 'pie', 'gantt', 'classdiagram',
                 'erdiagram', 'journey', 'timeline', 'gitgraph', 'xychart-beta', 'mindmap', 'quadrantchart'):
        fn = globals().get('_mm_' + name.replace('-', '_'))
        if fn:
            makers[name] = fn
    maker = makers.get(kind)
    if not maker:
        return None
    try:
        cv = maker(src)
    except Exception:  # noqa: BLE001 -- a diagram it cannot read is named in the text instead
        if os.environ.get('MDLOUT_DEBUG'):
            traceback.print_exc()
        return None
    if cv is None or not cv.items:
        return None
    body, W, H = cv.lout()
    f = min(1.0, _MM_ROOM_W / W, _MM_ROOM_H / H)
    global _mermaid_floats
    if f < 0.33:
        # far too big for one page at a readable size: cut it into parts across its length (between its boxes),
        # each part a page high at most, at the tops of the pages that follow (in order), the text going on here
        parts, vertical = _mm_split(cv)
        if len(parts) > 1:
            _mermaid_floats = True
            # narrow parts side by side (wide ones one above the other), as many as a page holds
            drawn = [part.lout() for part in parts]
            pages, cur, used = [], [], 0.0
            for pb, pw, ph in drawn:
                size = pw if vertical else ph
                room = _MM_ROOM_W if vertical else _MM_ROOM_H
                if cur and used + 0.8 + size > room:
                    pages.append(cur)
                    cur, used = [], 0.0
                used += size + (0.8 if cur else 0)
                cur.append((pb, pw, ph))
            pages.append(cur)
            out = []
            for page in pages:
                pw = sum(w for _b, w, _h in page) + 0.8 * (len(page) - 1) if vertical else max(w for _b, w, _h in page)
                ph = max(h for _b, _w, h in page) if vertical else sum(h for _b, _w, h in page) + 0.8 * (len(page) - 1)
                pf = min(1.0, _MM_ROOM_W / pw, _MM_ROOM_H / ph)
                joined = (' |0.8c ' if vertical else ' //0.8c ').join('{ %s }' % b for b, _w, _h in page)
                pobj = ('{ %.3f } @Scale { %s }' % (pf, joined)) if pf < 0.999 else '{ %s }' % joined
                out.append('@Figure @Location { PageTop } %s' % pobj)
            return '\n@LP\n'.join(out) + '\n@LP\n{}'
    obj = ('{ %.3f } @Scale { %s }' % (f, body)) if f < 0.999 else '{ %s }' % body
    if H * f > 10.0:
        # a tall drawing: here if it fits on the page, else at the top of the next page while the text goes on
        # filling this one (a display would move to the next page and leave this one's foot empty)
        _mermaid_floats = True
        # (an empty paragraph after it: a figure that is the very last thing and does not fit on the last page is
        # otherwise dropped by Lout without a word)
        return '@Figure @Location { TryAfterLine } %s\n@LP\n{}' % obj
    return '@CentredDisplay %s' % obj


def _mm_split(cv):
    """a drawing far too big for a page, cut across its length into parts that each fit a page at a readable size:
    cut between boxes (lines crossing a cut are cut there, a note says where the drawing goes on)"""
    x0, y0, x1, y1 = cv.bbox()
    W, H = x1 - x0, y1 - y0
    vertical = (_MM_ROOM_H / H) <= (_MM_ROOM_W / W)  # cut across the height (else across the width)
    if vertical:
        s = min(1.0, _MM_ROOM_W / W)
        step = (_MM_ROOM_H - 1.0) / s
        lo, hi = y0, y1
    else:
        s = min(1.0, _MM_ROOM_H / H, 1.0)
        step = (_MM_ROOM_W - 0.5) / s
        lo, hi = x0, x1
    ax = 1 if vertical else 0
    # where the boxes and words are along the cut axis: a cut goes only through a gap between them
    spans = []
    for _z, _i, kind, a in cv.items:
        if kind == 'shape' and a[0] not in ('frame', 'rect') or kind == 'shape' and _z > 0:
            c, size = (a[2], a[4]) if vertical else (a[1], a[3])
            spans.append((c - size / 2, c + size / 2))
        elif kind == 'text':
            c, size = (a[1], a[9]) if vertical else (a[0], a[8])
            spans.append((c - size / 2 - 0.05, c + size / 2 + 0.05))
    spans.sort()
    gaps = []
    end = lo
    for a, b in spans:
        if a > end + 0.2:
            gaps.append((end + a) / 2)
        end = max(end, b)
    cuts = []
    start = lo
    while hi - start > step:
        ok = [g for g in gaps if start + step * 0.3 < g <= start + step]
        g = max(ok) if ok else min([g for g in gaps if g > start + 0.5] or [None], key=lambda v: v if v is not None else 1e9)
        if g is None or g >= hi:
            break
        cuts.append(g)
        start = g
    if not cuts:
        return [cv], vertical
    bands = list(zip([lo - 1] + cuts, cuts + [hi + 1]))
    parts = [_MMCanvas() for _ in bands]

    def band_of(v):
        for k, (a, b) in enumerate(bands):
            if a <= v < b:
                return k
        return len(bands) - 1

    def clip(pts, a, b):
        """the pieces of a polyline inside a <= coordinate < b"""
        pieces, cur = [], []
        for p, q in zip(pts, pts[1:]):
            u, v = p[ax], q[ax]
            t0, t1 = 0.0, 1.0
            if u != v:
                ta, tb = (a - u) / (v - u), (b - u) / (v - u)
                t0, t1 = max(0.0, min(ta, tb)), min(1.0, max(ta, tb))
            elif not (a <= u < b):
                t0, t1 = 1.0, 0.0
            if t0 >= t1:
                if cur:
                    pieces.append(cur)
                    cur = []
                continue
            P0 = (p[0] + (q[0] - p[0]) * t0, p[1] + (q[1] - p[1]) * t0)
            P1 = (p[0] + (q[0] - p[0]) * t1, p[1] + (q[1] - p[1]) * t1)
            if not cur:
                cur = [P0]
            cur.append(P1)
            if t1 < 1.0:
                pieces.append(cur)
                cur = []
        if cur:
            pieces.append(cur)
        return pieces
    for z, i, kind, a in cv.items:
        if kind in ('line', 'curve'):
            pts = list(a[0])
            if kind == 'curve':
                p0, p1, p2, p3 = pts
                pts = [tuple((1 - t) ** 3 * p0[k] + 3 * (1 - t) ** 2 * t * p1[k] + 3 * (1 - t) * t * t * p2[k]
                             + t ** 3 * p3[k] for k in (0, 1)) for t in [j / 20 for j in range(21)]]
            for k, (bl, bh) in enumerate(bands):
                for piece in clip(pts, bl, bh):
                    if len(piece) < 2:
                        continue
                    head = a[1] if abs(piece[-1][0] - pts[-1][0]) + abs(piece[-1][1] - pts[-1][1]) < 1e-6 else None
                    tail = a[2] if abs(piece[0][0] - pts[0][0]) + abs(piece[0][1] - pts[0][1]) < 1e-6 else None
                    parts[k].items.append((z, len(parts[k].items), 'line', (piece, head, tail) + tuple(a[3:])))
        elif kind == 'shape' and a[0] == 'frame':
            fx0, fy0, fx1, fy1 = a[1] - a[3] / 2, a[2] - a[4] / 2, a[1] + a[3] / 2, a[2] + a[4] / 2
            for k, (bl, bh) in enumerate(bands):
                if vertical:
                    c0, c1 = max(fy0, bl), min(fy1, bh)
                    if c1 > c0:
                        parts[k].items.append((z, i, 'shape', ('frame', a[1], (c0 + c1) / 2, a[3], c1 - c0) + tuple(a[5:])))
                else:
                    c0, c1 = max(fx0, bl), min(fx1, bh)
                    if c1 > c0:
                        parts[k].items.append((z, i, 'shape', ('frame', (c0 + c1) / 2, a[2], c1 - c0, a[4]) + tuple(a[5:])))
        else:
            c = a[1] if kind == 'text' and vertical else a[0] if kind == 'text' else a[2] if vertical else a[1]
            parts[band_of(c)].items.append((z, i, kind, a))
    parts = [p for p in parts if p.items]
    n = len(parts)
    for k, part in enumerate(parts):                 # where it goes on
        px0, py0, px1, py1 = part.bbox()
        if k + 1 < n:
            part.text((px0 + px1) / 2, py1 + 0.35, ['on to part %d' % (k + 2)], 8, colour='rgb 0.40 0.43 0.50')
        part.text((px0 + px1) / 2, py0 - 0.35, ['part %d of %d' % (k + 1, n)], 8, colour='rgb 0.40 0.43 0.50')
    if vertical:                                     # the same height, so that side by side their tops line up
        tall = max(p.bbox()[3] - p.bbox()[1] for p in parts)
        for part in parts:
            px0, py0, px1, py1 = part.bbox()
            if tall - (py1 - py0) > 0.01:
                part.text((px0 + px1) / 2, py0 + tall - 0.05, [' '], 2)
    return parts, vertical


_mermaid_floats = False


def _block_to_lout(block: Block) -> str:
    global _needs_svgmacros, _has_mermaid
    match block.type:
        case BlockType.PARAGRAPH:
            return f'@PP\n{convert_inline(block.content)}'
        case BlockType.HEADING:
            level = min(block.level, 6)
            # @OneRow: a heading of two lines is never split by a page break; ragged and unhyphenated: hyphenation
            # left a long heading's first line overfull, its spaces squeezed to nothing ("RequirementsTraceability")
            return (f'{_HEADING_GAP[level]}\n@Display {_HEADING_FONTS[level]} '
                    f'{{ @OneRow {{ {{ ragged nohyphen }} @Break {{ {_heading_inline(block.content)} }} }} }}')
        case BlockType.CODE_BLOCK:
            # In HTML mode, route language-tagged code blocks through
            # @SVG so the actual <pre><code class="language-X"> reaches
            # the browser and highlight.js can colour it. Untagged blocks
            # (or PDF/PS mode) still use Lout's @Verbatim layout so the
            # block appears as monospaced text in the printed page.
            lang = (block.language or '').strip().lower()
            if (
                _output_format == 'html'
                and _highlight_enabled
                and lang
                and lang not in ('lout', 'abc', 'svg', 'math', 'latex')
            ):
                _highlight_langs.add(lang)
                _needs_svgmacros = True
                # Each line is one SVG <text>/foreignObject row -- we
                # encode the entire <pre> as one opaque string.
                inner = (
                    f'<foreignObject width="100%" height="100%" '
                    f'class="mdlout-code-fo">'
                    f'<pre class="mdlout-code" '
                    f'xmlns="http://www.w3.org/1999/xhtml">'
                    f'<code class="language-{_html_escape(lang)}">'
                    f'{_html_escape(block.content)}'
                    f'</code></pre></foreignObject>'
                )
                return f'@LP\n@SVG {{ "{_lout_string_encode(inner)}" }}'
            tag = f'# language: {block.language}\n' if block.language else ''
            return f'{tag}@LP\n@IndentedDisplay @F @Verbatim @Begin\n{block.content}\n@End @Verbatim'
        case BlockType.LOUT_RAW:
            return block.content
        case BlockType.BULLET_LIST:
            return _list_to_lout(block, '@BulletList')
        case BlockType.NUMBERED_LIST:
            return _list_to_lout(block, '@NumberedList')
        case BlockType.BLOCKQUOTE:
            inner = parse_markdown(block.content)
            inner_lout = '\n'.join(l for b in inner if (l := _block_to_lout(b)))
            return f'@LP\n@QuotedDisplay @I {{\n{inner_lout or convert_inline(block.content)}\n}}'
        case BlockType.HORIZONTAL_RULE:
            return '@DP\n@FullWidthRule\n@DP'
        case BlockType.TABLE:
            return _table_to_lout(block)
        case BlockType.DEFINITION_LIST:
            parts = ['@LP', '@TaggedList']
            for term, defn in block.children:
                parts.append(f'@TagItem {{ @B {{ {convert_inline(term)} }} }} {{ {convert_inline(defn)} }}')
            parts.append('@EndList')
            return '\n'.join(parts)
        case BlockType.TASK_LIST:
            parts = ['@LP', '@BulletList']
            for item in block.children:
                check = '@B { "[" "x" "]" }' if item.checked else '"[" " " "]"'
                parts.append(f'@ListItem {{ {check} {convert_inline(item.content)} }}')
            parts.append('@EndList')
            return '\n'.join(parts)
        case BlockType.FOOTNOTE_DEF:
            return f'# footnote [{block.meta.get("id", "")}]: {lout_escape(block.content)}'
        case BlockType.MATH_BLOCK:
            _needs_svgmacros = True
            # Pass LaTeX body opaquely through @Math as one Lout string.
            # Normalise newlines: Lout's PS back end emits a
            # "character \012 replaced by space" warning when literal LFs
            # reach @Math (it tries to render them as glyphs). Rules:
            #   * blank line  ->  ' \\ '    (LaTeX line break -- preserves
            #                                visual paragraph separation
            #                                authors typed in the source)
            #   * single LF   ->  ' '        (just whitespace)
            # KaTeX accepts both forms; the warning disappears in PS mode.
            raw = block.content.strip()
            # Split on blank lines first so we can put \\ between groups.
            groups = re.split(r'\n[ \t]*\n', raw)
            joined = []
            for g in groups:
                joined.append(re.sub(r'[\s\t\n]+', ' ', g).strip())
            body = ' \\\\ '.join(p for p in joined if p)
            return f'@LP\n@CentredDisplay @DMath {{ "{_lout_string_encode(body)}" }}'
        case BlockType.ABC:
            _needs_svgmacros = True
            # svgmacros wraps the body in <div data-abc="@Body">.  If the
            # ABC source contains `"`, `<`, `>`, or `&` the surrounding HTML
            # attribute (or, for @Mermaid below, the element text) gets
            # mangled by the browser parser before abcjs/mermaid sees it.
            # HTML-encode first; both engines DOM-decode the textContent /
            # attribute back to the original characters at render time, so
            # the original notation reaches the engine intact.
            return (
                f'@LP\n@ABC {{ '
                f'"{_lout_string_encode(_html_escape(block.content))}" }}'
            )
        case BlockType.MERMAID_BLOCK:
            if _output_format != 'html':
                # the PDF: the diagram drawn by Lout (no browser draws mermaid here); a kind not drawn is named
                drawn = _mermaid_to_lout(block.content)
                if drawn:
                    return '@LP\n' + drawn
                kind = _mm_kind(block.content) or 'mermaid'
                return ('@LP\n@CentredDisplay @Box margin { 0.3c } { @I { This %s diagram is drawn on the web page '
                        'of this document (the HTML version); the PDF cannot draw this kind of diagram. } }'
                        % lout_escape(kind))
            _needs_svgmacros = True
            _has_mermaid = True
            return (
                f'@LP\n@Mermaid {{ '
                f'"{_lout_string_encode(_html_escape(block.content))}" }}'
            )
        case BlockType.SVG_RAW:
            _needs_svgmacros = True
            return f'@LP\n@SVG {{ "{_lout_string_encode(block.content)}" }}'
        case BlockType.TOC:
            # PDF/PS: Lout's native TOC is emitted automatically by the
            # report/book preamble when `contents: Yes` is in YAML
            # frontmatter -- there's no per-position macro for it. We
            # leave a comment marker so the inline [TOC] position
            # roughly survives in the Lout source for debugging.
            # HTML mode handles the visible TOC via _build_html_toc.
            return '# [Table of Contents placeholder]'
        case BlockType.PAGE_BREAK:
            return '@NP'
        case BlockType.ADMONITION:
            title = block.meta.get('title', 'Note')
            return f'@LP\n@Box margin {{ 0.4c }} {{\n@B {{ {lout_escape(title)} }}\n@LP\n{convert_inline(block.content)}\n}}'
        case _:
            return ''


def _list_to_lout(block: Block, cmd: str) -> str:
    parts = ['@LP', cmd]
    for item in block.children:
        parts.append(f'@ListItem {{ {convert_inline(item.content)} }}')
    parts.append('@EndList')
    return '\n'.join(parts)


# ---------------------------------------------------------------------------
# Table column widths
# ---------------------------------------------------------------------------
# Left to itself, @Tbl gives the wide columns of a many-column table a common width, so a column of short numbers
# gets as much room as a column of sentences, words are hyphenated every few letters, and a word wider than its column
# is squeezed sideways until it prints over its neighbour. mdlout measures each column with the font's metrics (as a
# browser's automatic table layout does): a table that fits is left alone; one that does not gets widths between each
# column's longest word and its longest line, a smaller font when even the longest words do not fit, and ragged lines.

_table_ctx: dict = {}            # text width and font of the document being converted; set by generate_lout
_afm_cache: dict = {}


def _lout_font_dirs() -> list[Path]:
    here = Path(__file__).resolve().parent
    dirs = [here / 'lout' / 'font', Path.home() / '.local' / 'lib' / 'lout' / 'font']
    for g in ('/usr/local/share/lout*/lib/font', '/usr/local/lib/lout/font', '/usr/share/lout/font'):
        dirs += [Path(x) for x in sorted(__import__('glob').glob(g))]
    return [d for d in dirs if d.is_dir()]


def _afm_widths(family: str, face: str) -> dict | None:
    """Advance widths (1/1000 em, by character) of a Lout font, read from its metrics file; None if not found."""
    key = (family, face)
    if key in _afm_cache:
        return _afm_cache[key]
    widths = None
    for d in _lout_font_dirs():
        defs = d.parent / 'data' / 'fontdefs.ld'
        metrics = None
        if defs.is_file():
            txt = defs.read_text(errors='replace')
            m = re.search(r'@Family\s*\{\s*' + re.escape(family) + r'\s*\}\s*@Face\s*\{\s*' + re.escape(face)
                          + r'\s*\}.*?@Metrics\s*\{\s*(\S+)\s*\}', txt, re.S)
            metrics = m.group(1) if m else None
        metrics = metrics or {('Times', 'Base'): 'Ti-Rm', ('Times', 'Bold'): 'Ti-Bd', ('Helvetica', 'Base'): 'He-Rm',
                              ('Helvetica', 'Bold'): 'He-Bd', ('Courier', 'Base'): 'Co-Rm'}.get(key)
        f = d / metrics if metrics else None
        if f and f.is_file():
            widths = {}
            for line in f.read_text(errors='replace').splitlines():
                m = re.match(r'C\s+(\d+)\s*;\s*WX\s+(\d+)', line)
                if m and int(m.group(1)) >= 0:
                    widths[chr(int(m.group(1)))] = int(m.group(2))
            break
    _afm_cache[key] = widths
    return widths


def _text_pt(text: str, widths: dict | None, size: float) -> float:
    if not widths:
        return len(text) * 0.5 * size
    default = widths.get('n', 500)
    return sum(widths.get(ch, default) for ch in text) * size / 1000.0


def _cell_runs(md: str) -> list[tuple[str, bool]]:
    """A cell's text as (run, is_code) pieces: Markdown marks and link targets removed."""
    md = re.sub(r'!?\[([^\]]*)\]\([^)]*\)', r'\1', md)
    runs = []
    for i, piece in enumerate(re.split(r'`+', md)):
        if i % 2:
            runs.append((piece, True))
        else:
            runs.append((re.sub(r'\\(.)', r'\1', re.sub(r'(\*\*|__|\*|(?<!\w)_|_(?!\w)|<br\s*/?>)', ' ', piece)), False))
    return runs


def _length_pt(v: str, size: float) -> float | None:
    m = re.match(r'^\s*([\d.]+)\s*([cipmfv])\s*$', str(v))
    if not m:
        return None
    n, u = float(m.group(1)), m.group(2)
    return n * {'c': 28.3465, 'i': 72.0, 'p': 1.0, 'm': 12.0, 'f': size, 'v': size * 1.2}[u]


def _set_table_ctx(fm: dict) -> None:
    font = str(fm.get('font') or 'Times Base 12p').split()
    size = 12.0
    if font and re.match(r'^[\d.]+p$', font[-1]):
        size = float(font[-1][:-1]); font = font[:-1]
    family = font[0] if font else 'Times'
    face = font[1] if len(font) > 1 else 'Base'
    pw, ph = _page_size_pt(str(fm.get('page') or 'A4'), str(fm.get('orientation') or ''))
    if fm.get('page-width'):
        pw = _length_pt(fm['page-width'], size) or pw
    left = _length_pt(fm.get('left-margin', '2.5c'), size) or 70.87
    right = _length_pt(fm.get('right-margin', '2.5c'), size) or 70.87
    width = pw - left - right
    try:
        cols = int(str(fm.get('columns') or 1))
    except ValueError:
        cols = 1
    if cols > 1:
        gap = _length_pt(fm.get('column-gap', '1c'), size) or 28.35
        width = (width - gap * (cols - 1)) / cols
    _table_ctx.clear()
    top = _length_pt(fm.get('top-margin', '2.5c'), size) or 70.87
    foot = _length_pt(fm.get('foot-margin', '2.5c'), size) or 70.87
    _table_ctx.update(width=width, size=size, family=family, face=face, height=ph - top - foot - 4 * size)


def _table_widths(rows: list[list[str]], num_cols: int, has_header: bool):
    """(widths in points, font size change in points, ragged, cell margin) for a table, or None to leave it to Lout."""
    if not _table_ctx or str(_table_ctx.get('family')) not in ('Times', 'Helvetica', 'Palatino', 'Schoolbook',
                                                               'Bookman', 'Courier', 'Avantgarde', 'Optima'):
        return None
    # math and pictures are not measured here: such a table is left to Lout
    if any(re.search(r'(?<![\$\\])\$(?![\$\s])[^\$\n]*?[^\$\s\\]\$(?![\$\d])|\\\(|!\[|\$\$', c)
           for row in rows for c in row):
        return None
    fam, size0 = _table_ctx['family'], _table_ctx['size']
    # the rules between and around the columns, and room to spare: a table that fills the line to the last point can
    # come out of Lout with every column after the first pushed off the page
    avail = _table_ctx['width'] - (num_cols + 1) * 0.05 * size0 - 6.0
    base, bold, code = _afm_widths(fam, _table_ctx['face']), _afm_widths(fam, 'Bold'), _afm_widths('Courier', 'Base')

    def measure(size, margin):
        lo, hi = [0.0] * num_cols, [0.0] * num_cols
        for ri, row in enumerate(rows):
            for ci in range(num_cols):
                cell = row[ci] if ci < len(row) else ''
                w = bold if has_header and ri == 0 else base
                line, longest = 0.0, 0.0
                for run, is_code in _cell_runs(cell):
                    fw = code if is_code else w
                    line += _text_pt(run, fw, size)
                    for word in (run.split() if not is_code else run.split(' ')):
                        longest = max(longest, _text_pt(word, fw, size))
                lo[ci], hi[ci] = max(lo[ci], longest), max(hi[ci], line)
        return [x + margin for x in lo], [x + margin for x in hi]

    normal = 1.2 * size0 + 0.05 * size0 + 3.0      # 0.6f each side (of the document's font), the rule, slack
    narrow = 2 * 2.0 + 0.05 * size0 + 3.0          # 2p each side, for a table of many columns
    lo, hi = measure(size0, normal)
    if sum(hi) <= avail:
        return hi, 0, True, None        # every cell on one line: the natural widths, given so the pieces line up
    smallest = max(1, int(size0 * 0.25))
    tiniest = max(smallest, round(size0 * 0.42))   # a matrix of many narrow columns may go down to 58% of the body size
    tries = [(d, normal, None) for d in range(0, smallest + 1)] + [(d, narrow, '2p') for d in range(smallest, tiniest + 1)]
    for delta, margin, mopt in tries:
        lo, hi = measure(size0 - delta, margin)
        if sum(lo) <= avail:
            spare, give = avail - sum(lo), [h - l for h, l in zip(hi, lo)]
            tot = sum(give) or 1.0
            return [l + spare * g / tot for l, g in zip(lo, give)], delta, True, mopt
    # even the longest words do not fit: each column keeps its margin, and the text room left is shared in proportion
    # to the longest words (Lout hyphenates the rest)
    room = avail - narrow * num_cols
    text = [l - narrow for l in lo]
    tot = sum(text) or 1.0
    return [narrow + max(room, 0) * t / tot for t in text], tiniest, False, '2p'


def _table_height_pt(rows: list[list[str]], num_cols: int, widths: list[float], size: float, margin: float) -> float:
    """A generous estimate of a table's height in the given column widths: lines per cell from the text's length."""
    base = _afm_widths(_table_ctx.get('family', 'Times'), _table_ctx.get('face', 'Base'))
    total = 0.0
    for row in rows:
        lines = 1
        for ci in range(num_cols):
            cell = row[ci] if ci < len(row) else ''
            text = ''.join(r for r, _ in _cell_runs(cell))
            room = max(widths[ci] - margin, 1.0)
            lines = max(lines, int(_text_pt(text, base, size) * 1.25 / room) + 1)
        total += lines * size * 1.25 + 0.6 * _table_ctx['size'] + 1.0
    return total


_CELL_STRUT = '{ @VStrut above { 0.45v } below { 0.45v } {} }'
_IN_TABLE_CELL = [False]     # convert_inline is converting a table cell's text
_TABLE_LINKS: list = []      # the addresses of the links in the table being converted, in order


def _table_to_lout(block: Block) -> str:
    _TABLE_LINKS.clear()
    out = _table_to_lout_body(block)
    if out and _TABLE_LINKS:
        notes = ' @LLP\n'.join(f'[{k}]~~{{ @F {{ {_breakable_url(lout_escape(u))} }} }}' for k, u in enumerate(_TABLE_LINKS, 1))
        out += f'\n@DP\n{{ -1p }} @Font {{ {{ ragged nohyphen }} @Break {{ {notes} }} }}'
    _TABLE_LINKS.clear()
    return out


def _table_to_lout_body(block: Block) -> str:
    if not block.rows:
        return ''
    num_cols = max(len(row) for row in block.rows)
    has_header = block.meta.get('has_header', False)
    label = block.meta.get('label')
    # Per-column alignment from the pipe-table separator row
    # (:---/:---:/---:). Missing entries default to left.
    aligns = block.meta.get('aligns', []) or []
    cols = [chr(ord('A') + i) for i in range(min(num_cols, 26))]
    fit = _table_widths(block.rows, num_cols, has_header) if num_cols <= 26 else None
    fmt_parts = []
    for idx, c in enumerate(cols[:num_cols]):
        a = aligns[idx] if idx < len(aligns) else ''
        opts = ''
        if fit:
            widths, delta, ragged, mopt = fit
            opts = f' width {{ {widths[idx]:.1f}p }}' + (f' font {{ -{delta}p }}' if delta else '') \
                   + (f' marginhorizontal {{ {mopt} }}' if mopt else '') \
                   + (' break { ragged nohyphen 1.2fx }' if ragged else ' break { hyphen 1.2fx }')
        if a in ('right', 'ctr'):
            fmt_parts.append(f'@Cell{opts} indent {{ {a} }} {c}')   # options before the column's letter: after it they are printed
        else:
            # left is Lout's default -- omit the option to keep the
            # snippet small and the diff vs. pre-alignment output minimal.
            fmt_parts.append(f'@Cell{opts} {c}')
    fmt = ' | '.join(fmt_parts)

    def row_lout(ri, row):
        padded = row + [''] * (num_cols - len(row))
        bold = has_header and ri == 0
        cells = []
        for ci in range(num_cols):
            _IN_TABLE_CELL[0] = True
            try:
                val = convert_inline(padded[ci])
            finally:
                _IN_TABLE_CELL[0] = False
            if ' @LLP\n' in val:
                # a cell's lines (<br>, list items): a cell is no galley, so after a line that wraps the next would be
                # set close under it (mark-to-mark from the wrapped line's first row); a strut at each line's end and
                # start keeps the line spacing
                val = val.replace(' @LLP\n', f' &0iu {_CELL_STRUT} @LLP\n{_CELL_STRUT} &0iu ')
            if bold:
                val = f'@B {{ {val} }}'
            cells.append(f'{cols[ci]} {{ {val} }}')
        return f'@Rowa {" ".join(cells)}'

    head = ['@Tbl', f'  rule {{ yes }}', f'  aformat {{ {fmt} }}', '{']
    if not fit:
        parts = ['@LP', '@DP'] + head + [row_lout(ri, row) for ri, row in enumerate(block.rows)] + ['}']
    else:
        # A table that moves whole to the next page (its first row does not fit at the foot of this one) can come out
        # of Lout with every column after the first pushed off the page, unless it is enclosed in @OneCol, which also
        # keeps it from breaking across pages. So the table is set as a stack of short pieces, each in @OneCol, in the
        # same widths and touching: it reads as one table, and the page may break between pieces.
        widths, delta, _, mopt = fit
        margin = (4.0 if mopt else 1.2 * _table_ctx['size']) + 1.0
        size = _table_ctx['size'] - delta
        limit = 0.25 * _table_ctx.get('height', 600)
        pieces, cur, h = [], [], 0.0
        for ri, row in enumerate(block.rows):
            rh = _table_height_pt([row], num_cols, widths, size, margin)
            # the heading row stays with the first row under it
            if cur and h + rh > limit and not (has_header and len(cur) == 1 and cur[0][0] == 0):
                pieces.append(cur); cur, h = [], 0.0
            cur.append((ri, row)); h += rh
        if cur:
            pieces.append(cur)
        parts = ['@LP', '@DP']
        for pi, piece in enumerate(pieces):
            if pi:
                parts.append('//')
            parts += ['@OneCol {'] + head + [row_lout(ri, row) for ri, row in piece] + ['}', '}']
    if label:
        num = _tab_labels.get(label, '?')
        parts.append(f'@CentredDisplay @B {{ Table {num}. }}')
    return '\n'.join(parts)


# ---------------------------------------------------------------------------
# Lout / ps2pdf runner
# ---------------------------------------------------------------------------

# Lout reads its input as bytes in the font's encoding vector (maps/LtLatin1.LCM): Adobe Latin-1, with the
# typographic marks Latin-1 lacks at 128-143. A Markdown file is UTF-8, so its bytes cannot go to Lout as they are:
# "’" would print as three Latin-1 accents, or as a space (no glyph at 153). Each character is written as the
# byte that names the same glyph; the PostScript and SVG back ends both print that glyph.
_LOUT_GLYPH = {
    '\u2018': '`', '\u2019': "'", '\u02bc': "'", '\u201a': '\x80', '\u201e': '\x81', '\u2026': '\x82',
    '\u0152': '\x83', '\u0153': '\x84', '\u201c': '\x85', '\u201d': '\x86', '\ufb01': 'fi', '\ufb02': 'fl',
    '\u2013': '\x89', '\u2014': '\x8a', '\u2022': '\x8b', '\u2020': '\x8c', '\u2021': '\x8d', '\u0192': '\x8e',
    '\u2044': '\x8f', '\u0131': '\x90', '\u2010': '-', '\u2011': '-', '\u2012': '\x89', '\u2212': '-',
    '\u00a0': '\xa0', '\u2002': ' ', '\u2003': ' ', '\u2009': ' ', '\u200a': ' ', '\u202f': ' ', '\u200b': '',
    '\ufeff': '', '\u2032': "'", '\u2033': '\x86', '\u2122': '(TM)', '\u2192': '->', '\u2190': '<-', '\u2264': '<=',
    '\u2265': '>=', '\u2260': '!=', '\u2248': '~', '\u2713': 'x', '\u2714': 'x', '\u25cf': '\x8b', '\u25aa': '\x8b',
    '\u25e6': 'o', '\u2023': '\x8b', '\u2043': '-',
    # box drawing (a folder tree, a boxed note in a code block): the ASCII a terminal falls back to, one for one, so
    # the columns stay where they were
    '\u2500': '-', '\u2501': '-', '\u2502': '|', '\u2503': '|', '\u251c': '|', '\u2523': '|', '\u2514': '+',
    '\u2517': '+', '\u250c': '+', '\u2510': '+', '\u2518': '+', '\u2524': '|', '\u252c': '+', '\u2534': '+',
    '\u253c': '+', '\u2550': '=', '\u2551': '|', '\u2554': '+', '\u2557': '+', '\u255a': '+', '\u255d': '+',
    '\u2560': '|', '\u2563': '|', '\u2566': '+', '\u2569': '+', '\u256c': '+', '\u256d': '+', '\u256e': '+',
    '\u256f': '+', '\u2570': '+',
    '\u2610': '[ ]', '\u2611': '[x]', '\u2612': '[x]', '\u2717': 'x', '\u2718': 'x', '\u20ac': 'EUR',
    '\u21d2': '=>', '\u21d0': '<=', '\u2194': '<->', '\u21d4': '<=>', '\u2191': '^', '\u2193': 'v',
    '\u25b6': '>', '\u25ba': '>', '\u2605': '*', '\u2606': '*', '\u2264': '<=',
}


_LOUT_LINE_MAX = 1500   # Lout reads lines of at most 2047 bytes (MAX_LINE): longer ones are a fatal error


def _fold_long_lines(src: str) -> str:
    """Lines longer than Lout reads, cut at spaces outside quoted strings and before any comment: a line break is
    white space to Lout as a space is (a long table cell, a long paragraph, a long table row)."""
    if all(len(line) <= _LOUT_LINE_MAX for line in src.split('\n')):
        return src
    out = []
    verb = False
    for line in src.split('\n'):
        if '@Begin' in line and 'Verbatim' in line:
            verb = True
        if '@End' in line and 'Verbatim' in line:
            verb = False
        while not verb and len(line) > _LOUT_LINE_MAX:
            cut, q, k = -1, False, 0
            while k < len(line):
                c = line[k]
                if c == '"':
                    q = not q
                elif q and c == '\\':
                    k += 1
                elif not q and c == '#':
                    break
                elif not q and c == ' ' and k <= _LOUT_LINE_MAX:
                    cut = k
                elif k > _LOUT_LINE_MAX and cut > 0:
                    break
                k += 1
            if cut <= 0:
                break
            out.append(line[:cut])
            line = line[cut + 1:]
        out.append(line)
    return '\n'.join(out)


def _lout_nbsp(src: str) -> str:
    """A no-break space (U+00A0) has no glyph in Lout's fonts (Lout warns, and prints a space): Lout's own
    unbreakable space '~' where it is a symbol, and a plain space inside a quoted word, a comment or verbatim text
    (a space there is part of the word already)."""
    out, verb = [], False
    for line in src.split('\n'):
        if '@Begin' in line and 'Verbatim' in line:
            verb = True
        if '@End' in line and 'Verbatim' in line:
            verb = False
        if verb or '\xa0' not in line:
            out.append(line.replace('\xa0', ' '))
            continue
        buf, q, k = [], False, 0
        while k < len(line):
            c = line[k]
            if c == '"':
                q = not q
            elif q and c == '\\':
                buf.append(c)
                k += 1
                c = line[k] if k < len(line) else ''
            elif not q and c == '#':
                buf.append(line[k:].replace('\xa0', ' '))
                break
            elif c == '\xa0':
                c = ' ' if q else '~'
            buf.append(c)
            k += 1
        out.append(''.join(buf))
    return '\n'.join(out)


def _lout_bytes(src: str) -> bytes:
    """The Lout source as Lout reads it: Latin-1 bytes, each character outside Latin-1 replaced by the byte of the
    same glyph in Lout's encoding (_LOUT_GLYPH), and one with no glyph there by '?' (said on stderr, once each)."""
    src = _fold_long_lines(src)
    if '\xa0' in src:
        src = _lout_nbsp(src)
    out, missing = [], {}
    for ch in src:
        o = ord(ch)
        if o < 128 or 160 <= o < 256:
            out.append(ch)
        elif ch in _LOUT_GLYPH:
            out.append(_LOUT_GLYPH[ch])
        else:
            out.append('?')
            missing[ch] = missing.get(ch, 0) + 1
    if missing:
        print('  characters with no glyph in the Lout fonts, printed as "?": ' + ', '.join(
            'U+%04X x%d' % (ord(c), n) for c, n in sorted(missing.items())), file=sys.stderr)
    return ''.join(out).encode('latin-1')


def _find_lout_bin(explicit: str | None) -> str:
    """Locate the lout binary."""
    if explicit:
        return explicit
    # Check next to this script first (common layout: mdlout.py + lout/ dir)
    script_dir = Path(__file__).resolve().parent
    local_lout = script_dir / 'lout' / 'lout'
    if local_lout.is_file() and os.access(local_lout, os.X_OK):
        return str(local_lout)
    return shutil.which('lout') or 'lout'


def _find_lout_lib(lout_bin: str) -> list[str]:
    """Build -I/-H/-D/-C/-F flags if the lout binary lives inside a source tree."""
    lout_path = Path(lout_bin).resolve()
    lout_dir = lout_path.parent
    # Check if the standard library dirs exist next to the binary
    dirs = {
        '-I': 'include',
        '-H': 'hyph',
        '-D': 'data',
        '-C': 'maps',
        '-F': 'font',
    }
    flags: list[str] = []
    for flag, subdir in dirs.items():
        p = lout_dir / subdir
        if p.is_dir():
            flags.extend([flag, str(p)])
    return flags


def _read_lout_svg(path: str) -> str:
    """Lout's SVG output: UTF-8, except what it passes through as it came (a mermaid or raw block's text), which is
    in the Latin-1 bytes Lout was given: each byte that is not part of a UTF-8 character read as Latin-1."""
    import codecs
    try:
        codecs.lookup_error('mdlout-latin1')
    except LookupError:
        codecs.register_error('mdlout-latin1', lambda ex: (ex.object[ex.start:ex.end].decode('latin-1'), ex.end))
    return Path(path).read_bytes().decode('utf-8', errors='mdlout-latin1')


def _run_lout(lout_bin: str, lout_flags: list[str], lt_file: str, ps_file: str,
              env: dict | None = None) -> None:
    """Run lout up to 3 times to resolve cross-references.

    The optional `env` dict is merged onto the parent environment so
    callers can inject back-end-specific knobs (e.g. LOUT_SVG_FONT_FEATURES
    for the SVG GSUB consumer path) without touching the parent process's
    environment.
    """
    cmd = [lout_bin] + lout_flags + [lt_file, '-o', ps_file]
    if env is not None:
        child_env = os.environ.copy()
        child_env.update(env)
    else:
        child_env = None
    result = None
    for _ in range(3):
        result = subprocess.run(cmd, capture_output=True, text=True,
                                env=child_env)
        if result.stderr and 'unresolved cross reference' in result.stderr:
            continue
        break

    # Print non-cross-ref warnings (and not Lout's note that a mermaid drawing placed as a figure goes on to the
    # next page: that is what the figure is for)
    if result and result.stderr:
        shown = [line for line in result.stderr.splitlines()
                 if 'unresolved cross reference' not in line
                 and not (_mermaid_floats and 'will try elsewhere' in line)]
        for i, line in enumerate(shown):
            if line.startswith('lout file') and (i + 1 == len(shown) or shown[i + 1].startswith('lout file')):
                continue                              # a file's heading with nothing left under it
            print(line, file=sys.stderr)

    if result and result.returncode != 0:
        print(f'lout exited with code {result.returncode}', file=sys.stderr)
        sys.exit(result.returncode)


# ---------------------------------------------------------------------------
# HTML scaffold (SVG output + KaTeX + abcjs)
# ---------------------------------------------------------------------------

# Candidate filesystem locations for a locally-installed copy of KaTeX's
# stylesheet. We search these in order; the first match is inlined into the
# generated HTML (so the page renders offline). If none match, we fall
# back to the CDN <link> tag.
_KATEX_CSS_CANDIDATES = (
    '/usr/lib/node_modules/katex/dist/katex.min.css',
    '/usr/share/javascript/katex/katex.min.css',
    '/usr/share/nodejs/katex/dist/katex.min.css',
)

_KATEX_JS_CANDIDATES = (
    '/usr/lib/node_modules/katex/dist/katex.min.js',
    '/usr/share/javascript/katex/katex.min.js',
)

_KATEX_AUTORENDER_CANDIDATES = (
    '/usr/lib/node_modules/katex/dist/contrib/auto-render.min.js',
    '/usr/share/javascript/katex/contrib/auto-render.min.js',
)

_KATEX_CDN_BASE = 'https://cdn.jsdelivr.net/npm/katex@0.16.10/dist'

# abcjsharp lives in the user's fork at ~/projects/abcjsharp.
_ABCJS_DIST_CANDIDATES = (
    str(Path.home() / 'projects' / 'abcjsharp' / 'dist' / 'abcjs-basic-min.js'),
    '/usr/lib/node_modules/abcjs/dist/abcjs-basic-min.js',
)

_ABCJS_CDN = 'https://cdn.jsdelivr.net/npm/abcjs@6.4.4/dist/abcjs-basic-min.js'

# Mermaid.js -- flowchart / sequence / class diagram rendering.
# Mirrors the abcjs pattern: prefer a local copy if present, otherwise CDN.
# The CDN URL is overridable via the MDLOUT_MERMAID_URL env var so air-gapped
# builds (or pinning to a specific minor version) need no code change.
_MERMAID_DIST_CANDIDATES = (
    '/usr/lib/node_modules/mermaid/dist/mermaid.min.js',
    '/usr/share/javascript/mermaid/mermaid.min.js',
)
_MERMAID_CDN = os.environ.get(
    'MDLOUT_MERMAID_URL',
    'https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js',
)

# highlight.js -- syntax highlighting for fenced code blocks in HTML mode.
# The full common bundle ships ~30 languages and is small enough (~50 kB
# minified) that the CDN cost on the first view is negligible. We don't
# attempt to inline it (no canonical system path exists across distros);
# the spec explicitly allows CDN here.
_HLJS_VERSION = '11.9.0'
_HLJS_CDN_JS = (
    f'https://cdnjs.cloudflare.com/ajax/libs/highlight.js/'
    f'{_HLJS_VERSION}/highlight.min.js'
)
_HLJS_CDN_CSS = (
    f'https://cdnjs.cloudflare.com/ajax/libs/highlight.js/'
    f'{_HLJS_VERSION}/styles/github.min.css'
)
# Local-inline fallback locations (uncommon but supported for offline builds).
_HLJS_JS_CANDIDATES = (
    '/usr/lib/node_modules/highlight.js/lib/highlight.min.js',
    '/usr/share/javascript/highlight.js/highlight.min.js',
)
_HLJS_CSS_CANDIDATES = (
    '/usr/share/javascript/highlight.js/styles/github.min.css',
    '/usr/lib/node_modules/highlight.js/styles/github.min.css',
)


# ---------------------------------------------------------------------------
# Font embedding (PS/SVG metric alignment)
# ---------------------------------------------------------------------------
#
# Lout's PostScript back-end references the 14 Adobe base fonts (Times,
# Helvetica, Courier and their bold/italic variants) using Adobe AFM metrics
# from lout/font/.  Ghostscript ships matching outlines (URW++ Nimbus) so the
# rendered PS pages use those metrics.  Lout's SVG back-end (z53.c) emits
# `font-family="Times"` / `Helvetica` / `Courier` with `font-weight="bold"`
# and `font-style="italic"` attributes — but browsers and librsvg map those
# generic names to whatever system "Times" the OS exposes (Liberation /
# DejaVu / etc.), whose metrics differ slightly from Adobe's.  Cumulative
# drift across a page = misaligned text wraps even though Lout itself
# already broke the lines identically (z37 is the shared font service for
# both back-ends, so positions are byte-identical).
#
# Fix: embed URW++ Nimbus (which Ghostscript itself uses to render the
# Adobe base 14) as @font-face web fonts in the HTML wrapper, mapped to the
# family names the SVG actually references.  Nimbus Roman / Sans / MonoPS
# are open-source equivalents of Adobe Times / Helvetica / Courier with
# nearly identical metrics.
#
# Each entry: (css_family, css_style, css_weight, font_path_candidates).
# Order within each candidate tuple is preferred-first.

_FONT_EMBED_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # ---- Times / Nimbus Roman --------------------------------------------
    ('Times', 'normal', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Regular.otf',
    )),
    ('Times', 'normal', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Bold.otf',
    )),
    ('Times', 'italic', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Italic.otf',
    )),
    ('Times', 'italic', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-BoldItalic.otf',
    )),
    # ---- Helvetica / Nimbus Sans -----------------------------------------
    ('Helvetica', 'normal', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Regular.otf',
    )),
    ('Helvetica', 'normal', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Bold.otf',
    )),
    ('Helvetica', 'italic', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Italic.otf',
    )),
    ('Helvetica', 'italic', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-BoldItalic.otf',
    )),
    # ---- Courier / Nimbus Mono PS ----------------------------------------
    ('Courier', 'normal', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Regular.otf',
    )),
    ('Courier', 'normal', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Bold.otf',
    )),
    ('Courier', 'italic', 'normal', (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Italic.otf',
    )),
    ('Courier', 'italic', 'bold', (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-BoldItalic.otf',
    )),
)


# Regex matching <text>/<tspan> elements in Lout's SVG output and capturing
# their font-family attribute (if any) and inner text.  Lout never nests
# <tspan> with a different family, and never sets font-family on a
# container <g>, so a flat scan is sufficient.  font-weight / font-style
# capture (extracted from the rest of the attrs blob via _ATTR_RE) tells
# us which of the four faces inside a family the run actually uses, but
# from a *subsetting* standpoint we union the codepoints across all four
# faces of a family since users routinely mix weights mid-document and
# the marginal saving from per-face cmap differentiation is small.
_SUBSET_TEXT_RE = re.compile(
    r'<(?:text|tspan)\b([^>]*)>([^<]*)</(?:text|tspan)>',
    re.DOTALL,
)
_SUBSET_FAMILY_RE = re.compile(r'font-family="([^"]*)"')

# Module-level latch: emit the "fontTools not installed" warning at most
# once per process even when --subset-fonts is requested across many
# faces in a single build, or across many builds in --watch / --serve.
_SUBSET_FONTS_WARNED = False


def _subset_fonts(
    svg_text: str,
    fonts_dict: dict[str, bytes],
) -> dict[str, bytes]:
    """Return a dict of {fontname: subsetted_font_bytes}, keeping only
    codepoints actually used in the SVG.

    `fonts_dict` is keyed by the css family name Lout writes into <text>
    (one of "Times", "Helvetica", "Courier" today).  All faces sharing a
    family receive the same codepoint set -- a slight over-keep that
    avoids splitting weight/style buckets across a hot scan, but is still
    typically 90%+ smaller than the full Nimbus base-35 CFF tables.

    If fontTools is unavailable, a warning is emitted to stderr and the
    input dict is returned unchanged so the caller's fallback (full font
    inline) still works.
    """
    try:
        from fontTools.subset import Subsetter, Options
        from fontTools.ttLib import TTFont
    except ImportError:
        global _SUBSET_FONTS_WARNED
        if not _SUBSET_FONTS_WARNED:
            print(
                'mdlout: --subset-fonts requested but fontTools is not '
                'installed; inlining full fonts. '
                'Install with: pip install --user fonttools',
                file=sys.stderr,
            )
            _SUBSET_FONTS_WARNED = True
        return fonts_dict

    # Codepoints in literal Lout-emitted text & XML entity references.
    # We also union in ASCII printable so glyphs used by KaTeX/abcjs at
    # runtime (rendered client-side after page load) keep working when
    # those engines render into the inherited body font-family.  That's
    # a low cost (~95 cps) versus the savings.
    cps_per_family: dict[str, set[int]] = {}
    default_family = 'Times'
    ascii_baseline = set(range(0x20, 0x7F))
    for fam in fonts_dict:
        cps_per_family[fam] = set(ascii_baseline)

    for attrs, body in _SUBSET_TEXT_RE.findall(svg_text):
        m = _SUBSET_FAMILY_RE.search(attrs)
        family = m.group(1) if m else default_family
        if family not in cps_per_family:
            # Skip families we don't have a font for (e.g. Symbol).
            continue
        if not body:
            continue
        # Reverse Lout's five named-entity escapes first.
        body = (body.replace('&lt;', '<')
                    .replace('&gt;', '>')
                    .replace('&quot;', '"')
                    .replace('&apos;', "'")
                    .replace('&amp;', '&'))
        # Numeric character references: &#NNN; / &#xNN;
        def _decode_numref(m: re.Match) -> str:
            try:
                if m.group(1):
                    return chr(int(m.group(1), 16))
                return chr(int(m.group(2)))
            except (ValueError, OverflowError):
                return ''
        body = re.sub(r'&#x([0-9A-Fa-f]+);|&#([0-9]+);', _decode_numref, body)
        cps_per_family[family].update(ord(c) for c in body)

    out: dict[str, bytes] = {}
    for fam, raw in fonts_dict.items():
        cps = cps_per_family.get(fam) or ascii_baseline
        try:
            import io
            font = TTFont(io.BytesIO(raw))
            # Conservative options: drop hinting, layout tables we don't
            # need; keep notdef glyph; ignore missing unicodes so the
            # subset succeeds even if a codepoint isn't in the cmap.
            opts = Options()
            opts.ignore_missing_unicodes = True
            opts.ignore_missing_glyphs = True
            opts.drop_tables += ['DSIG']
            opts.notdef_outline = True
            opts.recommended_glyphs = True
            opts.name_IDs = ['*']
            sub = Subsetter(options=opts)
            sub.populate(unicodes=sorted(cps))
            sub.subset(font)
            buf = io.BytesIO()
            font.save(buf)
            out[fam] = buf.getvalue()
        except Exception as e:
            print(
                f'mdlout: subset of {fam!r} failed ({e}); inlining full font',
                file=sys.stderr,
            )
            out[fam] = raw
    return out


def _build_font_face_css(
    svg_for_subset: str | None = None,
) -> tuple[str, list[str], dict[str, int]]:
    """Build @font-face CSS embedding Nimbus fonts as base64 data URLs.

    Returns (css, used_paths, stats).  If no source files are available
    the CSS is empty and used_paths is [].  Each face is mapped to the
    Adobe family name Lout's SVG back-end references ("Times" /
    "Helvetica" / "Courier"), so an SVG `<text font-family="Times"
    font-weight="bold">` resolves to the embedded Nimbus Roman Bold
    outlines (Ghostscript's own metric source for the Adobe base 14).

    If `svg_for_subset` is non-None, each face is first reduced via
    `_subset_fonts` to the codepoints actually used in that SVG -- a
    typical 70-95% size reduction.  Falls back to full-font inline if
    fontTools is unavailable.
    """
    import base64

    # First pass: load raw bytes for every present face.  We keep the
    # path string around as a stable dict key (face files are unique by
    # path, whereas (family, style, weight) collisions are possible if
    # the spec gains synthetic faces later).
    raw_per_face: list[tuple[str, str, str, str, bytes]] = []  # (family, style, weight, path, bytes)
    for family, style, weight, candidates in _FONT_EMBED_SPECS:
        path = next((p for p in candidates if os.path.isfile(p)), None)
        if path is None:
            continue
        try:
            with open(path, 'rb') as f:
                raw = f.read()
        except OSError:
            continue
        raw_per_face.append((family, style, weight, path, raw))

    stats: dict[str, int] = {'bytes_before': 0, 'bytes_after': 0, 'faces': 0}

    # Optional subset stage.  `_subset_fonts` takes a family-keyed
    # {fontname: bytes} dict and returns the same shape with each face's
    # glyph table reduced to the SVG's actual codepoint set.  We call it
    # once per face -- a single-entry dict each time -- so the function
    # processes each face's table individually while reusing the
    # codepoint-extraction work (the SVG scan is family-scoped and
    # identical across all faces in that family).
    if svg_for_subset is not None and raw_per_face:
        new_raw_per_face: list[tuple[str, str, str, str, bytes]] = []
        for family, style, weight, path, raw in raw_per_face:
            stats['bytes_before'] += len(raw)
            sub_out = _subset_fonts(svg_for_subset, {family: raw})
            new_raw = sub_out.get(family, raw)
            stats['bytes_after'] += len(new_raw)
            stats['faces'] += 1
            new_raw_per_face.append((family, style, weight, path, new_raw))
        raw_per_face = new_raw_per_face

    pieces: list[str] = []
    used: list[str] = []
    for family, style, weight, path, raw in raw_per_face:
        fmt = 'opentype' if path.endswith('.otf') else 'truetype'
        b64 = base64.b64encode(raw).decode('ascii')
        pieces.append(
            "@font-face{"
            f"font-family:'{family}';"
            f"font-style:{style};"
            f"font-weight:{weight};"
            "font-display:block;"
            f"src:url(data:font/{fmt};base64,{b64}) format('{fmt}');"
            "}"
        )
        used.append(path)
    return ''.join(pieces), used, stats


# ---------------------------------------------------------------------------
# Text -> outline paths (closing the last text-rasteriser gap)
# ---------------------------------------------------------------------------
#
# Even with URW++ Nimbus embedded as @font-face, Chrome (Skia) and
# rsvg-convert (Cairo) still rasterise <text> through their own pipelines,
# which paint glyphs slightly differently from Ghostscript when laying out
# the matching PostScript file.  The remaining drift is ~10-20% per page on
# the User's Guide.
#
# To eliminate the text rasteriser entirely we replace every Lout-emitted
# <text> element with vector <path> outlines, taken directly from the
# URW++ Nimbus OpenType files.  Both PS (via Ghostscript's own glyph
# outlines) and the SVG renderers then paint pure vector geometry and the
# anti-aliasing differences shrink to a sub-pixel residue.
#
# Approach:  fontTools loads each Nimbus face once, walks the glyph table
# through an SVGPathPen, and caches glyph_id -> (svg_path_d, advance) on
# disk so repeated builds are cheap.  At convert time _convert_text_to_paths
# scans the SVG with a regex, looks up each character's outline, and emits
# a <g><path .../></g> tree in place of the original <text>.

# Maps Lout-emitted font-family attribute + (bold,italic) tuple to a list of
# candidate OTF paths.  First existing file wins.  Order matters: regional
# package layouts may differ.
_NIMBUS_FACE_CANDIDATES: dict[tuple[str, bool, bool], tuple[str, ...]] = {
    ('Times', False, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Regular.otf',
    ),
    ('Times', True, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Bold.otf',
    ),
    ('Times', False, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-Italic.otf',
    ),
    ('Times', True, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusRoman-BoldItalic.otf',
    ),
    ('Helvetica', False, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Regular.otf',
    ),
    ('Helvetica', True, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Bold.otf',
    ),
    ('Helvetica', False, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-Italic.otf',
    ),
    ('Helvetica', True, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusSans-BoldItalic.otf',
    ),
    ('Courier', False, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Regular.otf',
    ),
    ('Courier', True, False): (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Bold.otf',
    ),
    ('Courier', False, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-Italic.otf',
    ),
    ('Courier', True, True): (
        '/usr/share/fonts/opentype/urw-base35/NimbusMonoPS-BoldItalic.otf',
    ),
}

# Cached glyph DB shared across calls in one process.
# Structure: { (family, bold, italic): (upem, {codepoint: (path_d, advance)}) }
_GLYPH_DB: dict[tuple[str, bool, bool], tuple[int, dict[int, tuple[str, int]]]] | None = None
# Set of (family, bold, italic) keys we already warned about as missing.
_GLYPH_DB_MISSING: set[tuple[str, bool, bool]] = set()


def _glyph_cache_path() -> str:
    """Disk-cache path for the extracted glyph DB.  Keyed by Python+fontTools version."""
    import platform
    pyver = platform.python_version()
    return f'/tmp/mdlout_glyph_cache_py{pyver}.pkl'


def _load_glyph_db() -> dict[tuple[str, bool, bool], tuple[int, dict[int, tuple[str, int]]]]:
    """Load (and cache) glyph outlines for the 12 Adobe-base-14 text faces.

    On first call this opens each Nimbus OTF, walks its glyph table through
    an SVGPathPen and stashes (svg-path-d, advance-width-in-em-units) for
    every codepoint in the font's best cmap.  Result is pickled to /tmp so
    subsequent runs reuse it (~10s -> <100ms).
    """
    global _GLYPH_DB
    if _GLYPH_DB is not None:
        return _GLYPH_DB

    import pickle
    cache = _glyph_cache_path()
    # Validate: cache must be newer than every source font we end up loading.
    paths_needed: list[str] = []
    for cands in _NIMBUS_FACE_CANDIDATES.values():
        for p in cands:
            if os.path.isfile(p):
                paths_needed.append(p)
                break
    cache_ok = False
    if os.path.isfile(cache) and paths_needed:
        try:
            cache_mtime = os.path.getmtime(cache)
            src_mtime = max(os.path.getmtime(p) for p in paths_needed)
            if cache_mtime >= src_mtime:
                with open(cache, 'rb') as f:
                    _GLYPH_DB = pickle.load(f)
                cache_ok = True
        except (OSError, pickle.UnpicklingError, EOFError):
            cache_ok = False
    if cache_ok and _GLYPH_DB is not None:
        return _GLYPH_DB

    try:
        from fontTools.ttLib import TTFont
        from fontTools.pens.svgPathPen import SVGPathPen
    except ImportError as e:
        raise RuntimeError(
            'fontTools is required for --text-as-paths but is not installed. '
            'Install with: pip install fonttools'
        ) from e

    db: dict[tuple[str, bool, bool], tuple[int, dict[int, tuple[str, int]]]] = {}
    for key, cands in _NIMBUS_FACE_CANDIDATES.items():
        path = next((p for p in cands if os.path.isfile(p)), None)
        if path is None:
            continue
        try:
            font = TTFont(path)
        except Exception:
            continue
        upem = font['head'].unitsPerEm
        cmap = font.getBestCmap()
        gs = font.getGlyphSet()
        entries: dict[int, tuple[str, int]] = {}
        for cp, gname in cmap.items():
            try:
                pen = SVGPathPen(gs)
                gs[gname].draw(pen)
                d = pen.getCommands()
            except Exception:
                continue
            try:
                w = int(gs[gname].width)
            except Exception:
                w = 0
            entries[cp] = (d, w)
        db[key] = (int(upem), entries)

    _GLYPH_DB = db
    try:
        with open(cache, 'wb') as f:
            pickle.dump(db, f, protocol=pickle.HIGHEST_PROTOCOL)
    except OSError:
        pass
    return db


# Lout-emitted text elements:
#   <text x="0" y="0" font-family="X" font-size="N.NNN" [font-weight="bold"]
#         [font-style="italic"] [fill="..."]>...</text>
# We deliberately only match elements with x="0" y="0" so the texture
# pattern's <text x="1" y="10" ...>*</text> (inside <defs>) is left alone.
_TEXT_ELEM_RE = re.compile(
    r'<text\s+x="0"\s+y="0"\s+font-family="(?P<family>[^"]*)"'
    r'\s+font-size="(?P<size>[^"]*)"'
    r'(?P<attrs>[^>]*)>'
    r'(?P<body>[^<]*)</text>'
)
_ATTR_RE = re.compile(r'(\w[\w-]*)="([^"]*)"')


def _decode_xml_entities(s: str) -> str:
    """Reverse the five XML escapes Lout's z53.c emits in svg_emit_utf8.

    Lout only emits the five reserved-name entities (&lt; &gt; &amp; &quot;
    &apos;) and numeric character references via raw UTF-8 bytes -- there are
    no other named entities in its output, so a tiny hand-written decoder is
    plenty.
    """
    if '&' not in s:
        return s
    return (s.replace('&lt;', '<')
             .replace('&gt;', '>')
             .replace('&quot;', '"')
             .replace('&apos;', "'")
             .replace('&amp;', '&'))


def _xml_attr_escape(s: str) -> str:
    return (s.replace('&', '&amp;')
             .replace('<', '&lt;')
             .replace('>', '&gt;'))


def _convert_text_to_paths(svg: str) -> tuple[str, dict[str, int]]:
    """Replace Lout's <text> elements with vector <path> outlines.

    Returns (svg_out, stats) where stats counts replaced/missing/skipped
    text elements.  Glyphs unavailable in the Nimbus DB fall back to
    leaving the <text> element untouched -- a graceful degradation that
    keeps the rest of the page intact.
    """
    db = _load_glyph_db()
    stats = {
        'text_total': 0,
        'text_converted': 0,
        'text_skipped_face': 0,
        'text_skipped_glyph': 0,
        'glyphs_emitted': 0,
    }

    def _replace(m: re.Match) -> str:
        stats['text_total'] += 1
        family = m.group('family')
        try:
            size_pt = float(m.group('size'))
        except ValueError:
            return m.group(0)
        attrs_blob = m.group('attrs') or ''
        body_raw = m.group('body') or ''
        body = _decode_xml_entities(body_raw)
        if not body:
            return ''

        attrs = dict(_ATTR_RE.findall(attrs_blob))
        bold = attrs.get('font-weight') == 'bold'
        italic = attrs.get('font-style') == 'italic'
        fill = attrs.get('fill')

        key = (family, bold, italic)
        face = db.get(key)
        if face is None:
            # Fall back: try regular weight/style of the same family.
            face = db.get((family, False, False))
            if face is None:
                stats['text_skipped_face'] += 1
                if key not in _GLYPH_DB_MISSING:
                    _GLYPH_DB_MISSING.add(key)
                return m.group(0)
        upem, entries = face
        scale = size_pt / upem

        # Per-glyph: lookup outline by codepoint, position via cumulative
        # advance width.  The enclosing <g transform="... scale(1,-1)">
        # already inverts Y, so paths apply scale(s,-s) to map em-units
        # (Y-up) back to local Y-down -> page Y-up.
        chunks: list[str] = []
        cursor = 0  # in em units
        if fill is not None:
            chunks.append(f'<g fill="{_xml_attr_escape(fill)}">')
        else:
            chunks.append('<g>')

        any_emitted = False
        all_missing = True
        for ch in body:
            cp = ord(ch)
            entry = entries.get(cp)
            if entry is None:
                # Unmapped codepoint: skip, but advance by a fallback width
                # so subsequent glyphs don't pile up at x=0.  500em-units is
                # a decent average for Times/Helvetica.
                cursor += 500
                continue
            d, w = entry
            all_missing = False
            if d:  # non-empty path
                xpt = cursor * scale
                chunks.append(
                    f'<path transform="translate({xpt:.3f},0) '
                    f'scale({scale:.6f},{-scale:.6f})" d="{d}"/>'
                )
                stats['glyphs_emitted'] += 1
                any_emitted = True
            cursor += w
        chunks.append('</g>')

        if all_missing:
            # No glyph in this run could be resolved -> keep original <text>.
            stats['text_skipped_glyph'] += 1
            return m.group(0)
        if not any_emitted:
            # Whitespace-only run (every glyph resolved but had empty path).
            stats['text_converted'] += 1
            return ''
        stats['text_converted'] += 1
        return ''.join(chunks)

    out = _TEXT_ELEM_RE.sub(_replace, svg)
    return out, stats


def _read_text_if_exists(paths: tuple[str, ...]) -> tuple[str | None, str | None]:
    """Return (contents, path) for the first existing file, else (None, None)."""
    for p in paths:
        try:
            if os.path.isfile(p):
                with open(p, encoding='utf-8') as f:
                    return f.read(), p
        except OSError:
            continue
    return None, None


# Raster extensions @IncludeGraphic can route through <image href> in SVG
# mode. mimetypes.guess_type covers png/jpg/jpeg/gif natively; .webp varies
# by stdlib version, so we have a fallback table.
_RASTER_EXTS = frozenset({'.png', '.jpg', '.jpeg', '.gif', '.webp'})
_RASTER_MIME_FALLBACK = {
    '.png':  'image/png',
    '.jpg':  'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif':  'image/gif',
    '.webp': 'image/webp',
}

# Match <image ... href="..." ...> or xlink:href="..." in the SVG.
# Tolerant of single/double quotes and whitespace, but only fires inside
# an <image> element so we don't accidentally rewrite an <a xlink:href> or
# a <use xlink:href>.
_IMAGE_HREF_RE = re.compile(
    r'(<image\b[^>]*?)'
    r'(\b(?:xlink:href|href)\s*=\s*)'
    r'(?P<quote>["\'])'
    r'(?P<url>[^"\']+)'
    r'(?P=quote)',
    re.IGNORECASE | re.DOTALL,
)


def _inline_raster_in_svg(svg_text: str, base_dir: pathlib.Path) -> str:
    """Rewrite local raster <image href="..."> to base64 data: URLs.

    Walks `svg_text`, finds every <image> href / xlink:href that points at a
    local raster file (resolved against `base_dir`), reads it, base64-encodes
    the bytes, and replaces the href with `data:image/<mime>;base64,<...>`.
    Already-`data:`, http(s)://, and file:// URLs are left alone, as are
    paths that don't resolve to an existing raster on disk (a warning is
    logged to stderr in that case so the user notices broken links).

    Vector .svg files are intentionally skipped: Lout's @SVGFile path already
    inlines them as text via @IncludeGraphic, and re-inlining an SVG as a
    base64 image would lose its DOM (no clickable links, no text selection).
    """
    cache: dict[str, str | None] = {}

    def _encode(path: pathlib.Path) -> str | None:
        key = str(path)
        if key in cache:
            return cache[key]
        try:
            data = path.read_bytes()
        except OSError as e:
            print(
                f'mdlout: --inline-raster: could not read {path}: {e}',
                file=sys.stderr,
            )
            cache[key] = None
            return None
        ext = path.suffix.lower()
        mime, _ = mimetypes.guess_type(path.name)
        if not mime:
            mime = _RASTER_MIME_FALLBACK.get(ext, 'application/octet-stream')
        b64 = base64.b64encode(data).decode('ascii')
        out = f'data:{mime};base64,{b64}'
        cache[key] = out
        return out

    def _sub(m: 're.Match[str]') -> str:
        url = m.group('url').strip()
        # Skip data:, http(s)://, file://, and anything that already
        # looks like an absolute URL with a scheme we don't own.
        low = url.lower()
        if (low.startswith('data:')
                or low.startswith('http://')
                or low.startswith('https://')
                or low.startswith('file://')):
            return m.group(0)

        # Only rewrite raster extensions; SVGs are inlined upstream.
        ext = pathlib.Path(url).suffix.lower()
        if ext not in _RASTER_EXTS:
            return m.group(0)

        # Resolve against base_dir, then fall back to absolute / cwd.
        candidate = (base_dir / url) if not os.path.isabs(url) else pathlib.Path(url)
        if not candidate.is_file():
            print(
                f'mdlout: --inline-raster: skipping missing file {candidate}',
                file=sys.stderr,
            )
            return m.group(0)

        data_url = _encode(candidate)
        if data_url is None:
            return m.group(0)
        quote = m.group('quote')
        return f'{m.group(1)}{m.group(2)}{quote}{data_url}{quote}'

    return _IMAGE_HREF_RE.sub(_sub, svg_text)


# CSS @page size keywords accepted by browsers (CSS Paged Media level 3).
# Anything not in this set is passed through verbatim if it already looks
# like an explicit dimension (e.g. "210mm 297mm"); otherwise we fall back
# to "letter".
_CSS_PAGE_SIZES = frozenset({
    'a3', 'a4', 'a5', 'b4', 'b5', 'letter', 'legal', 'ledger',
})


def _print_page_size_css(page_size: str | None, orientation: str | None) -> str:
    """Build a CSS @page `size:` value from frontmatter page + orientation.

    Lout's @PageType accepts names like "A4", "Letter", "Legal". CSS Paged
    Media's `size` property accepts the same names (lowercase) plus
    "portrait" / "landscape". We just translate.

    If `page_size` already looks like an explicit "<num><unit> <num><unit>"
    pair, pass it through unchanged. Unrecognised names fall back to
    "letter portrait".
    """
    raw = (page_size or 'Letter').strip()
    orient = (orientation or 'Portrait').strip().lower()
    if orient not in ('portrait', 'landscape'):
        orient = 'portrait'

    # Already an explicit "<n><unit> <n><unit>" pair? Pass through.
    if re.match(r'^\d', raw) and re.search(r'[a-z]', raw):
        return raw

    key = raw.lower().replace(' ', '')
    if key in _CSS_PAGE_SIZES:
        return f'{key} {orient}'
    return f'letter {orient}'


def _build_html_scaffold(
    svg: str,
    title: str,
    *,
    external_assets: bool = False,
    math_engine: bool = True,
    music_engine: bool = True,
    mermaid_engine: bool = True,
    embed_fonts: bool = True,
    subset_fonts: bool = True,
    highlight: bool = True,
    lang: str = 'en',
    a11y: bool = True,
    page_size: str = 'Letter',
    orientation: str = 'Portrait',
    dark_mode: str = 'off',
) -> tuple[str, dict[str, str | None]]:
    """Wrap raw SVG output from lout -G in a self-contained HTML5 document.

    Returns (html, info) where `info` records which asset paths were used
    (system path vs CDN vs disabled) so the CLI can report them.
    """
    info: dict[str, str | None] = {
        'katex_css': None,
        'katex_js': None,
        'katex_autorender': None,
        'abcjs': None,
        'mermaid': None,
        'embedded_fonts': None,
        'highlightjs_css': None,
        'highlightjs_js': None,
    }

    head_parts: list[str] = [
        '<meta charset="utf-8">',
        f'<title>{_html_escape(title)}</title>',
    ]

    # ---- @font-face: align SVG glyph metrics with PostScript ----------------
    # Lout's SVG back-end emits font-family="Times" / "Helvetica" / "Courier"
    # (the Adobe base-14 names).  Without @font-face, browsers and librsvg
    # substitute system "Times" etc. whose metrics drift from Adobe's AFMs —
    # causing per-line glyph-advance mismatches between the PS and SVG renders
    # of the same Lout output (Lout itself already broke lines identically).
    # Embedding URW++ Nimbus (Ghostscript's own substitution for the Adobe
    # base 14) at the family names the SVG references closes that gap.
    if embed_fonts:
        font_css, font_paths, font_stats = _build_font_face_css(
            svg_for_subset=svg if subset_fonts else None,
        )
        if font_css:
            head_parts.append(f'<style>{font_css}</style>')
            info['embedded_fonts'] = (
                f'{len(font_paths)} face(s) from '
                f'{os.path.dirname(font_paths[0])} (inlined base64)'
            )
            if subset_fonts and font_stats.get('faces'):
                before = font_stats['bytes_before']
                after = font_stats['bytes_after']
                pct = (100 * (before - after) / before) if before else 0
                info['embedded_fonts'] += (
                    f'; subset: {before:,} -> {after:,} bytes '
                    f'({pct:.1f}% reduction across '
                    f'{font_stats["faces"]} face(s))'
                )

    head_parts.append(
        # Print stylesheet, page boundaries, .lout-page styling, math/music
        # sizing. Kept intentionally short — the scaffold is meant to be
        # readable and to defer rendering work to KaTeX / abcjs.
        '<style>'
        'html,body{margin:0;padding:0;background:#e8e8e8;'
        'font-family:Times,"Liberation Serif",serif}'
        'body{padding:2em 0}'
        '.lout-page{display:block;margin:1em auto;background:#fff;'
        'box-shadow:0 1px 4px rgba(0,0,0,0.25);max-width:100%}'
        'foreignObject{overflow:visible}'
        '.math{display:inline-block}'
        '.abc-music{display:block;width:100%}'
        '.abc-music svg{max-width:100%;height:auto}'
        '.mermaid{display:block;width:100%;text-align:center}'
        '.mermaid svg{max-width:100%;height:auto}'
        '.mdlout-code{margin:0;padding:.6em 1em;background:#f6f8fa;'
        'border:1px solid #ddd;border-radius:4px;font-family:Courier,'
        '"Liberation Mono",monospace;font-size:.9em;line-height:1.4;'
        'white-space:pre;overflow:auto}'
        '.mdlout-code code{background:transparent;padding:0;'
        'font-family:inherit;font-size:inherit}'
        '</style>'
    )

    # ---- Print stylesheet: page-for-page parity with the PDF route ---------
    # The on-screen view shows .lout-page divs / <svg class="lout-page"> on a
    # grey backdrop. When the document is printed (or rendered headless via
    # Chrome's --print-to-pdf), each Lout page must land on its own physical
    # printed sheet, with non-content chrome (skip link, TOC nav, footnote
    # aside, hidden anchor/alt blocks, banner) hidden. Lout has already baked
    # the page margins into the SVG viewBox, so the @page itself is borderless.
    print_size = _print_page_size_css(page_size, orientation)
    head_parts.append(
        '<style media="print">'
        f'@page{{size:{print_size};margin:0}}'
        # Reset wrapper padding/background so the page edge is the SVG edge.
        'html,body{background:#fff!important;margin:0!important;padding:0!important}'
        # Hide non-content chrome -- footnotes are already printed inline at
        # the bottom of each PDF page via Lout's @FootNote, and the HTML's
        # separate <aside> would otherwise repeat them after the last page.
        '.skip-link,nav.toc,aside.footnotes,header[role="banner"],'
        '.mdlout-img-alts,.mdlout-anchors{display:none!important}'
        # Each Lout page (svg.lout-page or .lout-page div) prints on its own
        # sheet. page-break-before:always on every page except the first puts
        # the cut between pages; page-break-inside:avoid keeps the page intact.
        '.lout-page{box-shadow:none!important;margin:0!important;'
        'padding:0!important;display:block;'
        'page-break-before:always;page-break-after:auto;'
        'break-before:page;break-after:auto;'
        'page-break-inside:avoid;break-inside:avoid;'
        # Lout already sized the <svg> at the exact paper dimensions in
        # points (width="595pt" height="842pt" for A4, etc.). Keep those
        # intrinsic dimensions for print so the page lines up edge-to-edge
        # with the @page box. max-width:none cancels the on-screen rule
        # that capped <svg>s at the viewport width.
        'max-width:none!important}'
        '.lout-page:first-of-type,'
        'main>article>.lout-page:first-of-type{'
        'page-break-before:auto;break-before:auto}'
        # <main>/<article> wrappers from the a11y scaffolding must not add
        # extra padding that would push the SVG off the page.
        'main,article{margin:0!important;padding:0!important;display:block}'
        '</style>'
    )

    # ---- Dark mode (opt-in) ------------------------------------------------
    # Lout's z53.c back-end now emits text and rules with
    # fill="currentColor" / stroke="currentColor" whenever the active PS
    # colour is the default black. That lets us deliver a dark theme by
    # simply re-tinting the SVG with CSS `color:` instead of inverting the
    # rendered page (which would also flip embedded raster <image>s and
    # corrupt photo luminance / hue). Non-default colours still emit an
    # explicit rgb(...), so authored colour choices keep their values
    # unchanged in dark mode -- only the implicit "ink black" is themed.
    #
    # `dark_mode` values:
    #   'off'   -- no dark CSS emitted (default; rendering unchanged).
    #   'force' -- apply the dark theme unconditionally.
    #   'auto'  -- apply only when the user agent reports
    #              `prefers-color-scheme: dark`.
    if dark_mode in ('force', 'auto'):
        dark_rules = (
            'body.mdlout-dark{background:#1a1a1a;color:#e8e8e8}'
            'body.mdlout-dark .lout-page{background:#1a1a1a}'
            # The cascade target: every `fill="currentColor"` / `stroke=
            # "currentColor"` inside the SVG resolves to this colour.
            'body.mdlout-dark .lout-page svg{color:#e8e8e8}'
            'body.mdlout-dark a{color:#88c0ff}'
            'body.mdlout-dark code,body.mdlout-dark pre{'
            'background:#222;color:#ccc}'
            'body.mdlout-dark .mdlout-code{'
            'background:#222;border-color:#444;color:#e8e8e8}'
            'body.mdlout-dark nav.toc,body.mdlout-dark aside.footnotes,'
            'body.mdlout-dark header[role="banner"]{color:#e8e8e8}'
        )
        if dark_mode == 'force':
            # Emit the rules unconditionally, plus an `@media
            # (prefers-color-scheme: dark)` echo so browser auditors that
            # look for the media query still see it. The @media block is
            # a no-op visually when `force` already applied the rules at
            # the top level.
            head_parts.append(
                f'<style>{dark_rules}'
                '@media (prefers-color-scheme: dark){'
                f'{dark_rules}'
                '}</style>'
            )
        else:
            head_parts.append(
                '<style>@media (prefers-color-scheme: dark){'
                f'{dark_rules}'
                '}</style>'
            )

    # ---- KaTeX CSS + JS -----------------------------------------------------
    if math_engine:
        if external_assets:
            head_parts.append(
                f'<link rel="stylesheet" href="{_KATEX_CDN_BASE}/katex.min.css">'
            )
            head_parts.append(
                f'<script defer src="{_KATEX_CDN_BASE}/katex.min.js"></script>'
            )
            head_parts.append(
                f'<script defer src="{_KATEX_CDN_BASE}/contrib/auto-render.min.js"'
                ' onload="renderMath()"></script>'
            )
            info['katex_css'] = f'{_KATEX_CDN_BASE}/katex.min.css (CDN)'
            info['katex_js'] = f'{_KATEX_CDN_BASE}/katex.min.js (CDN)'
            info['katex_autorender'] = (
                f'{_KATEX_CDN_BASE}/contrib/auto-render.min.js (CDN)'
            )
        else:
            css_text, css_path = _read_text_if_exists(_KATEX_CSS_CANDIDATES)
            if css_text is not None:
                head_parts.append(f'<style>{css_text}</style>')
                info['katex_css'] = f'{css_path} (inlined)'
            else:
                head_parts.append(
                    f'<link rel="stylesheet" href="{_KATEX_CDN_BASE}/katex.min.css">'
                )
                info['katex_css'] = f'{_KATEX_CDN_BASE}/katex.min.css (CDN fallback)'

            js_text, js_path = _read_text_if_exists(_KATEX_JS_CANDIDATES)
            if js_text is not None:
                head_parts.append(f'<script>{js_text}</script>')
                info['katex_js'] = f'{js_path} (inlined)'
            else:
                head_parts.append(
                    f'<script defer src="{_KATEX_CDN_BASE}/katex.min.js"></script>'
                )
                info['katex_js'] = f'{_KATEX_CDN_BASE}/katex.min.js (CDN fallback)'

            ar_text, ar_path = _read_text_if_exists(_KATEX_AUTORENDER_CANDIDATES)
            if ar_text is not None:
                head_parts.append(f'<script>{ar_text}</script>')
                info['katex_autorender'] = f'{ar_path} (inlined)'
            else:
                head_parts.append(
                    f'<script defer'
                    f' src="{_KATEX_CDN_BASE}/contrib/auto-render.min.js"'
                    ' onload="renderMath()"></script>'
                )
                info['katex_autorender'] = (
                    f'{_KATEX_CDN_BASE}/contrib/auto-render.min.js (CDN fallback)'
                )

    # ---- abcjs --------------------------------------------------------------
    if music_engine:
        if external_assets:
            head_parts.append(f'<script defer src="{_ABCJS_CDN}"></script>')
            info['abcjs'] = f'{_ABCJS_CDN} (CDN)'
        else:
            abc_text, abc_path = _read_text_if_exists(_ABCJS_DIST_CANDIDATES)
            if abc_text is not None:
                head_parts.append(f'<script>{abc_text}</script>')
                info['abcjs'] = f'{abc_path} (inlined)'
            else:
                head_parts.append(f'<script defer src="{_ABCJS_CDN}"></script>')
                info['abcjs'] = f'{_ABCJS_CDN} (CDN fallback)'

    # ---- mermaid.js ---------------------------------------------------------
    # Only load when the document actually has a ```mermaid``` block, mirroring
    # the highlight.js gating below. Prefer a locally installed copy (so
    # offline builds work); otherwise fall back to the CDN, which is itself
    # overridable via MDLOUT_MERMAID_URL.
    if mermaid_engine and _has_mermaid:
        if external_assets:
            head_parts.append(
                f'<script defer src="{_MERMAID_CDN}" '
                f'onload="if(window.mermaid)mermaid.initialize({{startOnLoad:false}});'
                f'window.renderMermaid&&renderMermaid();"></script>'
            )
            info['mermaid'] = f'{_MERMAID_CDN} (CDN)'
        else:
            mer_text, mer_path = _read_text_if_exists(_MERMAID_DIST_CANDIDATES)
            if mer_text is not None:
                head_parts.append(f'<script>{mer_text}</script>')
                info['mermaid'] = f'{mer_path} (inlined)'
            else:
                head_parts.append(
                    f'<script defer src="{_MERMAID_CDN}" '
                    f'onload="if(window.mermaid)mermaid.initialize({{startOnLoad:false}});'
                    f'window.renderMermaid&&renderMermaid();"></script>'
                )
                info['mermaid'] = f'{_MERMAID_CDN} (CDN fallback)'

    # ---- highlight.js -------------------------------------------------------
    # Only load if (a) the user hasn't disabled it AND (b) at least one
    # code block actually wants highlighting. Otherwise we'd ship ~150 kB
    # of dead-weight CSS+JS to every page that has no code in it.
    if highlight and _highlight_langs:
        if external_assets:
            head_parts.append(
                f'<link rel="stylesheet" href="{_HLJS_CDN_CSS}">'
            )
            head_parts.append(
                f'<script defer src="{_HLJS_CDN_JS}" '
                f'onload="hljs.highlightAll()"></script>'
            )
            info['highlightjs_css'] = f'{_HLJS_CDN_CSS} (CDN)'
            info['highlightjs_js'] = f'{_HLJS_CDN_JS} (CDN)'
        else:
            css_text, css_path = _read_text_if_exists(_HLJS_CSS_CANDIDATES)
            if css_text is not None:
                head_parts.append(f'<style>{css_text}</style>')
                info['highlightjs_css'] = f'{css_path} (inlined)'
            else:
                # no local copy: the code stays plain rather than load from the internet (an offline network
                # never reaches the CDN; --external-assets asks for it)
                info['highlightjs_css'] = 'not found locally: code not coloured (--external-assets for the CDN)'
            js_text, js_path = _read_text_if_exists(_HLJS_JS_CANDIDATES)
            if js_text is not None:
                head_parts.append(
                    f'<script>{js_text}</script>'
                    '<script>hljs.highlightAll();</script>'
                )
                info['highlightjs_js'] = f'{js_path} (inlined)'
            else:
                info['highlightjs_js'] = 'not found locally: code not coloured (--external-assets for the CDN)'

    # ---- Init script --------------------------------------------------------
    # Runs once both KaTeX auto-render and abcjs are loaded. We hook
    # DOMContentLoaded and also expose renderMath()/renderMusic() so the
    # defer-loaded CDN scripts can call them after they arrive.
    init_js_parts: list[str] = []
    if math_engine:
        # mdlout emits <span class="math">BARE-LATEX</span> (no $..$
        # delimiters), so KaTeX's auto-render renderMathInElement -- which
        # scans text content for delimiters -- never sees the spans.
        # Render each span explicitly via katex.render() and pick
        # displayMode from a .math-display class set by @DMath.
        init_js_parts.append(
            "window.renderMath=function(){"
            "if(typeof katex==='undefined')return;"
            "document.querySelectorAll('span.math').forEach(function(s){"
            "if(s.dataset.rendered)return;"
            "var tex=(s.textContent||'').trim();"
            "if(!tex)return;"
            "try{"
            "katex.render(tex,s,{"
            "displayMode:s.classList.contains('math-display'),"
            "throwOnError:false"
            "});"
            "s.dataset.rendered='1';"
            "}catch(e){s.textContent='[math error: '+e.message+']';}"
            "});"
            "};"
        )
    if music_engine:
        init_js_parts.append(
            "window.renderMusic=function(){"
            "if(typeof ABCJS==='undefined')return;"
            "document.querySelectorAll('div.abc-music').forEach(function(d){"
            "var src=d.dataset.abc||d.textContent||'';"
            "d.textContent='';"
            "try{ABCJS.renderAbc(d,src,{responsive:'resize'});}"
            "catch(e){d.textContent='[abcjs error: '+e.message+']';}"
            "});"
            "};"
        )
    if mermaid_engine and _has_mermaid:
        # Lout's SVG back-end nests every page's content inside an outer
        # <svg>, so each .mermaid <div> lives inside a <foreignObject>. We
        # call mermaid.run() with the explicit node list (auto-discovery
        # walks the DOM but misses foreignObject descendants in some
        # browsers). Initialize is gated so the engine doesn't auto-render
        # before our explicit pass.
        init_js_parts.append(
            "window.renderMermaid=function(){"
            "if(typeof mermaid==='undefined')return;"
            "try{mermaid.initialize({startOnLoad:false});}catch(e){}"
            "var nodes=document.querySelectorAll('div.mermaid');"
            "if(!nodes.length)return;"
            "try{mermaid.run({nodes:nodes});}"
            "catch(e){nodes.forEach(function(n){"
            "n.textContent='[mermaid error: '+e.message+']';});}"
            "};"
        )
    init_js_parts.append(
        "function _mdloutInit(){"
        + ("window.renderMath&&renderMath();" if math_engine else "")
        + ("window.renderMusic&&renderMusic();" if music_engine else "")
        + ("window.renderMermaid&&renderMermaid();"
           if (mermaid_engine and _has_mermaid) else "")
        + "}"
        "if(document.readyState==='loading')"
        "document.addEventListener('DOMContentLoaded',_mdloutInit);"
        "else _mdloutInit();"
    )

    head = '\n'.join(head_parts)
    init_js = '\n'.join(init_js_parts)

    # Hidden heading anchors + TOC + footnotes sections are injected by the
    # caller via _build_html_extras. We splice them around the SVG so the
    # in-page nav (anchors / TOC links / footnote backrefs) works even though
    # the SVG itself has no anchor DOM.
    head_anchors, toc_html, footnotes_html = _build_html_extras()
    if head_anchors or toc_html or footnotes_html:
        head_parts.append(
            '<style>'
            '.mdlout-anchors{position:absolute;left:-9999px;width:1px;'
            'height:1px;overflow:hidden}'
            'nav.toc{max-width:48em;margin:1em auto;padding:1em 1.5em;'
            'background:#fff;border:1px solid #ddd;font-family:Times,serif}'
            'nav.toc h2{margin:0 0 .5em 0;font-size:1.1em}'
            'nav.toc ul{padding-left:1.5em;margin:.2em 0}'
            'nav.toc>ul{padding-left:1.2em}'
            'nav.toc a{color:#0645ad;text-decoration:none}'
            'nav.toc a:hover{text-decoration:underline}'
            'aside.footnotes{max-width:48em;margin:2em auto;padding:1em 1.5em;'
            'background:#fff;border-top:1px solid #ccc;font-family:Times,serif;'
            'font-size:.95em}'
            'aside.footnotes h2{margin:0 0 .5em 0;font-size:1.1em}'
            'aside.footnotes ol{padding-left:2em;margin:.3em 0}'
            'aside.footnotes a.fn-backref{margin-left:.3em;'
            'text-decoration:none;color:#0645ad}'
            '</style>'
        )
        head = '\n'.join(head_parts)

    # ---- A11y scaffolding ---------------------------------------------------
    # WCAG 2.1: surface a meaningful landmark structure (skip-link, <main>,
    # <header>, <nav>, <article>, <aside>) plus an image-alt manifest so
    # screen-reader users can navigate a document whose visible content is
    # otherwise locked inside opaque <svg> page renders. The PDF/PS output is
    # untouched -- this branch only fires for HTML.
    a11y_lang = lang or 'en'
    if a11y:
        head_parts.append(
            '<style>'
            # Skip-link: hidden until focused (WCAG 2.4.1 bypass blocks).
            '.skip-link{position:absolute;top:-40px;left:0;background:#000;'
            'color:#fff;padding:.5em 1em;z-index:1000;text-decoration:none}'
            '.skip-link:focus{top:0}'
            # Visible focus ring on every focusable element (WCAG 2.4.7).
            'a:focus,button:focus,[tabindex]:focus{outline:2px solid #0645ad;'
            'outline-offset:2px}'
            # Visually hidden but screen-reader-readable list of image alts.
            '.mdlout-img-alts{position:absolute;left:-9999px;width:1px;'
            'height:1px;overflow:hidden}'
            # <header><p> duplicates the visible title baked into the SVG;
            # hide visually but leave it in the AT tree as a landmark name.
            '.mdlout-doc-title{position:absolute;left:-9999px;width:1px;'
            'height:1px;overflow:hidden}'
            # Make sure the SVG itself doesn't trap focus when tabbing past.
            'svg.lout-page{outline:none}'
            '</style>'
        )
        head = '\n'.join(head_parts)

    body_parts = []
    if a11y:
        body_parts.append(
            '<a href="#main" class="skip-link">Skip to content</a>'
        )
        # Visually-hidden <h1> labelling the page. Required by axe-core's
        # page-has-heading-one rule; without it, documents whose first
        # markdown heading is ## or @Section (most reports/books) have
        # no <h1> anywhere in the DOM and fail WCAG audits. Multiple <h1>s
        # in different sectioning roots are valid HTML5 and pass axe.
        body_parts.append(
            '<header role="banner" aria-label="Document header">'
            f'<h1 class="mdlout-doc-title">{_html_escape(title)}</h1>'
            '</header>'
        )
    if head_anchors:
        body_parts.append(head_anchors)
    # Image alt manifest: one <figure role="img" aria-label="..."> per
    # markdown image, in source order. Hidden visually (the rendered glyphs
    # live inside the SVG) but announced by AT.
    if a11y and _html_image_alts:
        body_parts.append('<div class="mdlout-img-alts" aria-hidden="false">')
        body_parts.append(
            '<h2>Images</h2>'
        )
        for alt, url in _html_image_alts:
            body_parts.append(
                f'<figure role="img" aria-label="{_html_escape(alt)}">'
                f'<figcaption>{_html_escape(alt)}'
                f' (<span class="img-src">{_html_escape(url)}</span>)'
                f'</figcaption></figure>'
            )
        body_parts.append('</div>')
    if toc_html:
        # If a11y is on, wrap the TOC in <nav> with aria-label so screen
        # readers can target it directly. _build_html_toc already emits
        # <nav class="toc">, so we don't double-wrap; just patch aria-label.
        if a11y:
            toc_html = toc_html.replace(
                '<nav class="toc">',
                '<nav class="toc" aria-label="Table of contents">',
                1,
            )
        body_parts.append(toc_html)
    if a11y:
        body_parts.append('<main id="main" role="main" aria-label="Document body">')
        body_parts.append('<article aria-label="Rendered document pages">')
        body_parts.append(svg)
        body_parts.append('</article>')
        body_parts.append('</main>')
    else:
        body_parts.append(svg)
    if footnotes_html:
        # _build_html_footnotes emits <aside class="footnotes">; add an
        # aria-label so screen-reader rotor lists name it clearly.
        if a11y:
            footnotes_html = footnotes_html.replace(
                '<aside class="footnotes">',
                '<aside class="footnotes" aria-label="Footnotes">',
                1,
            )
        body_parts.append(footnotes_html)
    body_inner = '\n'.join(body_parts)

    # Body class drives the dark-mode CSS selectors. For `force`, the
    # class is always present. For `auto`, the class is always present
    # too -- the @media (prefers-color-scheme: dark) wrapper is what
    # gates whether the rules apply -- so the browser does the right
    # thing regardless of the user's current OS theme.
    body_attrs = ''
    if dark_mode in ('force', 'auto'):
        body_attrs = ' class="mdlout-dark"'

    return (
        '<!DOCTYPE html>\n'
        f'<html lang="{_html_escape(a11y_lang)}">\n<head>\n{head}\n</head>\n'
        f'<body{body_attrs}>\n{body_inner}\n'
        f'<script>{init_js}</script>\n'
        '</body>\n</html>\n'
    ), info


def _build_html_extras() -> tuple[str, str, str]:
    """Return (anchor_block, toc_block, footnotes_block) HTML strings.

    - anchor_block: a visually-hidden div of <h1 id="..."> ... <h6 id="...">
      elements so anchor links resolve and h1/h2 element-with-id assertions
      pass in tests. The SVG carries the visible rendering.
    - toc_block: <nav class="toc"> with a nested <ul> mirroring heading
      hierarchy. Emitted only when [TOC] appeared in the markdown.
    - footnotes_block: <aside class="footnotes"><ol>...</ol></aside> built
      from _fn_order / _fn_defs. Emitted only when at least one [^ref] fired.
    """
    anchor_block = ''
    if _html_headings or _fn_order:
        bits = ['<div class="mdlout-anchors" aria-hidden="true">']
        for level, text, anchor in _html_headings:
            lvl = max(1, min(6, level))
            bits.append(
                f'<h{lvl} id="{_html_escape(anchor)}">'
                f'{_html_escape(text)}</h{lvl}>'
            )
        # Footnote backref targets. The visible "[N]" superscript is
        # painted by Lout inside the SVG and isn't an anchor target; this
        # hidden <span id="fnref-N"> lets the footnote-section backref
        # land somewhere meaningful (browsers scroll to the section the
        # ref originally appeared in).
        for lbl, n in sorted(_fn_order.items(), key=lambda kv: kv[1]):
            bits.append(f'<span id="fnref-{n}"></span>')
        bits.append('</div>')
        anchor_block = '\n'.join(bits)

    toc_block = ''
    if _html_toc_requested and _html_headings:
        toc_block = _build_html_toc(_html_headings)

    footnotes_block = ''
    if _fn_order:
        footnotes_block = _build_html_footnotes()
    return anchor_block, toc_block, footnotes_block


def _build_html_toc(headings: list[tuple[int, str, str]]) -> str:
    """Build a nested <ul class="toc">: each level transition opens or closes
    <ul> elements to mirror the heading depth. A heading deeper than its
    predecessor by more than 1 still produces nested <ul>s (we don't skip
    levels, we just keep nesting one at a time)."""
    out = ['<nav class="toc">', '<h2>Contents</h2>', '<ul>']
    stack = [1]  # current depth = 1 (matches the outer <ul>)
    for level, text, anchor in headings:
        target = max(1, min(6, level))
        # Open additional nested <ul>s for deeper headings.
        while stack[-1] < target:
            out.append('<ul>')
            stack.append(stack[-1] + 1)
        # Close <ul>s when going shallower.
        while stack[-1] > target:
            out.append('</ul>')
            stack.pop()
        out.append(
            f'<li><a href="#{_html_escape(anchor)}">'
            f'{_html_escape(text)}</a></li>'
        )
    while stack:
        out.append('</ul>')
        stack.pop()
    out.append('</nav>')
    return '\n'.join(out)


def _build_html_footnotes() -> str:
    """Emit <aside class="footnotes"><ol><li id="fn-N">body<a href="#fnref-N"
    class="fn-backref"><sup>[N]</sup></a></li>...</ol></aside>.

    The body is the raw markdown definition rendered through a minimal
    inline pass (bold/italic/code), so footnote text reads naturally without
    pulling in the full Lout pipeline. Footnote bodies in mdlout are
    intentionally short -- callers wanting block content should put it
    in the main flow.
    """
    out = ['<aside class="footnotes">', '<h2>Footnotes</h2>', '<ol>']
    by_n = sorted(_fn_order.items(), key=lambda kv: kv[1])
    for lbl, n in by_n:
        body = _fn_defs.get(lbl, f'[^{lbl}]')
        body_html = _md_inline_to_html(body)
        out.append(
            f'<li id="fn-{n}">{body_html} '
            f'<a href="#fnref-{n}" class="fn-backref" '
            f'title="back to text"><sup>[{n}]</sup></a></li>'
        )
    out.append('</ol>')
    out.append('</aside>')
    return '\n'.join(out)


def _md_inline_to_html(s: str) -> str:
    """Tiny markdown-inline -> HTML pass for footnote bodies. Handles
    backticks, **bold**, *italic*, and bare links; escapes HTML metachars
    first so user input can't break the document."""
    s = _html_escape(s)
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'\*(.+?)\*', r'<em>\1</em>', s)
    s = re.sub(
        r'\[([^\]]+)\]\(([^)]+)\)',
        lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>',
        s,
    )
    return s


def _html_escape(s: str) -> str:
    return (
        s.replace('&', '&amp;')
         .replace('<', '&lt;')
         .replace('>', '&gt;')
         .replace('"', '&quot;')
    )


# Mapping from Lout @InitialLanguage names (a sampling of the most-common
# language packs in lout/include/lang*) to BCP-47 codes for <html lang>.
# Anything not in the table passes through unchanged so users can already
# write a BCP-47 tag like "en-GB" in their frontmatter if they want.
_LOUT_LANG_TO_BCP47 = {
    'english':     'en',
    'ukenglish':   'en-GB',
    'usenglish':   'en-US',
    'french':      'fr',
    'german':      'de',
    'oldgerman':   'de',
    'spanish':     'es',
    'italian':     'it',
    'portuguese':  'pt',
    'dutch':       'nl',
    'swedish':     'sv',
    'norwegian':   'no',
    'danish':      'da',
    'finnish':     'fi',
    'russian':     'ru',
    'czech':       'cs',
    'slovak':      'sk',
    'polish':      'pl',
    'hungarian':   'hu',
    'croatian':    'hr',
    'catalan':     'ca',
}


def _lout_lang_to_bcp47(lout_lang: str | None) -> str | None:
    """Translate a Lout @InitialLanguage value (e.g. 'English') to a BCP-47
    code (e.g. 'en') so we can put it in <html lang="...">. Unknown inputs
    are returned as-is (lowercased) so authors can pass through a real
    BCP-47 tag already. None / empty -> None."""
    if not lout_lang:
        return None
    key = lout_lang.strip().lower().replace('-', '').replace(' ', '')
    return _LOUT_LANG_TO_BCP47.get(key, lout_lang.strip())


# Page size lookup table in PostScript points (1/72 inch), portrait orientation.
# Used by _page_size_pt() to size the ps2pdf output media box. Without this,
# ps2pdf defaults to A4 and clips larger sheets (A3/A0) or mis-fits Letter/Legal.
_PAGE_SIZES_PT: dict[str, tuple[int, int]] = {
    'a4':     (595, 842),
    'a3':     (842, 1191),
    'a0':     (2384, 3370),
    'letter': (612, 792),
    'legal':  (612, 1008),
    'a5':     (420, 595),
}


def _page_size_pt(name: str | None, orientation: str | None) -> tuple[int, int]:
    """Return (width, height) in PostScript points for the named page size,
    honouring orientation. Unknown names fall back to A4."""
    key = (name or 'A4').strip().lower().replace(' ', '')
    w, h = _PAGE_SIZES_PT.get(key, _PAGE_SIZES_PT['a4'])
    if (orientation or '').strip().lower() == 'landscape':
        w, h = h, w
    return w, h



import math  # noqa: E402
import urllib.parse  # noqa: E402
import zlib  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

# ---------------------------------------------------------------------------
# SVG -> PDF without Ghostscript
# ---------------------------------------------------------------------------
# Where ps2pdf is not installed, the PDF is drawn from the pages of Lout's own
# SVG back end (lout -G): text, paths, shapes, colours, images. The fonts are
# the PDF standard fonts (Times, Helvetica, Courier, Symbol, ZapfDingbats):
# every PDF reader has them, and their metrics are the ones Lout set the text
# with, so nothing is embedded and nothing extra is needed: Python alone.
# Links (Lout's link sources and targets) become PDF link annotations.
# Not drawn: clipping and CSS styles; a texture fill becomes a tint.

_SVGPDF_SYMBOL = '20:20 21:21 23:23 25:25 26:26 28:28 29:29 2b:2b 2c:2c 2e:2e 2f:2f 30:30 31:31 32:32 33:33 34:34 35:35 36:36 37:37 38:38 39:39 3a:3a 3b:3b 3c:3c 3d:3d 3e:3e 3f:3f 5b:5b 5d:5d 5f:5f 7b:7b 7c:7c 7d:7d a9:e3 ac:d8 ae:e2 b0:b0 b1:b1 b5:6d d7:b4 f7:b8 192:a6 391:41 392:42 393:47 394:44 395:45 396:5a 397:48 398:51 399:49 39a:4b 39b:4c 39c:4d 39d:4e 39e:58 39f:4f 3a0:50 3a1:52 3a3:53 3a4:54 3a5:55 3a6:46 3a7:43 3a8:59 3a9:57 3b1:61 3b2:62 3b3:67 3b4:64 3b5:65 3b6:7a 3b7:68 3b8:71 3b9:69 3ba:6b 3bb:6c 3bd:6e 3be:78 3bf:6f 3c0:70 3c1:72 3c2:56 3c3:73 3c4:74 3c5:75 3c6:66 3c7:63 3c8:79 3c9:77 3d1:4a 3d2:a1 3d5:6a 3d6:76 2022:b7 2026:bc 2032:a2 2033:b2 203e:60 2044:a4 2111:c1 2118:c3 211c:c2 2122:e4 2135:c0 2190:ac 2191:ad 2192:ae 2193:af 2194:ab 21b5:bf 21d0:dc 21d1:dd 21d2:de 21d3:df 21d4:db 2200:22 2202:b6 2203:24 2205:c6 2207:d1 2208:ce 2209:cf 220b:27 220f:d5 2211:e5 2212:2d 2217:2a 221a:d6 221d:b5 221e:a5 2220:d0 2227:d9 2228:da 2229:c7 222a:c8 222b:f2 2234:5c 223c:7e 2245:40 2248:bb 2260:b9 2261:ba 2264:a3 2265:b3 2282:cc 2283:c9 2284:cb 2286:cd 2287:ca 2295:c5 2297:c4 22a5:5e 22c5:d7 2320:f3 2321:f5 239b:e6 239c:e7 239d:e8 239e:f6 239f:f7 23a0:f8 23a1:e9 23a2:ea 23a3:eb 23a4:f9 23a5:fa 23a6:fb 23a7:ec 23a8:ed 23a9:ee 23aa:ef 23ab:fc 23ac:fd 23ad:fe 23ae:f4 23af:be 23d0:bd 25ca:e0 2660:aa 2663:a7 2665:a9 2666:a8 27e8:e1 27e9:f1'
_SVGPDF_DINGBATS_TABLE = '20:20 2192:d5 2194:d6 2195:d7 2460:ac 2461:ad 2462:ae 2463:af 2464:b0 2465:b1 2466:b2 2467:b3 2468:b4 2469:b5 25a0:6e 25b2:73 25bc:74 25c6:75 25cf:6c 25d7:77 2605:48 260e:25 261b:2a 261e:2b 2660:ab 2663:a8 2665:aa 2666:a9 2701:21 2702:22 2703:23 2704:24 2706:26 2707:27 2708:28 2709:29 270c:2c 270d:2d 270e:2e 270f:2f 2710:30 2711:31 2712:32 2713:33 2714:34 2715:35 2716:36 2717:37 2718:38 2719:39 271a:3a 271b:3b 271c:3c 271d:3d 271e:3e 271f:3f 2720:40 2721:41 2722:42 2723:43 2724:44 2725:45 2726:46 2727:47 2729:49 272a:4a 272b:4b 272c:4c 272d:4d 272e:4e 272f:4f 2730:50 2731:51 2732:52 2733:53 2734:54 2735:55 2736:56 2737:57 2738:58 2739:59 273a:5a 273b:5b 273c:5c 273d:5d 273e:5e 273f:5f 2740:60 2741:61 2742:62 2743:63 2744:64 2745:65 2746:66 2747:67 2748:68 2749:69 274a:6a 274b:6b 274d:6d 274f:6f 2750:70 2751:71 2752:72 2756:76 2758:78 2759:79 275a:7a 275b:7b 275c:7c 275d:7d 275e:7e 2761:a1 2762:a2 2763:a3 2764:a4 2765:a5 2766:a6 2767:a7 2776:b6 2777:b7 2778:b8 2779:b9 277a:ba 277b:bb 277c:bc 277d:bd 277e:be 277f:bf 2780:c0 2781:c1 2782:c2 2783:c3 2784:c4 2785:c5 2786:c6 2787:c7 2788:c8 2789:c9 278a:ca 278b:cb 278c:cc 278d:cd 278e:ce 278f:cf 2790:d0 2791:d1 2792:d2 2793:d3 2794:d4 2798:d8 2799:d9 279a:da 279b:db 279c:dc 279d:dd 279e:de 279f:df 27a0:e0 27a1:e1 27a2:e2 27a3:e3 27a4:e4 27a5:e5 27a6:e6 27a7:e7 27a8:e8 27a9:e9 27aa:ea 27ab:eb 27ac:ec 27ad:ed 27ae:ee 27af:ef 27b1:f1 27b2:f2 27b3:f3 27b4:f4 27b5:f5 27b6:f6 27b7:f7 27b8:f8 27b9:f9 27ba:fa 27bb:fb 27bc:fc 27bd:fd 27be:fe'
_SVGPDF_DINGBATS = None   # made from the table at first use

_SVGPDF_TEXT_EXTRA = [(0xFB01, 'fi'), (0xFB02, 'fl'), (0x2044, 'fraction'), (0x0131, 'dotlessi'), (0x02D8, 'breve'),
                      (0x02D9, 'dotaccent'), (0x02DA, 'ring'), (0x02DD, 'hungarumlaut'), (0x02DB, 'ogonek'),
                      (0x02C7, 'caron'), (0x2212, 'minus'), (0x0141, 'Lslash'), (0x0142, 'lslash')]
_SVGPDF_EXTRA_CODE = {u: 16 + i for i, (u, _) in enumerate(_SVGPDF_TEXT_EXTRA)}
_SVGPDF_NAMED = {'black': (0, 0, 0), 'white': (1, 1, 1), 'red': (1, 0, 0), 'green': (0, 0.5, 0), 'blue': (0, 0, 1),
                 'gray': (0.5, 0.5, 0.5), 'grey': (0.5, 0.5, 0.5), 'yellow': (1, 1, 0), 'orange': (1, 0.65, 0),
                 'purple': (0.5, 0, 0.5), 'navy': (0, 0, 0.5), 'silver': (0.75, 0.75, 0.75), 'lightgray': (0.83, 0.83, 0.83),
                 'lightgrey': (0.83, 0.83, 0.83), 'darkgray': (0.66, 0.66, 0.66), 'darkgrey': (0.66, 0.66, 0.66),
                 'crimson': (0.86, 0.08, 0.24), 'steelblue': (0.27, 0.51, 0.71), 'teal': (0, 0.5, 0.5),
                 'maroon': (0.5, 0, 0), 'olive': (0.5, 0.5, 0), 'lime': (0, 1, 0), 'aqua': (0, 1, 1), 'cyan': (0, 1, 1),
                 'fuchsia': (1, 0, 1), 'magenta': (1, 0, 1), 'gold': (1, 0.84, 0), 'brown': (0.65, 0.16, 0.16),
                 'pink': (1, 0.75, 0.8), 'darkred': (0.55, 0, 0), 'darkblue': (0, 0, 0.55), 'darkgreen': (0, 0.39, 0),
                 'lightblue': (0.68, 0.85, 0.9), 'lightgreen': (0.56, 0.93, 0.56), 'whitesmoke': (0.96, 0.96, 0.96),
                 'gainsboro': (0.86, 0.86, 0.86), 'slategray': (0.44, 0.5, 0.56), 'dimgray': (0.41, 0.41, 0.41),
                 'tomato': (1, 0.39, 0.28), 'firebrick': (0.7, 0.13, 0.13), 'royalblue': (0.25, 0.41, 0.88),
                 'navyblue': (0, 0, 0.5), 'indigo': (0.29, 0, 0.51), 'violet': (0.93, 0.51, 0.93), 'tan': (0.82, 0.71, 0.55),
                 'beige': (0.96, 0.96, 0.86), 'ivory': (1, 1, 0.94), 'khaki': (0.94, 0.9, 0.55), 'coral': (1, 0.5, 0.31),
                 'salmon': (0.98, 0.5, 0.45), 'orchid': (0.85, 0.44, 0.84), 'plum': (0.87, 0.63, 0.87), 'sienna': (0.63, 0.32, 0.18)}
_SVGPDF_INHERIT = ('fill', 'stroke', 'stroke-width', 'stroke-linecap', 'stroke-linejoin', 'stroke-dasharray',
                   'font-family', 'font-size', 'font-weight', 'font-style', 'fill-rule', 'fill-opacity',
                   'stroke-opacity', 'visibility', 'xml:space', 'text-anchor')


# WinAnsiEncoding, codes 32..255, by glyph name (the widths of an embedded font are given in this order)
_SVGPDF_WINANSI = 'space exclam quotedbl numbersign dollar percent ampersand quotesingle parenleft parenright asterisk plus comma hyphen period slash zero one two three four five six seven eight nine colon semicolon less equal greater question at A B C D E F G H I J K L M N O P Q R S T U V W X Y Z bracketleft backslash bracketright asciicircum underscore grave a b c d e f g h i j k l m n o p q r s t u v w x y z braceleft bar braceright asciitilde .notdef Euro .notdef quotesinglbase florin quotedblbase ellipsis dagger daggerdbl circumflex perthousand Scaron guilsinglleft OE .notdef Zcaron .notdef .notdef quoteleft quoteright quotedblleft quotedblright bullet endash emdash tilde trademark scaron guilsinglright oe .notdef zcaron Ydieresis space exclamdown cent sterling currency yen brokenbar section dieresis copyright ordfeminine guillemotleft logicalnot hyphen registered macron degree plusminus twosuperior threesuperior acute mu paragraph periodcentered cedilla onesuperior ordmasculine guillemotright onequarter onehalf threequarters questiondown Agrave Aacute Acircumflex Atilde Adieresis Aring AE Ccedilla Egrave Eacute Ecircumflex Edieresis Igrave Iacute Icircumflex Idieresis Eth Ntilde Ograve Oacute Ocircumflex Otilde Odieresis multiply Oslash Ugrave Uacute Ucircumflex Udieresis Yacute Thorn germandbls agrave aacute acircumflex atilde adieresis aring ae ccedilla egrave eacute ecircumflex edieresis igrave iacute icircumflex idieresis eth ntilde ograve oacute ocircumflex otilde odieresis divide oslash ugrave uacute ucircumflex udieresis yacute thorn ydieresis'.split()

# Where a font program for each standard font may be: URW base35 (fonts-urw-base35), its older gsfonts names, and
# TeX Live's URW copies. The first found is embedded, with its AFM widths; with none, the font is named only and
# the PDF reader draws it from its own copy (every reader has the standard 14).
_SVGPDF_FONT_FILES = {
    'Times-Roman': ('NimbusRoman-Regular', 'n021003l', 'utmr8a'), 'Times-Bold': ('NimbusRoman-Bold', 'n021004l', 'utmb8a'),
    'Times-Italic': ('NimbusRoman-Italic', 'n021023l', 'utmri8a'), 'Times-BoldItalic': ('NimbusRoman-BoldItalic', 'n021024l', 'utmbi8a'),
    'Helvetica': ('NimbusSans-Regular', 'n019003l', 'uhvr8a'), 'Helvetica-Bold': ('NimbusSans-Bold', 'n019004l', 'uhvb8a'),
    'Helvetica-Oblique': ('NimbusSans-Italic', 'n019023l', 'uhvro8a'), 'Helvetica-BoldOblique': ('NimbusSans-BoldItalic', 'n019024l', 'uhvbo8a'),
    'Courier': ('NimbusMonoPS-Regular', 'n022003l', 'ucrr8a'), 'Courier-Bold': ('NimbusMonoPS-Bold', 'n022004l', 'ucrb8a'),
    'Courier-Oblique': ('NimbusMonoPS-Italic', 'n022023l', 'ucrro8a'), 'Courier-BoldOblique': ('NimbusMonoPS-BoldItalic', 'n022024l', 'ucrbo8a'),
    'Symbol': ('StandardSymbolsPS', 's050000l', 'usyr'), 'ZapfDingbats': ('D050000L', 'd050000l', 'uzdr')}
_SVGPDF_FONT_DIRS = [os.environ.get('MDLOUT_TYPE1_DIR', ''), '/usr/share/fonts/type1/urw-base35',
                     os.path.expanduser('~/.local/share/fonts/urw-base35'), '/usr/share/fonts/type1/gsfonts',
                     '/usr/share/fonts/X11/Type1', '/usr/share/texlive/texmf-dist/fonts/type1/urw',
                     '/usr/share/texmf/fonts/type1/urw', '/usr/local/texlive/texmf-dist/fonts/type1/urw']


def _svgpdf_find_font(base):
    """(font program path, AFM path) for a standard font, or None"""
    stems = _SVGPDF_FONT_FILES.get(base, ())
    for d in _SVGPDF_FONT_DIRS:
        if not d or not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            fs = set(files)
            for stem in stems:
                for ext in ('.t1', '.pfb', '.pfa'):
                    if stem + ext in fs:
                        prog = os.path.join(root, stem + ext)
                        for afm in (os.path.join(root, stem + '.afm'), os.path.join(root.replace('/type1/', '/afm/'), stem + '.afm')):
                            if os.path.isfile(afm):
                                return prog, afm
            if root.count(os.sep) - d.count(os.sep) >= 2:
                _dirs[:] = []
    return None


def _svgpdf_afm(path):
    """an AFM file: its header values, widths by glyph name, widths by code"""
    head, by_name, by_code = {}, {}, {}
    letters = []     # the letters' boxes: the ascent and descent when the AFM gives none (URW's say 0)
    with open(path, encoding='latin-1') as f:
        for line in f:
            if line.startswith('C ') or line.startswith('CH '):
                parts = dict(p.strip().split(' ', 1) for p in line.split(';') if ' ' in p.strip())
                try:
                    w = float(parts.get('WX', '0').split()[0])
                    code = int(parts.get('C', '-1').split()[0]) if line.startswith('C ') else -1
                except ValueError:
                    continue
                n = parts.get('N', '').strip()
                if n:
                    by_name[n] = w
                    if len(n) == 1 and n.isalpha() and 'B' in parts:
                        try:
                            letters.append([float(v) for v in parts['B'].split()[:4]])
                        except ValueError:
                            pass
                if code >= 0:
                    by_code[code] = w
            else:
                k, _, v = line.strip().partition(' ')
                if k and k not in head:
                    head[k] = v
    if letters:
        head['_ascent'] = max(b[3] for b in letters)
        head['_descent'] = min(b[1] for b in letters)
    return head, by_name, by_code


def _svgpdf_type1(path):
    """a Type 1 font program (PFA or PFB) as (cleartext + binary + trailer bytes, Length1, Length2, Length3)"""
    data = open(path, 'rb').read()
    if data[:1] == b'\x80':
        parts, pos = [], 0
        while pos < len(data) and data[pos] == 0x80 and data[pos + 1] in (1, 2):
            n = int.from_bytes(data[pos + 2:pos + 6], 'little')
            parts.append((data[pos + 1], data[pos + 6:pos + 6 + n]))
            pos += 6 + n
        clear = b''.join(b for t, b in parts[:1])
        binary = b''.join(b for t, b in parts if t == 2)
        trailer = b''.join(b for t, b in parts[2:] if t == 1)
        return clear + binary + trailer, len(clear), len(binary), len(trailer)
    i = data.find(b'eexec')
    if i < 0:
        raise ValueError('no eexec')
    l1 = i + 5
    while l1 < len(data) and data[l1:l1 + 1] in (b'\r', b'\n', b' ', b'\t'):
        l1 += 1
    z = data.find(b'0' * 64, l1)
    if z < 0:
        z = len(data)
    binary = data[l1:z]
    if re.fullmatch(rb'[0-9A-Fa-f\s]+', binary[:256] or b'x'):          # hex eexec: as binary
        binary = bytes.fromhex(re.sub(rb'\s', b'', binary).decode('ascii'))
    return data[:l1] + binary + data[z:], l1, len(binary), len(data) - z


def _svgpdf_table(s):
    return {int(a, 16): int(b, 16) for a, b in (p.split(':') for p in s.split())}


class _SvgPdf:
    """One PDF from a list of SVG page documents (Lout's -G output, split by page)."""

    def __init__(self):
        self.objs = []          # bytes of each object, index + 1 = object number
        self.fonts = {}         # base font name -> resource name
        self.font_objs = {}
        self.images = {}        # key -> (resource name, object number)
        self.gstates = {}       # (ca, CA) -> resource name
        self.pages = []
        self.missing = 0
        self.missing_chars = set()
        self.embedded, self.unembedded = set(), set()
        self.skipped = {}
        self.symbol = _svgpdf_table(_SVGPDF_SYMBOL)
        self.base_dir = '.'
        self.ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)   # SVG user space -> PDF page space, for the links' boxes
        self.page_links = []    # this page's link sources: (href, (x0, y0, x1, y1)) in PDF page space
        self.dests = {}         # link target id -> (page index, x, y) in PDF page space

    # -- objects ---------------------------------------------------------
    def obj(self, data):
        self.objs.append(data if isinstance(data, bytes) else data.encode('latin-1'))
        return len(self.objs)

    def stream(self, head, data, compress=True):
        if compress:
            data = zlib.compress(data, 6)
            head = head + ' /Filter /FlateDecode'
        return self.obj(('<< %s /Length %d >>\nstream\n' % (head, len(data))).encode('latin-1') + data + b'\nendstream')

    def font(self, base):
        if base not in self.fonts:
            name = 'F%d' % (len(self.fonts) + 1)
            if base in ('Symbol', 'ZapfDingbats'):
                enc = ''
            else:
                diffs = ' '.join('/' + n for _, n in _SVGPDF_TEXT_EXTRA)
                enc = ' /Encoding << /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [16 %s] >>' % diffs
            extra = self.embed(base)
            self.font_objs[name] = self.obj('<< /Type /Font /Subtype /Type1 /BaseFont /%s%s%s >>' % (base, enc, extra))
            self.fonts[base] = name
        return self.fonts[base]

    def embed(self, base):
        """the font program of a standard font, when one is on this machine: /FirstChar ... /FontDescriptor"""
        found = _svgpdf_find_font(base)
        if not found:
            self.unembedded.add(base)
            return ''
        try:
            prog, l1, l2, l3 = _svgpdf_type1(found[0])
            head, by_name, by_code = _svgpdf_afm(found[1])
        except Exception:      # noqa: BLE001 -- an unreadable font file: named only, like no file
            self.unembedded.add(base)
            return ''
        symbolic = base in ('Symbol', 'ZapfDingbats')
        if symbolic:
            widths = [by_code.get(c, 0) for c in range(32, 256)]
        else:
            names = list(_SVGPDF_WINANSI)
            widths = [by_name.get(n, by_name.get('space', 250) if n == 'space' else 0) for n in names]
            extra = [by_name.get(n, 0) for _, n in _SVGPDF_TEXT_EXTRA]
        bbox = self.nums(head.get('FontBBox', '0 0 1000 1000'))
        flags = (4 if symbolic else 32) | (1 if base.startswith('Courier') else 0) | (2 if base.startswith('Times') else 0) \
            | (64 if ('Italic' in base or 'Oblique' in base) else 0)
        ascent = self.num(head.get('Ascender')) or head.get('_ascent') or bbox[3]
        descent = self.num(head.get('Descender')) or head.get('_descent') or bbox[1]
        ff = self.stream('/Length1 %d /Length2 %d /Length3 %d' % (l1, l2, l3), prog)
        desc = self.obj('<< /Type /FontDescriptor /FontName /%s /Flags %d /FontBBox [%s] /ItalicAngle %s /Ascent %s /Descent %s '
                        '/CapHeight %s /StemV %s /FontFile %d 0 R >>'
                        % (base, flags, ' '.join('%g' % v for v in bbox), head.get('ItalicAngle', '0').split()[0] or '0',
                           '%g' % ascent, '%g' % descent, '%g' % (self.num(head.get('CapHeight')) or bbox[3]),
                           '%g' % (self.num(head.get('StdVW')) or 80), ff))
        self.embedded.add(base)
        if symbolic:
            return ' /FirstChar 32 /LastChar 255 /Widths [%s] /FontDescriptor %d 0 R' % (' '.join('%g' % w for w in widths), desc)
        first = 16
        allw = extra + [0] * (32 - 16 - len(extra)) + widths
        return ' /FirstChar %d /LastChar 255 /Widths [%s] /FontDescriptor %d 0 R' % (first, ' '.join('%g' % w for w in allw), desc)

    def gstate(self, ca, CA):
        key = (round(ca, 3), round(CA, 3))
        if key not in self.gstates:
            self.gstates[key] = ('GS%d' % (len(self.gstates) + 1), self.obj('<< /Type /ExtGState /ca %.3f /CA %.3f >>' % key))
        return self.gstates[key][0]

    # -- parsing helpers -------------------------------------------------
    @staticmethod
    def num(v, default=0.0):
        if v is None:
            return default
        m = re.match(r'\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*(pt|px|mm|cm|in|%)?', str(v))
        if not m:
            return default
        n = float(m.group(1))
        return n * {'mm': 72 / 25.4, 'cm': 72 / 2.54, 'in': 72.0}.get(m.group(2), 1.0)

    @staticmethod
    def nums(v):
        return [float(x) for x in re.findall(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', v or '')]

    def colour(self, v, defs):
        v = (v or '').strip()
        if not v or v == 'none' or v == 'transparent':
            return None
        if v in ('currentColor', 'inherit'):
            return (0.0, 0.0, 0.0)
        if v.startswith('url('):
            m = re.match(r'url\(\s*#([^)\s]+)\s*\)', v)
            pat = defs.get(m.group(1)) if m else None
            base = (0.0, 0.0, 0.0)
            if pat is not None:
                for e in pat.iter():
                    c = e.get('fill') or e.get('stroke')
                    if c and c not in ('none',) and not c.startswith('url('):
                        base = self.colour(c, {}) or base
                        break
                    stop = e.get('stop-color')
                    if stop:
                        base = self.colour(stop, {}) or base
                        break
            return tuple(0.5 + 0.5 * x for x in base)    # a texture or gradient: a tint of its colour
        if v.startswith('#'):
            h = v[1:]
            if len(h) == 3:
                h = ''.join(c * 2 for c in h)
            try:
                return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
            except ValueError:
                return (0.0, 0.0, 0.0)
        m = re.match(r'rgba?\(([^)]*)\)', v)
        if m:
            parts = [p.strip() for p in m.group(1).split(',')]
            out = []
            for p in parts[:3]:
                out.append(float(p[:-1]) / 100.0 if p.endswith('%') else float(p) / 255.0)
            return tuple(max(0.0, min(1.0, x)) for x in out)
        return _SVGPDF_NAMED.get(v.lower(), (0.0, 0.0, 0.0))

    def transform(self, v):
        """an SVG transform list as one PDF matrix"""
        out = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        for name, args in re.findall(r'([a-zA-Z]+)\s*\(([^)]*)\)', v or ''):
            a = self.nums(args)
            m = None
            if name == 'matrix' and len(a) == 6:
                m = tuple(a)
            elif name == 'translate' and a:
                m = (1, 0, 0, 1, a[0], a[1] if len(a) > 1 else 0)
            elif name == 'scale' and a:
                m = (a[0], 0, 0, a[1] if len(a) > 1 else a[0], 0, 0)
            elif name == 'rotate' and a:
                t = math.radians(a[0])
                c, s = math.cos(t), math.sin(t)
                m = (c, s, -s, c, 0, 0)
                if len(a) == 3:
                    cx, cy = a[1], a[2]
                    m = _svgpdf_mul(_svgpdf_mul((1, 0, 0, 1, cx, cy), m), (1, 0, 0, 1, -cx, -cy))
            elif name == 'skewX' and a:
                m = (1, 0, math.tan(math.radians(a[0])), 1, 0, 0)
            elif name == 'skewY' and a:
                m = (1, math.tan(math.radians(a[0])), 0, 1, 0, 0)
            if m:
                out = _svgpdf_mul(out, m)
        return out

    # -- path data -------------------------------------------------------
    def path_ops(self, d):
        toks = re.findall(r'[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', d or '')
        ops, i, cmd = [], 0, None
        x = y = sx = sy = 0.0
        lc = lq = None       # last control points, for S and T
        def f(n):
            return '%.3f' % n
        while i < len(toks):
            t = toks[i]
            if re.match(r'[A-Za-z]', t):
                cmd = t
                i += 1
                if cmd in 'Zz':
                    ops.append('h')
                    x, y = sx, sy
                    lc = lq = None
                    continue
            if cmd is None:
                break
            rel = cmd.islower()
            C = cmd.upper()
            need = {'M': 2, 'L': 2, 'H': 1, 'V': 1, 'C': 6, 'S': 4, 'Q': 4, 'T': 2, 'A': 7}[C]
            a = toks[i:i + need]
            if len(a) < need or any(re.match(r'[A-Za-z]', q) for q in a):
                break
            a = [float(q) for q in a]
            i += need
            if C == 'M':
                x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                sx, sy = x, y
                ops.append('%s %s m' % (f(x), f(y)))
                cmd = 'l' if rel else 'L'
                lc = lq = None
            elif C in 'LHV':
                if C == 'L':
                    x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                elif C == 'H':
                    x = x + a[0] if rel else a[0]
                else:
                    y = y + a[0] if rel else a[0]
                ops.append('%s %s l' % (f(x), f(y)))
                lc = lq = None
            elif C in 'CS':
                if C == 'C':
                    p = [a[0], a[1], a[2], a[3], a[4], a[5]]
                    if rel:
                        p = [p[0] + x, p[1] + y, p[2] + x, p[3] + y, p[4] + x, p[5] + y]
                else:
                    c1 = (2 * x - lc[0], 2 * y - lc[1]) if lc else (x, y)
                    q = [a[0], a[1], a[2], a[3]]
                    if rel:
                        q = [q[0] + x, q[1] + y, q[2] + x, q[3] + y]
                    p = [c1[0], c1[1]] + q
                ops.append('%s %s %s %s %s %s c' % tuple(f(n) for n in p))
                lc = (p[2], p[3])
                x, y = p[4], p[5]
                lq = None
            elif C in 'QT':
                if C == 'Q':
                    q = [a[0], a[1], a[2], a[3]]
                    if rel:
                        q = [q[0] + x, q[1] + y, q[2] + x, q[3] + y]
                else:
                    c = (2 * x - lq[0], 2 * y - lq[1]) if lq else (x, y)
                    e = (a[0] + x, a[1] + y) if rel else (a[0], a[1])
                    q = [c[0], c[1], e[0], e[1]]
                c1 = (x + 2 / 3 * (q[0] - x), y + 2 / 3 * (q[1] - y))
                c2 = (q[2] + 2 / 3 * (q[0] - q[2]), q[3] + 2 / 3 * (q[1] - q[3]))
                ops.append('%s %s %s %s %s %s c' % tuple(f(n) for n in (c1[0], c1[1], c2[0], c2[1], q[2], q[3])))
                lq = (q[0], q[1])
                x, y = q[2], q[3]
                lc = None
            else:   # A
                ex, ey = (x + a[5], y + a[6]) if rel else (a[5], a[6])
                for seg in _svgpdf_arc(x, y, a[0], a[1], a[2], int(a[3]), int(a[4]), ex, ey):
                    ops.append('%s %s %s %s %s %s c' % tuple(f(n) for n in seg))
                x, y = ex, ey
                lc = lq = None
        return ops

    # -- drawing ---------------------------------------------------------
    def style(self, e, parent):
        st = dict(parent)
        for k in _SVGPDF_INHERIT:
            v = e.get(k)
            if v is not None and v != 'inherit':
                st[k] = v
        sp = e.get('{http://www.w3.org/XML/1998/namespace}space')
        if sp:
            st['xml:space'] = sp
        for decl in (e.get('style') or '').split(';'):
            if ':' in decl:
                k, v = decl.split(':', 1)
                k, v = k.strip(), v.strip()
                if k in _SVGPDF_INHERIT or k in ('opacity', 'display'):
                    st[k] = v
        return st

    def paint(self, out, st, defs, closed_ops):
        if not closed_ops:
            return
        fill = self.colour(st.get('fill', 'black'), defs)
        stroke = self.colour(st.get('stroke', 'none'), defs)
        if fill is None and stroke is None:
            return
        out.append('q')
        fo = self.num(st.get('fill-opacity'), 1.0) * self.num(st.get('opacity'), 1.0)
        so = self.num(st.get('stroke-opacity'), 1.0) * self.num(st.get('opacity'), 1.0)
        if fo < 1 or so < 1:
            out.append('/%s gs' % self.gstate(fo, so))
        if fill is not None:
            out.append('%.3f %.3f %.3f rg' % fill)
        if stroke is not None:
            out.append('%.3f %.3f %.3f RG' % stroke)
            out.append('%.3f w' % self.num(st.get('stroke-width'), 1.0))
            out.append('%d J' % {'butt': 0, 'round': 1, 'square': 2}.get(st.get('stroke-linecap', 'butt'), 0))
            out.append('%d j' % {'miter': 0, 'round': 1, 'bevel': 2}.get(st.get('stroke-linejoin', 'miter'), 0))
            dash = st.get('stroke-dasharray')
            if dash and dash != 'none':
                ds = self.nums(dash)
                if ds and any(ds):
                    out.append('[%s] 0 d' % ' '.join('%.3f' % n for n in ds))
        out.extend(closed_ops)
        evenodd = st.get('fill-rule') == 'evenodd'
        if fill is not None and stroke is not None:
            out.append('B*' if evenodd else 'B')
        elif fill is not None:
            out.append('f*' if evenodd else 'f')
        else:
            out.append('S')
        out.append('Q')

    def shape_ops(self, tag, e):
        n = self.num
        if tag == 'path':
            return self.path_ops(e.get('d'))
        if tag == 'rect':
            x, y, w, h = n(e.get('x')), n(e.get('y')), n(e.get('width')), n(e.get('height'))
            if w <= 0 or h <= 0:
                return []
            return ['%.3f %.3f %.3f %.3f re' % (x, y, w, h)]
        if tag in ('circle', 'ellipse'):
            cx, cy = n(e.get('cx')), n(e.get('cy'))
            rx = n(e.get('r')) if tag == 'circle' else n(e.get('rx'))
            ry = n(e.get('r')) if tag == 'circle' else n(e.get('ry'))
            if rx <= 0 or ry <= 0:
                return []
            k = 0.5522847498
            return ['%.3f %.3f m' % (cx + rx, cy),
                    '%.3f %.3f %.3f %.3f %.3f %.3f c' % (cx + rx, cy + k * ry, cx + k * rx, cy + ry, cx, cy + ry),
                    '%.3f %.3f %.3f %.3f %.3f %.3f c' % (cx - k * rx, cy + ry, cx - rx, cy + k * ry, cx - rx, cy),
                    '%.3f %.3f %.3f %.3f %.3f %.3f c' % (cx - rx, cy - k * ry, cx - k * rx, cy - ry, cx, cy - ry),
                    '%.3f %.3f %.3f %.3f %.3f %.3f c' % (cx + k * rx, cy - ry, cx + rx, cy - k * ry, cx + rx, cy), 'h']
        if tag == 'line':
            return ['%.3f %.3f m' % (n(e.get('x1')), n(e.get('y1'))), '%.3f %.3f l' % (n(e.get('x2')), n(e.get('y2')))]
        if tag in ('polyline', 'polygon'):
            p = self.nums(e.get('points'))
            if len(p) < 4:
                return []
            ops = ['%.3f %.3f m' % (p[0], p[1])] + ['%.3f %.3f l' % (p[i], p[i + 1]) for i in range(2, len(p) - 1, 2)]
            return ops + (['h'] if tag == 'polygon' else [])
        return []

    def pdf_font(self, st):
        fam = (st.get('font-family') or 'Times').split(',')[0].strip().strip('\'"').lower()
        w = (st.get('font-weight') or 'normal').strip().lower()
        bold = w in ('bold', 'bolder') or (w.isdigit() and int(w) >= 600)
        it = (st.get('font-style') or 'normal').strip().lower() in ('italic', 'oblique')
        if 'symbol' in fam:
            return 'Symbol'
        if 'dingbat' in fam:
            return 'ZapfDingbats'
        if 'courier' in fam or 'mono' in fam:
            base, style = 'Courier', ('Bold' if bold else '') + ('Oblique' if it else '')
        elif any(k in fam for k in ('helvetica', 'arial', 'sans', 'avantgarde', 'optima', 'gill', 'verdana', 'futura')):
            base, style = 'Helvetica', ('Bold' if bold else '') + ('Oblique' if it else '')
        else:
            base, style = 'Times', ('Bold' if bold else '') + ('Italic' if it else '')
            if not style:
                style = 'Roman'
        return base + ('-' + style if style else '')

    def encode_runs(self, text, base):
        """split text into (font, bytes) runs: the text font where it has the glyph, else Symbol, else ZapfDingbats"""
        runs = []
        # ligatures the standard fonts lack, as their letters (fi and fl they have)
        text = text.replace('\ufb00', 'ff').replace('\ufb03', 'ffi').replace('\ufb04', 'ffl').replace('\ufb05', 'st').replace('\ufb06', 'st')
        for ch in text:
            u = ord(ch)
            if base in ('Symbol', 'ZapfDingbats'):
                table = self.symbol if base == 'Symbol' else _SVGPDF_DINGBATS
                fnt, b = (base, table[u]) if u in table else (None, None)
            else:
                fnt, b = None, None
                if u in _SVGPDF_EXTRA_CODE:
                    fnt, b = base, _SVGPDF_EXTRA_CODE[u]
                else:
                    try:
                        bb = ch.encode('cp1252')
                        if bb[0] >= 32:
                            fnt, b = base, bb[0]
                    except UnicodeEncodeError:
                        pass
            if fnt is None:
                if u in self.symbol:
                    fnt, b = 'Symbol', self.symbol[u]
                elif u in _SVGPDF_DINGBATS:
                    fnt, b = 'ZapfDingbats', _SVGPDF_DINGBATS[u]
                else:
                    self.missing += 1
                    self.missing_chars.add(ch)
                    fnt, b = base if base not in ('Symbol', 'ZapfDingbats') else 'Times-Roman', 63
            if runs and runs[-1][0] == fnt:
                runs[-1][1].append(b)
            else:
                runs.append((fnt, bytearray([b])))
        return runs

    @staticmethod
    def pdfstr(b):
        return '(' + bytes(b).decode('latin-1').replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)').replace('\r', '\\r') + ')'

    def text(self, out, e, st, defs, ids):
        """a <text>: its own text and its tspans, placed by x/y, dx/dy; no glyph widths are needed"""
        items = []     # (kind, value): ('abs', (x, y)), ('dx', n), ('dy', n), ('str', text, style)
        def walk(node, nst, first):
            xs, ys = self.nums(node.get('x')), self.nums(node.get('y'))
            if xs or ys:
                items.append(('abs', (xs[0] if xs else None, ys[0] if ys else None)))
            dxs, dys = self.nums(node.get('dx')), self.nums(node.get('dy'))
            txt = node.text or ''
            if node.tag.endswith('textPath'):
                ref = node.get('href') or node.get('{http://www.w3.org/1999/xlink}href') or ''
                p = ids.get(ref.lstrip('#'))
                if p is not None:
                    m = re.search(r'[Mm]\s*([-+\d.eE]+)[\s,]+([-+\d.eE]+)', p.get('d') or '')
                    if m:
                        items.append(('abs', (float(m.group(1)), float(m.group(2)))))
            if dys:
                items.append(('dy', dys[0]))
            if len(dxs) > 1 and txt:
                for k, ch in enumerate(txt):
                    if k < len(dxs) and dxs[k]:
                        items.append(('dx', dxs[k]))
                    items.append(('str', ch, nst))
            else:
                if dxs and dxs[0]:
                    items.append(('dx', dxs[0]))
                if txt:
                    items.append(('str', txt, nst))
            for c in node:
                tag = c.tag.split('}')[-1]
                if tag in ('tspan', 'textPath', 'a'):
                    walk(c, self.style(c, nst), False)
                if c.tail:
                    items.append(('str', c.tail, nst))
        walk(e, st, True)
        fill = self.colour(st.get('fill', 'black'), defs)
        if fill is None:
            return
        out.append('BT')
        cur_font, cur_size, cur_fill, rise = None, None, None, 0.0
        x0 = y0 = 0.0
        tj = []
        def flush():
            if tj:
                out.append('[%s] TJ' % ' '.join(tj))
                del tj[:]
        out.append('1 0 0 -1 0 0 Tm')
        for it in items:
            if it[0] == 'abs':
                flush()
                x0 = it[1][0] if it[1][0] is not None else x0
                y0 = it[1][1] if it[1][1] is not None else y0
                out.append('1 0 0 -1 %.3f %.3f Tm' % (x0, y0))
            elif it[0] == 'dx':
                size = cur_size or self.num(st.get('font-size'), 12.0)
                tj.append('%.2f' % (-it[1] * 1000.0 / size))
            elif it[0] == 'dy':
                flush()
                rise -= it[1]
                out.append('%.3f Ts' % rise)
            else:
                s = it[1]
                nst = it[2]
                if nst.get('xml:space') != 'preserve':
                    s = re.sub(r'[\r\n]', '', s).replace('\t', ' ')
                    s = re.sub(r' {2,}', ' ', s)
                if not s:
                    continue
                size = self.num(nst.get('font-size'), 12.0)
                col = self.colour(nst.get('fill', 'black'), defs) or fill
                if col != cur_fill:
                    flush()
                    out.append('%.3f %.3f %.3f rg' % col)
                    cur_fill = col
                for fnt, b in self.encode_runs(s, self.pdf_font(nst)):
                    if (fnt, size) != (cur_font, cur_size):
                        flush()
                        out.append('/%s %.3f Tf' % (self.font(fnt), size))
                        cur_font, cur_size = fnt, size
                    tj.append(self.pdfstr(b))
        flush()
        out.append('ET')

    def image(self, out, e):
        href = e.get('href') or e.get('{http://www.w3.org/1999/xlink}href') or ''
        x, y, w, h = (self.num(e.get(k)) for k in ('x', 'y', 'width', 'height'))
        if w <= 0 or h <= 0 or not href:
            return
        if href not in self.images:
            try:
                data = _svgpdf_load(href, self.base_dir)
                obj = self.image_obj(data)
            except Exception as ex:   # an image that cannot be read is left out, and said
                self.skipped['image (%s)' % ex.__class__.__name__] = self.skipped.get('image (%s)' % ex.__class__.__name__, 0) + 1
                obj = None
            self.images[href] = ('Im%d' % (len(self.images) + 1), obj)
        name, obj = self.images[href]
        if obj is None:
            return
        out.append('q %.3f 0 0 %.3f %.3f %.3f cm /%s Do Q' % (w, -h, x, y + h, name))

    def image_obj(self, data):
        if data[:2] == b'\xff\xd8':
            i, w, h, comps = 2, 0, 0, 3
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                seglen = int.from_bytes(data[i + 2:i + 4], 'big')
                if marker in (0xC0, 0xC1, 0xC2):
                    h = int.from_bytes(data[i + 5:i + 7], 'big')
                    w = int.from_bytes(data[i + 7:i + 9], 'big')
                    comps = data[i + 9]
                    break
                i += 2 + seglen
            cs = {1: '/DeviceGray', 3: '/DeviceRGB', 4: '/DeviceCMYK'}.get(comps, '/DeviceRGB')
            return self.stream('/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s /BitsPerComponent 8 /Filter /DCTDecode'
                               % (w, h, cs), data, compress=False)
        if data[:8] == b'\x89PNG\r\n\x1a\n':
            w, h, depth, ctype, rows, plte = _svgpdf_png(data)
            ncol = {0: 1, 2: 3, 3: 1, 4: 1, 6: 3}[ctype]
            smask = ''
            if ctype in (4, 6):
                colour, alpha = bytearray(), bytearray()
                step = ncol + 1
                for r in rows:
                    for k in range(0, len(r), step):
                        colour += r[k:k + ncol]
                        alpha.append(r[k + ncol])
                sm = self.stream('/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray /BitsPerComponent 8' % (w, h), bytes(alpha))
                smask = ' /SMask %d 0 R' % sm
                raw = bytes(colour)
            else:
                raw = b''.join(rows)
            if ctype == 3:
                cs = '[/Indexed /DeviceRGB %d <%s>]' % (len(plte) // 3 - 1, plte.hex())
            else:
                cs = '/DeviceGray' if ncol == 1 else '/DeviceRGB'
            return self.stream('/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace %s /BitsPerComponent %d%s'
                               % (w, h, cs, depth if ctype == 3 else 8, smask), raw)
        raise ValueError('not a JPEG or PNG')

    def draw(self, out, e, st, defs, ids, flip=False):
        tag = e.tag.split('}')[-1]
        if tag in ('defs', 'pattern', 'clipPath', 'mask', 'style', 'title', 'desc', 'metadata', 'linearGradient',
                   'radialGradient', 'symbol', 'marker', 'script'):
            return
        if e.get('display') == 'none':
            return
        st = self.style(e, st)
        if st.get('display') == 'none' or st.get('visibility') == 'hidden':
            return
        tr = e.get('transform')
        if tag == 'svg' and e is not self.root and not getattr(self, 'draw_raw_svg', False):
            # an SVG passed through (```svg): the PostScript route leaves it out too, and Lout kept no room for it
            self.skipped['raw SVG block'] = self.skipped.get('raw SVG block', 0) + 1
            return
        if tag == 'svg' and e is not self.root:
            m = self.transform('translate(%s,%s)' % (self.num(e.get('x')), self.num(e.get('y'))))
            vb = self.nums(e.get('viewBox'))
            if len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
                w, h = self.num(e.get('width'), vb[2]), self.num(e.get('height'), vb[3])
                m = _svgpdf_mul(m, (w / vb[2], 0, 0, h / vb[3], -vb[0] * w / vb[2], -vb[1] * h / vb[3]))
            if flip:
                # an SVG passed through inside Lout's y-up page frame: drawn upright in the box Lout made for it
                m = _svgpdf_mul((1, 0, 0, -1, 0, self.num(e.get('height'), vb[3] if len(vb) == 4 else 0)), m)
            out.append('q %s cm' % ' '.join('%.6f' % v for v in m))
            for c in e:
                self.draw(out, c, st, defs, ids, False)
            out.append('Q')
            return
        pushed = False
        saved_ctm = self.ctm
        if tr:
            tm = self.transform(tr)
            out.append('q %s cm' % ' '.join('%.6f' % v for v in tm))
            pushed = True
            self.ctm = _svgpdf_mul(self.ctm, tm)
            if tm[0] * tm[3] - tm[1] * tm[2] < 0:
                flip = not flip
        if tag == 'a':
            self.link(e)
        if tag in ('g', 'a', 'switch') or (tag == 'svg' and e is self.root):
            for c in e:
                self.draw(out, c, st, defs, ids, flip)
        elif tag == 'text':
            self.text(out, e, st, defs, ids)
        elif tag == 'image':
            self.image(out, e)
        elif tag == 'use':
            ref = (e.get('href') or e.get('{http://www.w3.org/1999/xlink}href') or '').lstrip('#')
            target = ids.get(ref)
            if target is not None:
                out.append('q 1 0 0 1 %.3f %.3f cm' % (self.num(e.get('x')), self.num(e.get('y'))))
                if target.tag.split('}')[-1] == 'symbol':
                    for c in target:
                        self.draw(out, c, st, defs, ids)
                else:
                    self.draw(out, target, st, defs, ids)
                out.append('Q')
        elif tag in ('path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon'):
            ops = self.shape_ops(tag, e)
            if tag in ('line', 'polyline'):
                st = dict(st, fill='none') if tag == 'line' else st
            self.paint(out, st, defs, ops)
        else:
            self.skipped[tag] = self.skipped.get(tag, 0) + 1
        if pushed:
            out.append('Q')
        self.ctm = saved_ctm

    def link(self, e):
        """Lout's link source (<a href><rect/></a>) or target (<a id><rect/></a>): recorded in page space"""
        rect = next((c for c in e if c.tag.split('}')[-1] == 'rect'), None)
        if rect is None:
            return
        n = self.num
        x, y, w, h = n(rect.get('x')), n(rect.get('y')), n(rect.get('width')), n(rect.get('height'))
        a, b, c, d, ex, fy = self.ctm
        pts = [(a * px + c * py + ex, b * px + d * py + fy) for px, py in ((x, y), (x + w, y), (x, y + h), (x + w, y + h))]
        href = e.get('{http://www.w3.org/1999/xlink}href') or e.get('href')
        if href:
            if w > 0 and h > 0:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                self.page_links.append((href, (min(xs), min(ys), max(xs), max(ys))))
        elif e.get('id'):
            self.dests[e.get('id')] = (len(self.pages), pts[0][0], pts[0][1])

    def page(self, svg_text):
        svg_text = re.sub(r'&nbsp;', '&#160;', svg_text)
        root = ET.fromstring(svg_text)
        self.root = root
        ids, defs = {}, {}
        for el in root.iter():
            i = el.get('id')
            if i:
                ids[i] = el
                if el.tag.split('}')[-1] in ('pattern', 'linearGradient', 'radialGradient'):
                    defs[i] = el
        vb = self.nums(root.get('viewBox'))
        W = self.num(root.get('width'), vb[2] if len(vb) == 4 else 612.0)
        H = self.num(root.get('height'), vb[3] if len(vb) == 4 else 792.0)
        if len(vb) != 4 or vb[2] <= 0 or vb[3] <= 0:
            vb = [0.0, 0.0, W, H]
        sx, sy = W / vb[2], H / vb[3]
        self.ctm = (sx, 0.0, 0.0, -sy, -vb[0] * sx, H + vb[1] * sy)
        self.page_links = []
        out = ['%.6f 0 0 %.6f %.6f %.6f cm' % (sx, -sy, -vb[0] * sx, H + vb[1] * sy)]
        self.draw(out, root, {'fill': 'black'}, defs, ids)
        content = self.stream('', '\n'.join(out).encode('latin-1'))
        self.pages.append((W, H, content, self.page_links))

    def write(self, path):
        res = '<< /Font << %s >> /XObject << %s >> /ExtGState << %s >> >>' % (
            ' '.join('/%s %d 0 R' % (n, o) for n, o in self.font_objs.items()),
            ' '.join('/%s %d 0 R' % (n, o) for n, o in self.images.values() if o),
            ' '.join('/%s %d 0 R' % (n, o) for n, o in self.gstates.values()))
        pages_num = len(self.objs) + 1
        self.obj('')    # placeholder for the page tree
        kids = [self.obj('') for _ in self.pages]     # page objects, filled once their links are made
        for k, (W, H, content, links) in enumerate(self.pages):
            annots = []
            for href, (x0, y0, x1, y1) in links:
                box = '/Type /Annot /Subtype /Link /Rect [%.3f %.3f %.3f %.3f] /Border [0 0 0]' % (x0, y0, x1, y1)
                if href.startswith('#'):
                    dest = self.dests.get(href[1:])
                    if dest is None:
                        continue
                    pg, dx, dy = dest
                    annots.append(self.obj('<< %s /Dest [%d 0 R /XYZ %.3f %.3f null] >>' % (box, kids[pg], dx, dy)))
                else:
                    uri = href.encode('latin-1', 'replace')
                    annots.append(self.obj('<< %s /A << /S /URI /URI %s >> >>' % (box, self.pdfstr(uri))))
            self.objs[kids[k] - 1] = ('<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.3f %.3f] /Resources %s /Contents %d 0 R%s >>'
                                      % (pages_num, W, H, res, content,
                                         ' /Annots [%s]' % ' '.join('%d 0 R' % a for a in annots) if annots else '')).encode('latin-1')
        self.objs[pages_num - 1] = ('<< /Type /Pages /Kids [%s] /Count %d >>' % (' '.join('%d 0 R' % k for k in kids), len(kids))).encode('latin-1')
        cat = self.obj('<< /Type /Catalog /Pages %d 0 R >>' % pages_num)
        info = self.obj('<< /Producer (mdlout: Lout SVG pages, no Ghostscript) >>')
        buf = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
        offs = []
        for i, data in enumerate(self.objs, 1):
            offs.append(len(buf))
            buf += ('%d 0 obj\n' % i).encode() + data + b'\nendobj\n'
        xref = len(buf)
        buf += ('xref\n0 %d\n0000000000 65535 f \n' % (len(self.objs) + 1)).encode()
        for o in offs:
            buf += ('%010d 00000 n \n' % o).encode()
        buf += ('trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(self.objs) + 1, cat, info, xref)).encode()
        with open(path, 'wb') as f:
            f.write(buf)


def _svgpdf_mul(m1, m2):
    """m1 then... as PDF does it: the matrix of applying m2 first, then m1"""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (a1 * a2 + c1 * b2, b1 * a2 + d1 * b2, a1 * c2 + c1 * d2, b1 * c2 + d1 * d2,
            a1 * e2 + c1 * f2 + e1, b1 * e2 + d1 * f2 + f1)


def _svgpdf_arc(x1, y1, rx, ry, phi, large, sweep, x2, y2):
    """an SVG elliptical arc as cubic Bezier segments (the endpoint-to-centre conversion of the SVG spec)"""
    if (x1, y1) == (x2, y2):
        return []
    rx, ry = abs(rx), abs(ry)
    if rx == 0 or ry == 0:
        return [(x1, y1, x2, y2, x2, y2)]
    p = math.radians(phi)
    cp, sp = math.cos(p), math.sin(p)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p, y1p = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1p / rx) ** 2 + (y1p / ry) ** 2
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    co = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        co = -co
    cxp, cyp = co * rx * y1p / ry, -co * ry * x1p / rx
    cx, cy = cp * cxp - sp * cyp + (x1 + x2) / 2, sp * cxp + cp * cyp + (y1 + y2) / 2
    def ang(ux, uy, vx, vy):
        a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        return a
    t1 = ang(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = ang((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = max(1, int(math.ceil(abs(dt) / (math.pi / 2) - 1e-9)))
    d = dt / n
    k = 4 / 3 * math.tan(d / 4)
    segs = []
    t = t1
    for _ in range(n):
        c1, s1, c2, s2 = math.cos(t), math.sin(t), math.cos(t + d), math.sin(t + d)
        pts = [(c1 - k * s1, s1 + k * c1), (c2 + k * s2, s2 - k * c2), (c2, s2)]
        seg = []
        for ux, uy in pts:
            ux, uy = ux * rx, uy * ry
            seg += [cp * ux - sp * uy + cx, sp * ux + cp * uy + cy]
        segs.append(tuple(seg))
        t += d
    return segs


def _svgpdf_load(href, base_dir):
    if href.startswith('data:'):
        head, _, body = href.partition(',')
        return base64.b64decode(body) if ';base64' in head else urllib.parse.unquote_to_bytes(body)
    path = href[7:] if href.startswith('file://') else href
    if not os.path.isabs(path):
        path = os.path.join(base_dir, path)
    with open(path, 'rb') as f:
        return f.read()


def _svgpdf_png(data):
    """a PNG's size, depth, colour type, its rows unfiltered, and its palette"""
    pos, idat, plte = 8, bytearray(), b''
    w = h = depth = ctype = interlace = 0
    while pos < len(data):
        n = int.from_bytes(data[pos:pos + 4], 'big')
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + n]
        if kind == b'IHDR':
            w, h = int.from_bytes(body[0:4], 'big'), int.from_bytes(body[4:8], 'big')
            depth, ctype, interlace = body[8], body[9], body[12]
        elif kind == b'PLTE':
            plte = body
        elif kind == b'IDAT':
            idat += body
        pos += 12 + n
    if interlace:
        raise ValueError('interlaced PNG')
    if ctype != 3 and depth != 8:
        raise ValueError('PNG depth %d' % depth)
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype] if ctype != 3 else 1
    stride = (w * depth + 7) // 8 if ctype == 3 else w * bpp
    raw = zlib.decompress(bytes(idat))
    rows, prev = [], bytearray(stride)
    for r in range(h):
        ft = raw[r * (stride + 1)]
        line = bytearray(raw[r * (stride + 1) + 1:(r + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ft == 1:
                line[i] = (line[i] + a) & 255
            elif ft == 2:
                line[i] = (line[i] + b) & 255
            elif ft == 3:
                line[i] = (line[i] + ((a + b) >> 1)) & 255
            elif ft == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(bytes(line))
        prev = line
    return w, h, depth, ctype, rows, plte


def _svg_pages_to_pdf(svg_text: str, pdf_file: str, base_dir: str = '.') -> str:
    """Lout's SVG pages (one <svg class="lout-page"> each) as one PDF; returns a note of what was left out"""
    global _SVGPDF_DINGBATS
    if _SVGPDF_DINGBATS is None:
        # ZapfDingbats: a1..a191 are U+2701.. by the Adobe glyph list; the codes are the font's own (Ding.LCM)
        _SVGPDF_DINGBATS = {0x20: 0x20}
        _SVGPDF_DINGBATS.update(_svgpdf_table(_SVGPDF_DINGBATS_TABLE))
    starts = [m.start() for m in re.finditer(r'<svg\b[^>]*\bclass="lout-page"', svg_text)]
    if not starts:
        starts = [svg_text.find('<svg')]
    doc = _SvgPdf()
    doc.base_dir = base_dir
    for k, s in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(svg_text)
        chunk = svg_text[s:end]
        chunk = chunk[:chunk.rfind('</svg>') + 6]
        # HTML inside the SVG (KaTeX maths, music, <foreignObject>) is for a browser: left out here, and counted
        n_fo = len(re.findall(r'<foreignObject\b', chunk))
        if n_fo:
            chunk = re.sub(r'<foreignObject\b.*?</foreignObject>', '', chunk, flags=re.S)
            doc.skipped['maths or HTML object'] = doc.skipped.get('maths or HTML object', 0) + n_fo
        doc.page(chunk)
    doc.write(pdf_file)
    notes = []
    if doc.missing:
        notes.append('%d character(s) with no glyph in the standard fonts printed as ? (%s)'
                     % (doc.missing, ' '.join('U+%04X' % ord(c) for c in sorted(doc.missing_chars))))
    if doc.unembedded:
        notes.append('not embedded (no font file found; the reader draws its own copy): %s' % ', '.join(sorted(doc.unembedded)))
    for k, v in sorted(doc.skipped.items()):
        notes.append('%d %s left out' % (v, k))
    return '; '.join(notes)


def _run_ps2pdf(ps_file: str, pdf_file: str,
                page_size: str | None = None,
                orientation: str | None = None) -> None:
    """Convert PostScript to PDF using ps2pdf (Ghostscript). Passes
    -dDEVICEWIDTHPOINTS / -dDEVICEHEIGHTPOINTS / -dPDFFitPage so the PDF
    media box matches the frontmatter page size instead of defaulting to A4."""
    ps2pdf = shutil.which('ps2pdf')
    if not ps2pdf:
        print('ps2pdf not found — install Ghostscript to produce PDF', file=sys.stderr)
        print(f'PostScript output is at {ps_file}', file=sys.stderr)
        sys.exit(1)

    w, h = _page_size_pt(page_size, orientation)
    cmd = [
        ps2pdf,
        f'-dDEVICEWIDTHPOINTS={w}',
        f'-dDEVICEHEIGHTPOINTS={h}',
        '-dPDFFitPage',
        ps_file,
        pdf_file,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f'ps2pdf failed: {result.stderr.strip()}', file=sys.stderr)
        sys.exit(result.returncode)


# ---------------------------------------------------------------------------
# One-shot build (used by both single-run CLI and --watch / --serve)
# ---------------------------------------------------------------------------

# Global injected into the HTML head when --serve is active so the page
# subscribes to /events. Set from main() before _build_once() runs.
_LIVE_RELOAD_SCRIPT: str = ''


def _build_once(args) -> str | None:
    """Run the full md -> output pipeline once.

    Returns the path to the produced output file, or None if --lout-only
    streamed to stdout. Raises on hard failures so callers (watch/serve)
    can decide whether to abort or print-and-continue.
    """
    global _LIVE_RELOAD_SCRIPT

    # Read input
    if args.input == '-':
        md_text = sys.stdin.read()
        input_stem = 'stdin'
    else:
        _IMAGE_BASE[0] = str(Path(args.input).resolve().parent)
        with open(args.input, encoding='utf-8') as f:
            md_text = f.read()
        input_stem = Path(args.input).stem

    # Parse and generate Lout source
    _raw_md = md_text
    frontmatter, md_text = parse_frontmatter(md_text)
    md_text = _add_signature_block(_raw_md, frontmatter, md_text)
    md_text = _add_title(frontmatter, md_text)
    # Citation + figure/table pre-pass — populates the module-level
    # registries that convert_inline reads while emitting Lout markup, and
    # strips [@key]: bibliography lines so they don't show up as stray
    # paragraphs after the References heading.
    _reset_xref_state()
    global _cite_format
    _cite_format = (frontmatter.get('references_format')
                    or frontmatter.get('references-format')
                    or 'numeric').lower()
    if _cite_format not in ('numeric', 'alpha'):
        _cite_format = 'numeric'
    global _output_format, _highlight_enabled
    _output_format = 'html' if args.format == 'html' else 'pdf'
    _highlight_enabled = not getattr(args, 'no_highlight', False)
    md_text = _scan_citations(md_text)
    md_text = _scan_footnotes(md_text)
    _scan_fig_tab_labels(md_text, frontmatter.get('type', 'doc').lower())
    blocks = parse_markdown(md_text)
    blocks = _inject_bibliography(blocks)
    _scan_html_headings(blocks)
    lout_src = generate_lout(blocks, frontmatter)

    # --lout-only: just emit Lout source
    if args.lout_only:
        if args.output:
            with open(args.output, 'w', encoding='utf-8') as f:
                f.write(lout_src)
            print(args.output, file=sys.stderr)
            return args.output
        sys.stdout.write(lout_src)
        return None

    lout_bin = _find_lout_bin(args.lout_bin)
    extra_flags = shlex.split(args.lout_args) if args.lout_args else []
    lib_flags = _find_lout_lib(lout_bin)
    lout_flags = lib_flags + extra_flags

    with tempfile.TemporaryDirectory(prefix='mdlout_') as tmpdir:
        lt_file = os.path.join(tmpdir, f'{input_stem}.lt')
        with open(lt_file, 'wb') as f:
            f.write(_lout_bytes(lout_src))

        mydefs_src = None
        if args.mydefs:
            mydefs_src = Path(args.mydefs)
        elif args.input != '-':
            candidate = Path(args.input).resolve().parent / 'mydefs'
            if candidate.is_file():
                mydefs_src = candidate
        if mydefs_src:
            shutil.copy2(mydefs_src, os.path.join(tmpdir, 'mydefs'))

        lout_flags = ['-I', tmpdir] + lout_flags
        if args.input != '-':
            input_dir = str(Path(args.input).resolve().parent)
            if input_dir != tmpdir:
                lout_flags = ['-I', input_dir] + lout_flags

        # Frontmatter `font-features: smcp,onum` -> environment knob that
        # the SVG back-end picks up at SVG_PrintInitialize.  Only meaningful
        # in HTML mode (PDF path goes through z49.c which has no GSUB
        # consumer).  Accepts either a comma-separated string or a YAML
        # list; values land in LOUT_SVG_FONT_FEATURES verbatim.
        lout_env: dict | None = None
        ff = frontmatter.get('font-features', frontmatter.get('font_features'))
        if ff:
            if isinstance(ff, list):
                ff_str = ','.join(str(x).strip() for x in ff if str(x).strip())
            else:
                ff_str = str(ff).strip()
            if ff_str:
                lout_env = {'LOUT_SVG_FONT_FEATURES': ff_str}

        if args.format == 'html':
            svg_file = os.path.join(tmpdir, f'{input_stem}.svg')
            _run_lout(lout_bin, lout_flags + ['-G'], lt_file, svg_file,
                      env=lout_env)

            svg = _read_lout_svg(svg_file)
            # --inline-raster: optionally base64-inline raster <image href>s
            # so the HTML is fully self-contained. Trigger from CLI flag or
            # `inline-raster: true` in frontmatter. Relative paths resolve
            # against the directory containing the source markdown.
            _inline_raster_flag = bool(
                getattr(args, 'inline_raster', False)
                or str(frontmatter.get('inline-raster', '')).strip().lower()
                in ('true', 'yes', '1', 'on')
                or str(frontmatter.get('inline_raster', '')).strip().lower()
                in ('true', 'yes', '1', 'on')
            )
            if _inline_raster_flag:
                if args.input == '-':
                    raster_base = pathlib.Path.cwd()
                else:
                    raster_base = pathlib.Path(args.input).resolve().parent
                before = svg.count('data:image')
                svg = _inline_raster_in_svg(svg, raster_base)
                after = svg.count('data:image')
                inlined = max(0, after - before)
                if inlined:
                    print(
                        f'  inline-raster: inlined {inlined} raster image(s) '
                        f'from {raster_base}',
                        file=sys.stderr,
                    )
            if getattr(args, 'text_as_paths', False):
                try:
                    svg, tap_stats = _convert_text_to_paths(svg)
                    print(
                        f'  text-as-paths: converted {tap_stats["text_converted"]}/'
                        f'{tap_stats["text_total"]} <text> elements -> '
                        f'{tap_stats["glyphs_emitted"]} <path>s '
                        f'(skipped face={tap_stats["text_skipped_face"]}, '
                        f'glyph={tap_stats["text_skipped_glyph"]})',
                        file=sys.stderr,
                    )
                except RuntimeError as e:
                    print(f'  text-as-paths disabled: {e}', file=sys.stderr)
            title = frontmatter.get('title') or input_stem
            # Resolve <html lang="...">: prefer an explicit `html-lang`
            # frontmatter field (BCP-47 friendly), otherwise reuse the
            # Lout `language` field by mapping common names down to two-
            # letter codes, otherwise default to "en".
            html_lang = (
                frontmatter.get('html-lang')
                or frontmatter.get('html_lang')
                or _lout_lang_to_bcp47(frontmatter.get('language'))
                or 'en'
            )
            # `--subset-fonts` / `--no-subset-fonts` (CLI) or
            # `subset-fonts: true|false` (frontmatter) controls whether
            # each inlined Nimbus face is restricted to the codepoints
            # actually used by the SVG.  ON by default since v0.3 -- the
            # typical 50-90% HTML size reduction is worth the small
            # fontTools dependency at build time (falls back gracefully
            # to full-font inline when fontTools is missing).
            # Precedence: explicit --no-subset-fonts wins, then explicit
            # --subset-fonts, then frontmatter `subset-fonts: false`
            # (opt-out), then the default (on).
            _fm_subset = (
                str(frontmatter.get('subset-fonts', '')).strip().lower()
                or str(frontmatter.get('subset_fonts', '')).strip().lower()
            )
            if getattr(args, 'no_subset_fonts', False):
                _subset_fonts_flag = False
            elif getattr(args, 'subset_fonts', False):
                _subset_fonts_flag = True
            elif _fm_subset in ('false', 'no', '0', 'off'):
                _subset_fonts_flag = False
            elif _fm_subset in ('true', 'yes', '1', 'on'):
                _subset_fonts_flag = True
            else:
                _subset_fonts_flag = True
            # Resolve dark-mode preference. CLI `--dark[=MODE]` wins
            # over frontmatter. Frontmatter accepts either
            # `dark-mode: true|false|force|auto` or `theme: dark|light`.
            # The string ends up as 'off' / 'force' / 'auto', matching
            # the _build_html_scaffold parameter contract.
            _dark_mode_flag = 'off'
            if getattr(args, 'dark', None):
                _dark_mode_flag = args.dark  # 'force' or 'auto'
            else:
                fm_dark = str(
                    frontmatter.get('dark-mode')
                    or frontmatter.get('dark_mode')
                    or ''
                ).strip().lower()
                fm_theme = str(frontmatter.get('theme') or '').strip().lower()
                if fm_dark in ('true', 'yes', '1', 'on', 'force'):
                    _dark_mode_flag = 'force'
                elif fm_dark == 'auto':
                    _dark_mode_flag = 'auto'
                elif fm_theme == 'dark':
                    _dark_mode_flag = 'force'
            html, asset_info = _build_html_scaffold(
                svg,
                title,
                external_assets=args.external_assets,
                math_engine=not args.no_math_engine,
                music_engine=not args.no_music_engine,
                mermaid_engine=not args.no_mermaid_engine,
                embed_fonts=not args.no_font_embedding,
                subset_fonts=_subset_fonts_flag,
                highlight=not args.no_highlight,
                lang=html_lang,
                a11y=not getattr(args, 'no_a11y', False),
                page_size=str(frontmatter.get('page') or 'Letter'),
                orientation=str(frontmatter.get('orientation') or 'Portrait'),
                dark_mode=_dark_mode_flag,
            )
            # Inject the live-reload <script> just before </body> so the
            # browser opens an EventSource to /events. Only active in
            # --serve mode (otherwise _LIVE_RELOAD_SCRIPT is empty).
            if _LIVE_RELOAD_SCRIPT:
                html = html.replace(
                    '</body>',
                    _LIVE_RELOAD_SCRIPT + '\n</body>',
                    1,
                )

            out = args.output or f'{input_stem}.html'
            with open(out, 'w', encoding='utf-8') as f:
                f.write(html)
            for k, v in asset_info.items():
                if v is not None:
                    print(f'  {k}: {v}', file=sys.stderr)
            print(out, file=sys.stderr)
            return out

        ps_file = os.path.join(tmpdir, f'{input_stem}.ps')
        if args.ps or shutil.which('ps2pdf'):     # without Ghostscript the PostScript is not needed
            _run_lout(lout_bin, lout_flags, lt_file, ps_file)

        if args.ps:
            out = args.output or f'{input_stem}.ps'
            shutil.copy2(ps_file, out)
            print(out, file=sys.stderr)
            return out

        pdf_file = os.path.join(tmpdir, f'{input_stem}.pdf')
        if shutil.which('ps2pdf'):
            _run_ps2pdf(
                ps_file,
                pdf_file,
                page_size=str(frontmatter.get('page') or 'A4'),
                orientation=str(frontmatter.get('orientation') or 'Portrait'),
            )
        else:
            # no Ghostscript: the same source through Lout's SVG back end (lout -G), and those pages drawn as
            # PDF here, in Python (_svg_pages_to_pdf: the standard PDF fonts, so nothing to embed or install).
            # Should that fail, Lout's own PDF back end (plainer: no drawings) so there is still a PDF.
            svg_pages = os.path.join(tmpdir, f'{input_stem}.pages.svg')
            # maths (@Math, @DMath) as the PostScript route prints it, its source as text: the SVG back end would
            # hand it to KaTeX in a browser (a <foreignObject>, which a PDF cannot hold)
            with open(lt_file, 'rb') as f:
                lt_bytes = f.read()
            lt_plain = re.sub(rb'@D?Math \{ ("(?:[^"\\]|\\.)*") \}', rb'{ \1 }', lt_bytes)
            if lt_plain != lt_bytes:
                with open(lt_file, 'wb') as f:
                    f.write(lt_plain)
            try:
                _run_lout(lout_bin, lout_flags + ['-G'], lt_file, svg_pages, env=lout_env)
                svg_text = _read_lout_svg(svg_pages)
                base = str(Path(args.input).resolve().parent) if args.input != '-' else os.getcwd()
                note = _svg_pages_to_pdf(svg_text, pdf_file, base_dir=base)
                print('ps2pdf not found: PDF drawn from Lout\'s SVG pages (standard PDF fonts)'
                      + (': ' + note if note else ''), file=sys.stderr)
            except (Exception, SystemExit) as ex:   # noqa: BLE001 -- any failure: the plainer PDF instead
                print(f'ps2pdf not found, and the SVG route failed ({ex.__class__.__name__}: {ex}): '
                      'PDF made by Lout\'s own PDF back end (plainer: no drawings)', file=sys.stderr)
                _run_lout(lout_bin, lout_flags + ['-PDF'], lt_file, pdf_file)

        out = args.output or f'{input_stem}.pdf'
        shutil.copy2(pdf_file, out)
        print(out, file=sys.stderr)
        return out


# ---------------------------------------------------------------------------
# --watch and --serve helpers
# ---------------------------------------------------------------------------

import threading  # noqa: E402 — kept local to the watch/serve helpers
import time       # noqa: E402
from datetime import datetime  # noqa: E402


def _watch_file_mtime(path: str) -> float:
    """Return mtime of `path`, or 0.0 if missing (treat as 'no change yet')."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _safe_build(args) -> str | None:
    """Run _build_once but swallow exceptions so watch/serve keep going.

    In --serve mode, captures stderr-style errors so _run_serve can render
    them as an overlay in the served HTML. The captured error (if any)
    lives in the module-level _last_build_error dict so the request
    handler can consult it without re-plumbing return values.
    """
    global _last_build_error
    # Capture stderr only when serving, so the regular CLI keeps its
    # familiar "errors stream live to the terminal" behaviour.
    capture = bool(_LIVE_RELOAD_SCRIPT)
    stderr_buf: io.StringIO | None = None
    tee: '_StderrTee | None' = None
    saved_stderr = sys.stderr
    if capture:
        stderr_buf = io.StringIO()
        tee = _StderrTee(saved_stderr, stderr_buf)
        sys.stderr = tee
    try:
        try:
            out = _build_once(args)
        finally:
            if capture:
                sys.stderr = saved_stderr
        ts = datetime.now().strftime('%H:%M:%S')
        print(f'[rebuilt {ts}] {out}', file=sys.stderr)
        _last_build_error = None
        return out
    except SystemExit as e:
        ts = datetime.now().strftime('%H:%M:%S')
        print(f'[error {ts}] build exited with {e.code}', file=sys.stderr)
        if capture and stderr_buf is not None:
            _last_build_error = {
                'kind': 'SystemExit',
                'message': f'build exited with code {e.code}',
                'stderr': stderr_buf.getvalue(),
                'ts': ts,
            }
    except Exception as e:
        ts = datetime.now().strftime('%H:%M:%S')
        print(f'[error {ts}] {type(e).__name__}: {e}', file=sys.stderr)
        if capture:
            tb = traceback.format_exc()
            stderr_text = stderr_buf.getvalue() if stderr_buf else ''
            _last_build_error = {
                'kind': type(e).__name__,
                'message': str(e),
                'stderr': stderr_text + ('\n' + tb if tb else ''),
                'ts': ts,
            }
    return None


# --serve error overlay state. _safe_build writes the last build error here
# (or clears it on success); the HTTP handler reads it to decide whether to
# wrap the served HTML in a red-bordered error overlay.
_last_build_error: dict | None = None


class _StderrTee:
    """File-like wrapper that writes to two streams. Used in --serve mode
    so build errors still appear in the terminal AND get captured for the
    overlay simultaneously."""

    def __init__(self, primary, secondary):
        self._a = primary
        self._b = secondary

    def write(self, s):
        try:
            self._a.write(s)
        except Exception:
            pass
        try:
            self._b.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        for s in (self._a, self._b):
            try:
                s.flush()
            except Exception:
                pass

    def isatty(self):
        try:
            return self._a.isatty()
        except Exception:
            return False


def _render_error_overlay_html(err: dict, base_html: str | None) -> bytes:
    """Wrap (or replace) base_html with a styled red error overlay.

    The overlay floats over whatever the previous successful build produced,
    so the author still sees their last good render behind it. A "Retry"
    button POSTs to /rebuild which triggers _build_once.
    """
    ts = err.get('ts', '')
    kind = err.get('kind', 'Error')
    message = err.get('message', '')
    stderr = err.get('stderr', '')
    title_text = f'{kind}: {message}' if message else kind

    overlay = (
        '<div id="__mdlout_error_overlay__" '
        'style="position:fixed;left:0;right:0;bottom:0;'
        'max-height:60vh;overflow:auto;'
        'background:#fff;color:#222;'
        'border-top:4px solid #c0392b;'
        'box-shadow:0 -2px 8px rgba(0,0,0,.25);'
        'font:13px/1.4 ui-monospace,Menlo,Consolas,monospace;'
        'padding:.8em 1em;z-index:2147483647">'
        '<div style="display:flex;align-items:center;'
        'justify-content:space-between;gap:1em;margin-bottom:.5em">'
        '<strong style="color:#c0392b;font:600 14px/1.2 system-ui,sans-serif">'
        f'mdlout build error [{_html_escape(ts)}]'
        '</strong>'
        '<span>'
        '<button onclick="fetch(\'/rebuild\',{method:\'POST\'})'
        '.then(function(){setTimeout(function(){location.reload();},300);})" '
        'style="background:#c0392b;color:#fff;border:0;border-radius:3px;'
        'padding:.35em .9em;cursor:pointer;font:600 12px system-ui">Retry</button> '
        '<button onclick="document.getElementById(\'__mdlout_error_overlay__\').remove()" '
        'style="background:#777;color:#fff;border:0;border-radius:3px;'
        'padding:.35em .9em;cursor:pointer;font:600 12px system-ui">Dismiss</button>'
        '</span>'
        '</div>'
        f'<div style="color:#a93226;font-weight:600">{_html_escape(title_text)}</div>'
        f'<pre style="margin:.4em 0 0 0;white-space:pre-wrap;'
        f'word-break:break-word">{_html_escape(stderr)}</pre>'
        '</div>'
    )

    if base_html:
        if '</body>' in base_html:
            wrapped = base_html.replace('</body>', overlay + '\n</body>', 1)
        else:
            wrapped = base_html + overlay
        return wrapped.encode('utf-8')

    # No prior successful build to overlay onto -- produce a minimal page.
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<title>mdlout build error</title>'
        + _LIVE_RELOAD_SCRIPT
        + '</head><body style="margin:0;font-family:system-ui;background:#fafafa">'
        + overlay
        + '</body></html>'
    ).encode('utf-8')


def _run_watch(args) -> None:
    """Loop: rebuild whenever args.input's mtime advances."""
    if args.input == '-':
        print('--watch requires a file argument (cannot watch stdin)', file=sys.stderr)
        sys.exit(2)

    last = _watch_file_mtime(args.input)
    _safe_build(args)  # initial build
    print(f'watching {args.input} (Ctrl-C to exit)', file=sys.stderr)
    try:
        while True:
            time.sleep(0.5)
            cur = _watch_file_mtime(args.input)
            if cur and cur != last:
                last = cur
                _safe_build(args)
    except KeyboardInterrupt:
        print('\nwatch: bye', file=sys.stderr)


# Used by --serve to wake every connected EventSource client.
_serve_lock = threading.Lock()
_serve_condition = threading.Condition(_serve_lock)
_serve_version = 0  # monotonic build counter, bumped after each rebuild


def _bump_serve_version() -> None:
    global _serve_version
    with _serve_condition:
        _serve_version += 1
        _serve_condition.notify_all()


def _run_serve(args, port: int) -> None:
    """Serve the rendered HTML at / with /events SSE live-reload."""
    if args.input == '-':
        print('--serve requires a file argument', file=sys.stderr)
        sys.exit(2)
    if args.format != 'html':
        print('--serve only supports --format=html', file=sys.stderr)
        sys.exit(2)

    global _LIVE_RELOAD_SCRIPT
    _LIVE_RELOAD_SCRIPT = (
        '<script>'
        '(function(){'
        'try{var es=new EventSource("/events");'
        'es.addEventListener("reload",function(){location.reload();});'
        '}catch(e){}'
        '})();'
        '</script>'
    )

    out_path = _safe_build(args)
    if not out_path:
        print('serve: initial build failed; exiting', file=sys.stderr)
        sys.exit(1)
    out_path_abs = os.path.abspath(out_path)

    import errno         # noqa: E402
    import http.server  # noqa: E402

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # quieter default
            pass

        def do_GET(self):
            if self.path in ('/', '/index.html'):
                try:
                    with open(out_path_abs, 'rb') as f:
                        body = f.read()
                except OSError as e:
                    self.send_error(500, str(e))
                    return
                # If the most recent build failed, drape a red error overlay
                # over the last-known-good HTML so the author sees the error
                # without losing the previous render or having to read the
                # terminal. Retry button POSTs /rebuild.
                if _last_build_error is not None:
                    try:
                        body_str = body.decode('utf-8', errors='replace')
                    except Exception:
                        body_str = None
                    body = _render_error_overlay_html(
                        _last_build_error, body_str
                    )
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == '/events':
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                with _serve_condition:
                    last_ver = _serve_version
                try:
                    while True:
                        with _serve_condition:
                            _serve_condition.wait(timeout=15.0)
                            cur = _serve_version
                        if cur != last_ver:
                            last_ver = cur
                            self.wfile.write(b'event: reload\ndata: 1\n\n')
                        else:
                            # heartbeat keeps the socket alive through proxies
                            self.wfile.write(b': ping\n\n')
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path == '/rebuild':
                # Force a rebuild on demand. Used by the error-overlay
                # "Retry" button -- author hits it after fixing the input
                # without having to ctrl-S the source.
                if _safe_build(args):
                    _bump_serve_version()
                self.send_response(204)
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            self.send_error(404)

    class ThreadingServer(http.server.ThreadingHTTPServer):
        daemon_threads = True

    # Probe up to 20 ports starting at `port` so a busy default doesn't
    # kill the dev loop. First free wins.
    httpd = None
    chosen_port = port
    for p in range(port, port + 20):
        try:
            httpd = ThreadingServer(('127.0.0.1', p), Handler)
            chosen_port = p
            break
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                continue
            raise
    if httpd is None:
        print(
            f'error: no free port in {port}..{port + 20}',
            file=sys.stderr,
        )
        sys.exit(2)
    print(
        f'serving http://127.0.0.1:{chosen_port}/  (Ctrl-C to exit)',
        file=sys.stderr,
    )

    def _serve_forever():
        try:
            httpd.serve_forever()
        except Exception:
            pass

    t = threading.Thread(target=_serve_forever, daemon=True)
    t.start()

    last = _watch_file_mtime(args.input)
    try:
        while True:
            time.sleep(0.5)
            cur = _watch_file_mtime(args.input)
            if cur and cur != last:
                last = cur
                _safe_build(args)
                # Bump on both success AND failure so the connected
                # EventSource reloads and the overlay (or restored
                # render) shows up immediately.
                _bump_serve_version()
    except KeyboardInterrupt:
        print('\nserve: bye', file=sys.stderr)
        httpd.shutdown()


# ---------------------------------------------------------------------------
# --check and --init helpers
# ---------------------------------------------------------------------------

def _run_check(input_path: str) -> int:
    """Parse-only mode: run md -> Lout pipeline without invoking lout.

    Prints "OK: {path} ({N} blocks)" on success and returns 0.
    Prints "{path}:{line}:{col}: {message}" (line/col elided if not
    recoverable) to stderr on failure and returns 2.
    """
    try:
        if input_path == '-':
            md_text = sys.stdin.read()
        else:
            with open(input_path, encoding='utf-8') as f:
                md_text = f.read()
        _reset_xref_state()
        global _cite_format, _output_format, _highlight_enabled
        frontmatter, md_body = parse_frontmatter(md_text)
        _cite_format = (frontmatter.get('references_format')
                        or frontmatter.get('references-format')
                        or 'numeric').lower()
        if _cite_format not in ('numeric', 'alpha'):
            _cite_format = 'numeric'
        _output_format = 'html'
        _highlight_enabled = True
        md_body = _scan_citations(md_body)
        md_body = _scan_footnotes(md_body)
        _scan_fig_tab_labels(md_body, frontmatter.get('type', 'doc').lower())
        blocks = parse_markdown(md_body)
        blocks = _inject_bibliography(blocks)
        _scan_html_headings(blocks)
        # generate_lout exercises every block's emission path.
        generate_lout(blocks, frontmatter)
    except Exception as e:
        line = getattr(e, 'lineno', None)
        col = getattr(e, 'colno', None) or getattr(e, 'offset', None)
        prefix = input_path
        if line is not None:
            prefix += f':{line}'
            if col is not None:
                prefix += f':{col}'
        print(f'{prefix}: {e}', file=sys.stderr)
        return 2
    print(f'OK: {input_path} ({len(blocks)} blocks)')
    return 0


_INIT_INDEX_MD = '''\
---
title: My mdlout document
author: Your Name
date: 2026-05-22
type: doc
---

# Hello

This is a starter document for **mdlout**.  Edit `index.md` and
rebuild with:

    ./mdlout.py index.md --serve

## Features

- Math: $E = mc^2$
- Lists, tables, links, footnotes -- see `examples/` in the
  mdlout repo for the full feature surface.

## A code block

```python
print("hello, mdlout")
```
'''

_INIT_MYDEFS = '# Add your Lout macro definitions here\n'

_INIT_GITIGNORE = '*.html\n*.pdf\n*.ps\n*.lt\n'

_INIT_README_TMPL = '''\
# {name}

Built with [mdlout](https://github.com/jclements3/mdlout).

## Quick start

    ./mdlout.py index.md           # build HTML
    ./mdlout.py index.md --format=pdf
    ./mdlout.py index.md --serve   # live preview on http://127.0.0.1:8080/
'''


def _run_init(target: str) -> int:
    """Scaffold a new mdlout project under target dir.

    Refuses to clobber a non-empty existing directory.
    """
    path = Path(target)
    if path.exists():
        if not path.is_dir():
            print(f'mdlout --init: {target!s} exists and is not a directory',
                  file=sys.stderr)
            return 1
        if any(path.iterdir()):
            print(f'mdlout --init: {target!s} is not empty; refusing to clobber',
                  file=sys.stderr)
            return 1
    path.mkdir(parents=True, exist_ok=True)

    name = path.resolve().name or 'mdlout-project'
    (path / 'index.md').write_text(_INIT_INDEX_MD, encoding='utf-8')
    (path / 'mydefs').write_text(_INIT_MYDEFS, encoding='utf-8')
    (path / '.gitignore').write_text(_INIT_GITIGNORE, encoding='utf-8')
    (path / 'README.md').write_text(
        _INIT_README_TMPL.format(name=name), encoding='utf-8')

    if target == '.':
        display = '.'
    elif os.path.isabs(target):
        display = target
    else:
        display = f'./{target}'
    cmd_path = 'index.md' if target == '.' else f'{target}/index.md'
    print(f'Initialised mdlout project in {display}')
    print('  index.md       (starter markdown)')
    print('  mydefs         (Lout macro definitions)')
    print('  .gitignore     (build artefacts)')
    print('  README.md')
    print()
    print(f'Next: ./mdlout.py {cmd_path} --serve')
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _format_version() -> str:
    """Return the multi-line --version banner.

    Line 1 is always 'mdlout VERSION'. Line 2 reports the bundled lout
    binary's version plus the lout/ submodule's branch + short SHA. Each
    component is best-effort — failures degrade to a graceful placeholder
    so --version never crashes on a partial checkout (no submodule, lout
    not yet built, not a git working tree, etc.).
    """
    lines = [f'mdlout {VERSION}']

    # lout binary version: parse the first line of `lout -V`.
    lout_ver = 'unknown'
    try:
        lout_bin = _find_lout_bin(None)
        out = subprocess.run(
            [lout_bin, '-V'],
            capture_output=True, text=True, timeout=5,
        )
        # lout writes its banner to stderr on some builds, stdout on
        # others — merge and take the first non-empty line.
        blob = (out.stdout or '') + (out.stderr or '')
        first = next((ln for ln in blob.splitlines() if ln.strip()), '')
        m = re.search(r'Version\s+(\S+)', first)
        if m:
            lout_ver = m.group(1)
    except (OSError, subprocess.SubprocessError):
        pass

    # Submodule branch + short SHA from the lout/ checkout.
    script_dir = Path(__file__).resolve().parent
    lout_dir = script_dir / 'lout'
    branch = None
    sha = None
    try:
        r = subprocess.run(
            ['git', '-C', str(lout_dir), 'rev-parse', '--short', 'HEAD'],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            sha = r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        r = subprocess.run(
            ['git', '-C', str(lout_dir), 'rev-parse', '--abbrev-ref', 'HEAD'],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            b = r.stdout.strip()
            if b and b != 'HEAD':
                branch = b
    except (OSError, subprocess.SubprocessError):
        pass

    if branch and sha:
        suffix = f' ({branch} @ {sha})'
    elif sha:
        suffix = f' (@ {sha})'
    elif branch:
        suffix = f' ({branch})'
    else:
        suffix = ''
    lines.append(f'lout {lout_ver}{suffix}')
    return '\n'.join(lines)


class _VersionAction(argparse.Action):
    """Like argparse's built-in version action but preserves newlines.

    The stock action runs its string through HelpFormatter, which
    collapses runs of whitespace and would join the two lines of the
    --version banner. We bypass the formatter and write straight to
    stdout instead.
    """

    def __init__(self, option_strings, dest=argparse.SUPPRESS,
                 default=argparse.SUPPRESS, help='show version info and exit'):
        super().__init__(
            option_strings=option_strings, dest=dest, default=default,
            nargs=0, help=help,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        sys.stdout.write(_format_version() + '\n')
        parser.exit()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog='mdlout',
        description='Convert Markdown → Lout → HTML (default) or PDF.',
    )
    parser.add_argument('--version', action=_VersionAction)
    parser.add_argument(
        '--check', action='store_true',
        help='Parse-only: run the md -> Lout pipeline without invoking '
             'the lout binary. Exit 0 on success, 2 on parse failure. '
             'Useful for CI / pre-commit hooks.',
    )
    parser.add_argument(
        '--init', nargs='?', const='.', default=None, metavar='DIR',
        help='Scaffold a new mdlout project (index.md, mydefs, .gitignore, '
             'README.md) in DIR (default: current directory). Refuses to '
             'clobber a non-empty directory.',
    )
    parser.add_argument('input', nargs='?', help='Input Markdown file (- for stdin)')
    parser.add_argument('-o', '--output', help='Output file (default: INPUT.html or INPUT.pdf)')

    parser.add_argument(
        '--format', choices=('html', 'pdf'), default='html',
        help='Output format: html (default, via lout -G SVG back end) or pdf',
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        '--lout-only', action='store_true',
        help='Only produce Lout source (print to stdout or -o file)',
    )
    mode.add_argument(
        '--ps', action='store_true',
        help='Stop at PostScript (do not convert to PDF); implies --format=pdf',
    )
    mode.add_argument(
        '--pdf', action='store_true',
        help='Legacy alias for --format=pdf',
    )

    parser.add_argument('--lout-bin', default=None, help='Path to lout binary')
    parser.add_argument(
        '--mydefs', default=None,
        help='Path to a Lout mydefs file (default: look for mydefs next to input)',
    )
    parser.add_argument(
        '--lout-args', default='',
        help='Extra arguments to pass to lout',
    )
    parser.add_argument(
        '--external-assets', action='store_true',
        help='Reference KaTeX/abcjs from CDN instead of inlining local copies '
             '(smaller HTML, requires network at view time)',
    )
    parser.add_argument(
        '--no-math-engine', action='store_true',
        help='Omit KaTeX from the generated HTML (smaller output)',
    )
    parser.add_argument(
        '--no-music-engine', action='store_true',
        help='Omit abcjs from the generated HTML (smaller output)',
    )
    parser.add_argument(
        '--no-mermaid-engine', action='store_true',
        help='Omit mermaid.js from the generated HTML (smaller output; '
             '```mermaid blocks will not render in the browser)',
    )
    parser.add_argument(
        '--no-font-embedding', action='store_true',
        help='Do not inline URW++ Nimbus @font-face web fonts into the HTML '
             '(smaller output; SVG text will fall back to system fonts and '
             'may drift slightly from the PS/PDF render)',
    )
    parser.add_argument(
        '--subset-fonts', action='store_true',
        help='Subset the inlined URW Nimbus base-35 fonts to only the '
             'codepoints actually used in the document.  Typical savings: '
             '50-90%% off the embedded font payload (~3.5 MB -> a few '
             'hundred KB).  Requires fontTools (pip install --user '
             'fonttools); falls back to full-font inline if unavailable. '
             'ON by default since v0.3 -- this flag is now a no-op kept '
             'for backwards compatibility.  Use --no-subset-fonts to opt '
             'out, or `subset-fonts: false` in frontmatter.',
    )
    parser.add_argument(
        '--no-subset-fonts', action='store_true',
        help='Disable font subsetting and inline the full URW Nimbus '
             'base-35 outlines (the pre-v0.3 default).  Use this if a '
             'document mutates text content client-side (KaTeX with '
             'runtime macros, abcjsharp dynamic re-render, etc.) and '
             'needs every codepoint available in the inlined fonts.  '
             'Adds ~1 MB to the HTML payload.  Can also be set via '
             '`subset-fonts: false` in frontmatter.',
    )
    parser.add_argument(
        '--no-highlight', action='store_true',
        help='Disable highlight.js syntax highlighting for fenced code '
             'blocks. With highlighting on (default), HTML-mode code blocks '
             'render as a <pre><code class="language-XYZ"> the browser '
             'colourises with a local highlight.js (the CDN only with '
             '--external-assets).',
    )
    parser.add_argument(
        '--no-a11y', action='store_true',
        help='Omit accessibility scaffolding (semantic landmarks, skip link, '
             'image-alt manifest, focus-ring styles) from the HTML output. '
             'Produces marginally smaller HTML but fails WCAG 2.1 AA on '
             'multiple criteria; only use for diff/regression tooling.',
    )
    parser.add_argument(
        '--dark', nargs='?', const='force', default=None,
        choices=('force', 'auto'), metavar='MODE',
        help='Emit an opt-in dark-mode CSS block. MODE is "force" (default '
             'when --dark is given with no argument) or "auto". '
             '"force" applies the dark theme unconditionally; "auto" wraps '
             'the rules in @media (prefers-color-scheme: dark) so the OS '
             'theme decides. The dark theme re-tints the SVG via a CSS '
             'color: cascade (z53.c emits fill="currentColor" for default '
             'black ink), so text reads light-on-dark while embedded raster '
             'images and authored colours stay unmodified. Also settable '
             'via `dark-mode: true|auto|force` or `theme: dark` in YAML '
             'frontmatter.',
    )
    parser.add_argument(
        '--inline-raster', action='store_true',
        help='Base64-inline raster images (png/jpg/jpeg/gif/webp) that the '
             'SVG references via <image href="...">. Produces a fully self-'
             'contained HTML file at the cost of size. Off by default; can '
             'also be enabled via `inline-raster: true` in frontmatter.',
    )
    parser.add_argument(
        '--text-as-paths', action='store_true',
        help='Replace SVG <text> elements with <path> outlines extracted from '
             'URW++ Nimbus (the Adobe-base-14 substitutes Ghostscript itself '
             'uses).  Eliminates the browser/rsvg text rasteriser from the '
             'pipeline so PS and HTML renderers paint the same vector geometry. '
             'Increases output size noticeably; requires fontTools.',
    )
    parser.add_argument(
        '--watch', action='store_true',
        help='Rebuild whenever the input .md changes on disk (Ctrl-C to exit)',
    )
    parser.add_argument(
        '--serve', nargs='?', const=8080, type=int, default=None, metavar='PORT',
        help='Serve the rendered HTML at http://127.0.0.1:PORT/ with SSE live-reload '
             '(default port 8080; implies --watch and --format=html)',
    )

    args = parser.parse_args()

    # --init: scaffold and exit, no input file required.
    if args.init is not None:
        sys.exit(_run_init(args.init))

    # All remaining modes require an input file.
    if not args.input:
        parser.error('the following arguments are required: input')

    # --check: parse-only, never touches the lout binary.
    if args.check:
        sys.exit(_run_check(args.input))

    # --ps and --pdf are legacy / format-overriding flags
    if args.ps or args.pdf:
        args.format = 'pdf'

    # --serve implies HTML and live-reload
    if args.serve is not None:
        if args.format != 'html':
            print('--serve only supports --format=html (overriding)', file=sys.stderr)
            args.format = 'html'
        _run_serve(args, args.serve)
        return

    if args.watch:
        _run_watch(args)
        return

    _build_once(args)


if __name__ == '__main__':
    main()
