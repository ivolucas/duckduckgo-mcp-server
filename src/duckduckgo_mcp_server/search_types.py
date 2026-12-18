"""Search result types and SafeSearch modes."""
from dataclasses import dataclass
from enum import Enum



class SafeSearchMode(Enum):
    """DuckDuckGo SafeSearch modes"""
    STRICT = "1"      # kp=1: Strict filtering (most restrictive)
    MODERATE = "-1"   # kp=-1: Moderate filtering (default)
    OFF = "-2"        # kp=-2: No filtering


@dataclass
class SearchResult:
    title: str
    link: str
    snippet: str
    position: int
