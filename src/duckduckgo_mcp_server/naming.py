"""Tool-name prefixing for hosts that namespace MCP tools (DDG_TOOL_PREFIX)."""
import os
import re



# Some MCP hosts expose tools under a server prefix (llama.cpp's llama-server
# names this server's tools "<server>_<tool>", e.g. "web_fetch_content"). Text we
# show the model that names another tool must use the name it actually sees, or
# it will call a tool that does not exist. Set DDG_TOOL_PREFIX (e.g. "web_").
TOOL_PREFIX = os.getenv("DDG_TOOL_PREFIX", "")
_TOOL_NAME_RE = re.compile(r"(?<![\w])(fetch_content|grep_content|expand_link)(?![\w])")


def _pf(text: str) -> str:
    """Prefix references to this server's tools with DDG_TOOL_PREFIX."""
    if not TOOL_PREFIX:
        return text
    return _TOOL_NAME_RE.sub(lambda m: TOOL_PREFIX + m.group(1), text)
