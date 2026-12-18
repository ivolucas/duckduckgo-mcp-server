"""HTML to text/markdown extraction for fetched pages."""
import re
import shutil
import urllib.parse
from typing import Optional

from bs4 import BeautifulSoup, NavigableString


SUPPORTED_PARSE_MODES = ("text", "main", "markdown")

# Prefer these when parse_mode is "main" or "markdown". First match with enough
# visible text wins; otherwise we fall back to the largest block-level node.
_MAIN_SELECTORS = (
    "article",
    "main",
    "[role='main']",
    "#content",
    "#main",
    "#main-content",
    ".post-content",
    ".entry-content",
    ".article-body",
    ".article-content",
    ".post-body",
    ".markdown-body",
)

# Historical `text` mode only stripped these. `main`/`markdown` also drop asides.
_TEXT_CHROME_TAGS = ("script", "style", "nav", "header", "footer")
_MAIN_CHROME_TAGS = _TEXT_CHROME_TAGS + ("aside", "form", "noscript")


def _collapse_whitespace(text: str) -> str:
    lines = (line.strip() for line in text.splitlines())
    chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
    text = " ".join(chunk for chunk in chunks if chunk)
    return re.sub(r"\s+", " ", text).strip()


def _strip_chrome(soup: BeautifulSoup, tags=None) -> BeautifulSoup:
    for element in soup(list(tags or _TEXT_CHROME_TAGS)):
        element.decompose()
    return soup


def _select_main_root(soup: BeautifulSoup):
    """Return the primary content node, or the soup itself if none is obvious."""
    for selector in _MAIN_SELECTORS:
        found = soup.select_one(selector)
        if found and len(found.get_text(" ", strip=True)) >= 40:
            return found
    # No recognisable content container. Fall back to <body>: scanning every
    # block for the most text would be quadratic on large pages and always
    # picks the outermost wrapper anyway, which is what <body> already is.
    return soup.body or soup


def _safe_markdown_href(href: str) -> Optional[str]:
    """Allow only http(s) targets with no markdown breakout characters."""
    cleaned = "".join(ch for ch in (href or "").strip() if ch >= " " and ch not in "\r\n")
    if not cleaned:
        return None
    if any(ch.isspace() for ch in cleaned):
        return None
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return cleaned.replace(")", "%29")


def _safe_markdown_label(label: str) -> str:
    return re.sub(r"[\r\n\[\]]", "", label or "").strip()


def _inline_markdown(el) -> str:
    """Render an element and its descendants as inline markdown."""
    if isinstance(el, NavigableString):
        return re.sub(r"\s+", " ", str(el))
    name = getattr(el, "name", None)
    if name == "br":
        return "\n"
    if name == "a":
        href = _safe_markdown_href(el.get("href") or "")
        label = _safe_markdown_label(el.get_text(" ", strip=True))
        if href and label:
            return f"[{label}]({href})"
        return label
    if name == "code":
        return f"`{el.get_text()}`"
    if name in ("strong", "b"):
        inner = el.get_text(" ", strip=True)
        return f"**{inner}**" if inner else ""
    if name in ("em", "i"):
        inner = el.get_text(" ", strip=True)
        return f"*{inner}*" if inner else ""
    return "".join(_inline_markdown(child) for child in el.children)


def _render_markdown(el, parts: list) -> None:
    if isinstance(el, NavigableString):
        text = str(el).strip()
        if text:
            parts.append(text)
        return
    name = getattr(el, "name", None)
    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        parts.append(f"{'#' * int(name[1])} {el.get_text(' ', strip=True)}")
        parts.append("")
    elif name == "p":
        text = _inline_markdown(el).strip()
        if text:
            parts.append(text)
            parts.append("")
    elif name == "pre":
        code = el.get_text()
        if code.endswith("\n"):
            code = code[:-1]
        parts.append("```")
        parts.append(code)
        parts.append("```")
        parts.append("")
    elif name in ("ul", "ol"):
        for i, li in enumerate(el.find_all("li", recursive=False), 1):
            bullet = f"{i}." if name == "ol" else "-"
            parts.append(f"{bullet} {li.get_text(' ', strip=True)}")
        parts.append("")
    elif name == "blockquote":
        quote = el.get_text(" ", strip=True)
        if quote:
            parts.append("> " + quote)
            parts.append("")
    elif name == "hr":
        parts.append("---")
        parts.append("")
    else:
        for child in getattr(el, "children", []):
            _render_markdown(child, parts)


