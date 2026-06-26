"""
exporter.py
===========

Write the finalised professor records to CSV (via pandas) and JSON.

``export(records, "results/iitk")`` creates:
    results/iitk_professors.csv
    results/iitk_professors.json
"""

from __future__ import annotations

import json
import os
from typing import Dict, List, Tuple

import pandas as pd

# Column order used in the CSV.
COLUMNS = [
    "id", "name", "title", "email", "email_raw", "research_domains",
    "department", "primary_category", "profile_url", "source_page", "confidence",
]


def _prepare_output_path(output: str) -> Tuple[str, str]:
    """Return (csv_path, json_path) for an output prefix, creating parent dirs."""
    output = output.strip()
    # allow either "results/iitk" or "results/iitk_professors"
    if output.endswith("_professors"):
        output = output[: -len("_professors")]
    directory = os.path.dirname(output)
    if directory:
        os.makedirs(directory, exist_ok=True)
    csv_path = f"{output}_professors.csv"
    json_path = f"{output}_professors.json"
    return csv_path, json_path


def export(records: List[Dict], output: str) -> Tuple[str, str]:
    """Write ``records`` to CSV + JSON and return the two file paths."""
    csv_path, json_path = _prepare_output_path(output)

    # --- JSON (research_domains kept as a list) ---
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=2)

    # --- CSV (research_domains flattened to "a; b; c") ---
    rows = []
    for rec in records:
        row = dict(rec)
        domains = row.get("research_domains") or []
        row["research_domains"] = "; ".join(domains) if isinstance(domains, list) else domains
        rows.append(row)

    df = pd.DataFrame(rows, columns=COLUMNS)
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")  # BOM so Excel shows unicode

    return csv_path, json_path


def category_breakdown(records: List[Dict]) -> Dict[str, int]:
    """Count professors per primary category (sorted, descending)."""
    counts: Dict[str, int] = {}
    for rec in records:
        cat = rec.get("primary_category") or "Other / Unknown"
        counts[cat] = counts.get(cat, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))
