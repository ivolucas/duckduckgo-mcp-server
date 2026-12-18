"""Short ref:// tokens for long result URLs."""
import hashlib
from collections import OrderedDict
from typing import Optional



REF_SCHEME = "ref://"

# URLs longer than this many characters are replaced with ref:// tokens in
# search output. 0 disables shortening.
DEFAULT_REF_URL_THRESHOLD = 120


class LinkRegistry:
    """In-memory map from short ``ref://<id>`` tokens to full URLs (issue #43).

    Some pages carry URLs hundreds of characters long, which waste model context
    every time a result list is shown. Search output replaces over-long URLs
    with a stable token derived from the URL; ``fetch_content`` resolves tokens
    transparently and ``expand_link`` returns the original. The map lives for
    the lifetime of the server process and is bounded by LRU eviction.
    """

    def __init__(self, max_entries: int = 2048):
        self.max_entries = max(1, int(max_entries))
        self._urls: "OrderedDict[str, str]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._urls)

    def clear(self) -> None:
        self._urls.clear()

    def shorten(self, url: str) -> str:
        """Register ``url`` and return its ``ref://<id>`` token.

        The id is the sha256 prefix of the URL (8 hex chars), extended only if
        that prefix is already taken by a different URL, so the same URL always
        yields the same token within a server run.
        """
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        key = digest[:8]
        for length in range(8, len(digest) + 1):
            key = digest[:length]
            existing = self._urls.get(key)
            if existing is None or existing == url:
                break
        if key in self._urls:
            self._urls.move_to_end(key)
        else:
            self._urls[key] = url
            while len(self._urls) > self.max_entries:
                self._urls.popitem(last=False)
        return f"{REF_SCHEME}{key}"

    def resolve(self, token: str) -> Optional[str]:
        """Return the URL for a ``ref://<id>`` token (or bare id), or None."""
        key = (token or "").strip()
        if key.lower().startswith(REF_SCHEME):
            key = key[len(REF_SCHEME):]
        key = key.strip("/").lower()
        url = self._urls.get(key)
        if url is not None:
            self._urls.move_to_end(key)
        return url


def is_ref_token(value: str) -> bool:
    return (value or "").strip().lower().startswith(REF_SCHEME)


def _unknown_ref_error(token: str) -> str:
    return (
        f"Error: Unknown link reference '{(token or '').strip()}'. Only ref:// tokens "
        "returned by this server's search results can be expanded, and they are "
        "forgotten when the server restarts. Run the search again to get a fresh token."
    )


# Shared by the searcher (which hands out tokens) and the fetcher (which resolves them).
links = LinkRegistry()