def _html_to_markdown(root) -> str:
    parts: list = []
    _render_markdown(root, parts)
    text = "\n".join(parts)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# Extracted markdown shorter than this is treated as a failed extraction.
_MIN_READABLE_CHARS = 200


def _trafilatura_markdown(html: str) -> Optional[str]:
    """Main-content markdown via trafilatura (pure Python, tables/links/headings kept)."""
    try:
        import trafilatura
    except ImportError:
        return None
    try:
        return trafilatura.extract(
            html,
            output_format="markdown",
            include_tables=True,
            include_links=True,
            include_formatting=True,
            favor_recall=True,
        )
    except Exception:
        return None


def _readability_markdown(html: str) -> Optional[str]:
    """Markdown via Mozilla's Readability (readabilipy) + markdownify.

    Optional (``pip install 'duckduckgo-mcp-server[readability]'``) and only used
    when Node.js is on PATH: without Node, readabilipy falls back to a noisy
    pure-Python mode that is worse than the built-in converter.
    """
    if shutil.which("node") is None:
        return None
    try:
        import markdownify
        import readabilipy.simple_json
    except ImportError:
        return None
    try:
        simplified = readabilipy.simple_json.simple_json_from_html_string(
            html, use_readability=True
        )
        content = simplified.get("content")
        if not content:
            return None
        return markdownify.markdownify(content, heading_style=markdownify.ATX)
    except Exception:
        return None


_MD_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(\s*(<[^>]*>|[^\s)]*)([^)]*)\)")


def _sanitize_markdown_links(markdown: str) -> str:
    """Drop links whose scheme is not http(s) (javascript:, data:, vbscript:, ...).

    Extractor output is trusted less than our own converter: a page can put any
    href in the markdown a model will read. Relative and #fragment links are kept;
    an unsafe link is reduced to its label.
    """

    def check(match):
        bang, label, target, _rest = match.groups()
        href = re.sub(r"[\x00-\x20]", "", target.strip("<>"))
        scheme = urllib.parse.urlsplit(href).scheme.lower()
        if scheme in ("", "http", "https"):
            return match.group(0)
        return label

    return _MD_LINK_RE.sub(check, markdown)


def _readable_markdown(html: str) -> Optional[str]:
    """Best available main-content markdown, or None to use the built-in converter.

    Tries trafilatura first, then Readability (if installed and Node is available).
    """
    for extract in (_trafilatura_markdown, _readability_markdown):
        markdown = _sanitize_markdown_links((extract(html) or "").strip())
        if len(markdown) >= _MIN_READABLE_CHARS:
            return markdown
    return None


def _html_to_text(html: str, mode: str = "text") -> str:
    """Parse HTML into LLM-friendly text.

    Modes:
      - text (default): historical behavior. Strip chrome, collapse whitespace.
      - main: keep only the primary article/main content, then collapse.
      - markdown: primary content as markdown (headings, lists, tables, links), via
        trafilatura (then Readability if installed), falling back to a lightweight built-in converter.
    """
    if mode not in SUPPORTED_PARSE_MODES:
        raise ValueError(f"Unknown parse mode '{mode}'. Supported: {SUPPORTED_PARSE_MODES}")
    if mode == "markdown":
        readable = _readable_markdown(html)
        if readable:
            return readable
        # Fall through to the built-in converter if readabilipy/markdownify are
        # unavailable or could not extract anything.
    soup = BeautifulSoup(html, "html.parser")
    if mode == "text":
        _strip_chrome(soup, _TEXT_CHROME_TAGS)
        return _collapse_whitespace(soup.get_text())
    _strip_chrome(soup, _MAIN_CHROME_TAGS)
    root = _select_main_root(soup)
    if mode == "main":
        return _collapse_whitespace(root.get_text())
    return _html_to_markdown(root)
