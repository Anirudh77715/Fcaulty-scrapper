"""
categorizer.py
==============

Assign each professor to exactly ONE primary category based on their department
and research domains.  Keyword groups are checked in a fixed order and the first
group with any match wins (per the spec).
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

# Ordered list of (category, keywords).  First category with a hit wins.
CATEGORY_KEYWORDS: List[Tuple[str, List[str]]] = [
    ("Medical / Life Sciences", [
        "medicine", "medical", "pharma", "clinical", "biology", "biochemistry",
        "neuroscience", "anatomy", "physiology", "public health", "nursing",
        "dentistry", "biomedical", "microbiology", "biotechnology", "genetics",
        "immunology",
    ]),
    ("Science & Engineering", [
        "physics", "chemistry", "mathematics", "statistics", "computer science",
        "electrical", "mechanical", "civil", "aerospace", "materials",
        "chemical engineering", "data science", "ai", "machine learning",
        "robotics", "information technology", "electronics",
    ]),
    ("Management & Business", [
        "management", "business administration", "mba", "strategy", "operations",
        "marketing", "hrm", "human resource", "organizational", "organisational",
        "entrepreneurship", "supply chain", "retail", "consumer behavior",
        "consumer behaviour",
    ]),
    ("Finance & Economics", [
        "finance", "economics", "accounting", "banking", "investment", "fintech",
        "microeconomics", "macroeconomics", "econometrics", "actuarial", "taxation",
    ]),
    ("Sustainability & Environment", [
        "sustainability", "environment", "climate", "ecology", "renewable energy",
        "green", "esg", "carbon", "forestry", "urban planning", "geography",
        "hydrology", "water resources", "energy policy",
    ]),
    ("Social Sciences & Humanities", [
        "sociology", "psychology", "history", "literature", "philosophy",
        "linguistics", "political science", "international relations", "law",
        "education", "anthropology", "journalism", "media studies", "communication",
    ]),
    ("Arts & Design", [
        "design", "architecture", "fine arts", "visual communication", "film",
        "animation", "fashion", "interior",
    ]),
]

FALLBACK_CATEGORY = "Other / Unknown"

# Pre-compile a word-boundary regex per keyword to avoid matching substrings
# (e.g. "ai" inside "maintenance", "pi" inside "pipeline").
_COMPILED: List[Tuple[str, List[Tuple[str, re.Pattern]]]] = [
    (cat, [(kw, re.compile(r"\b" + re.escape(kw) + r"\b", re.IGNORECASE)) for kw in kws])
    for cat, kws in CATEGORY_KEYWORDS
]


def categorize(department: Optional[str], research_domains: Optional[List[str]] = None) -> str:
    """Return the single best-fit category for a professor (first match wins)."""
    return categorize_with_keyword(department, research_domains)[0]


def categorize_with_keyword(
    department: Optional[str],
    research_domains: Optional[List[str]] = None,
) -> Tuple[str, Optional[str]]:
    """Like :func:`categorize` but also returns the keyword that triggered the match."""
    parts: List[str] = []
    if department:
        parts.append(department)
    if research_domains:
        parts.extend(research_domains)
    haystack = " ".join(parts).lower()

    if not haystack.strip():
        return FALLBACK_CATEGORY, None

    for category, patterns in _COMPILED:
        for keyword, pattern in patterns:
            if pattern.search(haystack):
                return category, keyword

    return FALLBACK_CATEGORY, None


if __name__ == "__main__":  # tiny manual smoke check
    samples = [
        ("Department of Computer Science and Engineering", ["Machine Learning"]),
        ("School of Management", ["Marketing", "Strategy"]),
        ("Dept. of Biochemistry", []),
        ("Department of Economics", ["Econometrics"]),
        ("", []),
    ]
    for dept, rd in samples:
        print(f"{dept!r:55} {rd} -> {categorize(dept, rd)}")
