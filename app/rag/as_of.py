"""Disclosure cutoffs, separate from dates that describe financial statement periods."""
from __future__ import annotations

import re
from datetime import date

_CUTOFF = re.compile(
    r"(?:截至|截止(?:到)?|as of)\s*((?:19|20)\d{2})[年-](\d{1,2})[月-](\d{1,2})日?"
    r"(?=\s*(?:[，,。]|已?披露|已?发布|当时|可查|为止|$))", re.IGNORECASE,
)


def split_cutoff(question: str, supplied: str | None = None) -> tuple[str, str | None]:
    """Do not confuse '截至…累计' or '截至…的Total assets' with a publication cutoff."""
    dates = [date.fromisoformat(supplied)] if supplied else []
    for m in _CUTOFF.finditer(question):
        dates.append(date(*(int(x) for x in m.groups())))
    return _CUTOFF.sub(" ", question).strip(" ，,"), min(dates).isoformat() if dates else None


def available_by(doc: dict, cutoff: str) -> bool:
    meta = doc.get("metadata", {})
    # M1 legacy catalog records the publication date as report_date.
    filed = doc.get("filing_date") or meta.get("filing_date") or meta.get("report_date")
    try:
        return date.fromisoformat(str(filed)) <= date.fromisoformat(cutoff)
    except ValueError:
        return False
