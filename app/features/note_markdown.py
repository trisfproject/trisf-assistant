"""Convert note Markdown into Telegram-safe HTML plus URL buttons.

The note text stored in the database is never changed; this module only
renders it for display. Every piece of user text is HTML-escaped, only a
fixed set of tags is ever generated, and a line whose formatting would
produce badly nested tags is shown as plain escaped text instead, so one
malformed line cannot make Telegram reject the whole message.
"""
import html
import re
from collections import namedtuple
from urllib.parse import urlparse

RenderedNote = namedtuple("RenderedNote", "html buttons")

MAX_BUTTONS = 10
MAX_BUTTON_LABEL = 64
MAX_URL_LENGTH = 2048
MAX_INDENT_LEVEL = 4

_URL = r"((?:[^()\s]|\([^()\s]*\))+)"
CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\(" + _URL + r"\)")
BUTTON_RE = re.compile(r"\[button:([^\[\]\n]+)\]\(\s*" + _URL + r"\s*\)", re.IGNORECASE)
INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<link>\[[^\[\]\n]+\]\((?:[^()\s]|\([^()\s]*\))+\))"
)
BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
ITALIC_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(\S.*?)\s*$")
BULLET_RE = re.compile(r"^(\s*)[-*]\s+(\S.*)$")
NUMBERED_RE = re.compile(r"^(\s*)(\d{1,9}[.)])\s+(\S.*)$")
FENCE_OPEN_RE = re.compile(r"^\s{0,3}```([^`\s]{0,30})\s*$")
FENCE_CLOSE_RE = re.compile(r"^\s{0,3}```\s*$")
LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_+-]{1,20}$")
TOKEN_RE = re.compile(r"\x00(\d+)\x00")
TAG_RE = re.compile(r"<(/?)(b|i|s|a|code|pre)(?:\s[^>]*)?>")
UNSAFE_URL_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


def escape(text):
    return html.escape(text, quote=False)


def safe_url(url):
    """Return the URL if it is a plain http(s) URL, otherwise None."""
    url = (url or "").strip()
    if not url or len(url) > MAX_URL_LENGTH or UNSAFE_URL_CHARS_RE.search(url):
        return None
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        parsed.port  # raises ValueError for an invalid port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return url


def balanced(markup):
    """True if the generated tags are properly nested and allowed."""
    stack = []
    for match in TAG_RE.finditer(markup):
        closing, name = match.group(1), match.group(2)
        if closing:
            if not stack or stack[-1] != name:
                return False
            stack.pop()
            continue
        if "code" in stack or "pre" in stack:
            return False
        if name in ("a", "code", "pre") and "a" in stack:
            return False
        stack.append(name)
    return not stack


def format_text(text):
    """Escape text and apply bold, strikethrough and italic."""
    text = escape(text)
    text = BOLD_RE.sub(r"<b>\1</b>", text)
    text = STRIKE_RE.sub(r"<s>\1</s>", text)
    return ITALIC_RE.sub(r"<i>\1</i>", text)


def render_inline(line):
    tokens = []

    def stash(markup):
        tokens.append(markup)
        return f"\x00{len(tokens) - 1}\x00"

    def replace(match):
        if match.group("code"):
            return stash(f"<code>{escape(match.group('code')[1:-1])}</code>")
        link = LINK_RE.fullmatch(match.group("link"))
        url = safe_url(link.group(2))
        if not url or link.group(1).lower().startswith("button:"):
            # Not a usable link. A failed button definition stays visible as
            # text instead of turning into an ordinary link.
            return match.group(0)
        label = format_text(link.group(1))
        return stash(f'<a href="{html.escape(url, quote=True)}">{label}</a>')

    marked = INLINE_RE.sub(replace, line)
    rendered = TOKEN_RE.sub(lambda m: tokens[int(m.group(1))], format_text(marked))
    return rendered if balanced(rendered) else escape(line)


def extract_buttons(line, buttons):
    """Remove valid [button:Label](url) definitions from a line.

    Definitions inside inline code are left alone, and so are definitions
    with an empty label or a URL that is not plain http(s), so mistakes stay
    visible. Returns (remaining_text, found_any).
    """
    code_spans = [m.span() for m in CODE_SPAN_RE.finditer(line)]
    pieces, last, found = [], 0, False
    for match in BUTTON_RE.finditer(line):
        if any(start <= match.start() < end for start, end in code_spans):
            continue
        label = match.group(1).strip()
        url = safe_url(match.group(2))
        if not label or not url:
            continue
        if len(buttons) < MAX_BUTTONS:
            buttons.append((label[:MAX_BUTTON_LABEL], url))
        pieces.append(line[last:match.start()])
        last = match.end()
        found = True
    pieces.append(line[last:])
    return "".join(pieces), found


def indent_prefix(raw_indent):
    level = min(len(raw_indent.expandtabs(4)) // 2, MAX_INDENT_LEVEL)
    return "\u00a0\u00a0" * level, level


def render_line(line):
    heading = HEADING_RE.match(line)
    if heading:
        inner = re.sub(r"</?b>", "", render_inline(heading.group(1)))
        return f"<b>{inner}</b>"
    bullet = BULLET_RE.match(line)
    if bullet:
        prefix, level = indent_prefix(bullet.group(1))
        mark = "•" if level == 0 else "◦"
        return f"{prefix}{mark} {render_inline(bullet.group(2))}"
    numbered = NUMBERED_RE.match(line)
    if numbered:
        prefix, _level = indent_prefix(numbered.group(1))
        return f"{prefix}{numbered.group(2)} {render_inline(numbered.group(3))}"
    return render_inline(line.rstrip())


def render_code_block(language, code_lines):
    code = escape("\n".join(code_lines))
    if language and LANGUAGE_RE.match(language):
        return f'<pre><code class="language-{language}">{code}</code></pre>'
    return f"<pre>{code}</pre>"


def render_note(text):
    """Return RenderedNote(html, buttons) for the note's Markdown source."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = text.split("\n")
    buttons = []
    blocks = []
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = FENCE_OPEN_RE.match(line)
        if fence:
            code_lines = []
            index += 1
            while index < len(lines) and not FENCE_CLOSE_RE.match(lines[index]):
                code_lines.append(lines[index])
                index += 1
            index += 1  # closing fence; a missing one ends the block at the end
            if "".join(code_lines).strip():
                blocks.append(render_code_block(fence.group(1), code_lines))
            continue
        index += 1
        line, had_buttons = extract_buttons(line, buttons)
        if not line.strip():
            if not had_buttons:
                blocks.append("")
            continue
        blocks.append(render_line(line))
    cleaned = []
    for block in blocks:
        if block == "" and (not cleaned or cleaned[-1] == ""):
            continue
        cleaned.append(block)
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return RenderedNote("\n".join(cleaned), buttons)


def button_rows(buttons, per_row=2):
    """Group (label, url) pairs into rows of `per_row`."""
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]
