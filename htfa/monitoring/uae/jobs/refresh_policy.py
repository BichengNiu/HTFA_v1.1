"""Small, deterministic policies shared by the daily source collectors."""
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path


def pmi_update_matches(reference: str, official: str | None,
                       update: str | None, as_of: date) -> bool:
    """A webpage edit date is not a reference month; official data takes precedence."""
    if update is None:
        return True
    try:
        ref_date = date.fromisoformat(reference + "-01")
        update_date = date.fromisoformat(update + "-01")
    except ValueError:
        return False
    if not ref_date <= update_date <= as_of:
        return False
    return update == reference or official == reference


def reusable_nepal_pdf(path: Path, record: dict, previous: dict | None) -> bool:
    """Reuse only the same already discovered historical official document."""
    if not previous or any(previous.get(key) != record.get(key)
                           for key in ("bs_year", "bs_month", "url", "detail_url")):
        return False
    try:
        content = path.read_bytes()
    except OSError:
        return False
    if not content.startswith(b"%PDF"):
        return False
    digest = previous.get("sha256")
    # Legacy manifests have no digest. The caller still parses and validates the
    # full PDF before merging and records its digest for subsequent runs.
    return digest is None or digest == sha256(content).hexdigest()


def retry_delay(retry_after: str, attempt: int, *, now: datetime,
                budget_seconds: float) -> float | None:
    """Respect Retry-After (seconds or HTTP date), within a bounded retry budget."""
    fallback = min(120, 15 * 2 ** attempt)
    delay = float(fallback)
    value = str(retry_after or "").strip()
    if value.isdecimal():
        try:
            delay = max(delay, float(value))
        except (OverflowError, ValueError):
            return None
    elif value:
        try:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            delay = max(delay, (until - now).total_seconds())
        except (TypeError, ValueError, OverflowError):
            pass
    return delay if delay <= budget_seconds else None
