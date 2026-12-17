from __future__ import annotations

import json
import tempfile
from datetime import date
from pathlib import Path

from .config import SOURCES, cadence_label, today_utc
from .models import Digest, SiteStats, SourceSnapshot, Story

FETCH_STATUS_FILE = "fetch-status.json"


def _snapshot_parts(path: Path) -> tuple[str, date] | None:
    """Extract a source key and date from a snapshot filename."""
    stem = path.stem
    if not stem.startswith("source_"):
        return None
    source, separator, raw_date = stem.removeprefix("source_").rpartition("_")
    if not separator or not source:
        return None
    try:
        return source, date.fromisoformat(raw_date)
    except ValueError:
        return None


def snapshot_path(source: str, date_obj: date, data_dir: Path) -> Path:
    return data_dir / f"source_{source}_{date_obj.isoformat()}.json"


def list_snapshot_dates(source: str, data_dir: Path) -> list[date]:
    dates: list[date] = []
    for path in data_dir.glob(f"source_{source}_*.json"):
        parts = _snapshot_parts(path)
        if parts and parts[0] == source:
            dates.append(parts[1])
    return sorted(dates)


def load_snapshot(source: str, date_obj: date, data_dir: Path) -> SourceSnapshot | None:
    path = snapshot_path(source, date_obj, data_dir)
    if not path.exists():
        return None
    try:
        return SourceSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_latest_snapshot(source: str, data_dir: Path) -> SourceSnapshot | None:
    dates = list_snapshot_dates(source, data_dir)
    # Walk back past unreadable snapshots so one corrupt file can't shadow
    # good history (and report the source as unavailable instead of current).
    for day in reversed(dates):
        snap = load_snapshot(source, day, data_dir)
        if snap is not None:
            return snap
    return None


def last_fetched(source: str, data_dir: Path) -> date | None:
    dates = list_snapshot_dates(source, data_dir)
    return dates[-1] if dates else None


def last_checked(source: str, data_dir: Path) -> date | None:
    """Last successful upstream check, independent of when content changed."""
    report = load_fetch_report(data_dir)
    rows = report.get("sources")
    entry = rows.get(source) if isinstance(rows, dict) else None
    if isinstance(entry, dict):
        checked = _status_date(entry.get("checked_date"))
        if checked is not None:
            return checked
    # Legacy reports and archives predate the checked_date field.
    return last_fetched(source, data_dir)


def save_snapshot(snapshot: SourceSnapshot, data_dir: Path) -> Path:
    path = snapshot_path(snapshot.source, snapshot.date, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=data_dir,
            prefix=f".{path.name}.",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(snapshot.model_dump_json(indent=2))
        temp_path.replace(path)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
    return path


def dedupe_stories(stories: list[Story]) -> list[Story]:
    """Keep the first story per archive identity (external_id or url).

    Every downstream key (archive dedupe, digest cards, RSS guid, search
    records) treats ``external_id or url`` as a story's identity. Enforcing it
    here keeps feeds that repeat an id/url from producing duplicate cards and
    duplicate RSS guids.
    """
    seen: set[str] = set()
    unique: list[Story] = []
    for story in stories:
        key = story.external_id or story.url
        if key in seen:
            continue
        seen.add(key)
        unique.append(story)
    return unique


def unseen_stories(snapshot: SourceSnapshot, data_dir: Path) -> list[Story]:
    """Stories not already archived for this source (keyed on external_id/url).

    A rolling feed (blog RSS, HN top stories) always returns the same recent
    entries on consecutive fetches; each daily snapshot would otherwise pile up
    near-duplicates in the archive. This keeps only genuinely new stories, so
    an archive page reads as "what was published that day".
    """
    archived: set[str] = set()
    same_day: list[Story] = []
    for snapshot_date in list_snapshot_dates(snapshot.source, data_dir):
        prior = load_snapshot(snapshot.source, snapshot_date, data_dir)
        if prior:
            if snapshot_date == snapshot.date:
                same_day = prior.stories
                continue
            archived.update(s.external_id or s.url for s in prior.stories)
    fresh = dedupe_stories(
        [s for s in snapshot.stories if (s.external_id or s.url) not in archived]
    )
    # Preserve an existing same-day edition and append newly observed stories.
    same_day = dedupe_stories(same_day)
    same_day_ids = {s.external_id or s.url for s in same_day}
    return same_day + [s for s in fresh if (s.external_id or s.url) not in same_day_ids]


def load_fetch_report(data_dir: Path) -> dict:
    """Load the last fetch report, if the fetch job has written one."""
    path = data_dir / FETCH_STATUS_FILE
    if not path.is_file():
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return report if isinstance(report, dict) else {}


def save_fetch_report(day: date, data_dir: Path, statuses: dict[str, dict]) -> Path:
    """Atomically persist the build-time source fetch report."""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / FETCH_STATUS_FILE
    temp_path: Path | None = None
    payload = {"date": day.isoformat(), "sources": statuses}
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=data_dir,
            prefix=f".{path.name}.",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(payload, temp_file, indent=2, ensure_ascii=False)
            temp_file.write("\n")
        temp_path.replace(path)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
    return path


def _status_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def fetch_status(data_dir: Path) -> dict:
    """Return display-ready source freshness information for pages and APIs.

    A missing report is treated as a healthy legacy checkout when a snapshot
    exists. This keeps old archives usable while newer fetch jobs add precise
    stale/unavailable diagnostics.
    """
    report = load_fetch_report(data_dir)
    report_sources = report.get("sources")
    if not isinstance(report_sources, dict):
        report_sources = {}
    report_date = _status_date(report.get("date"))
    # Age every source against the report's own date, falling back to today so
    # a checkout with no report still gets a meaningful overdue check.
    reference = report_date or today_utc()

    sources: dict[str, dict] = {}
    for source, cfg in SOURCES.items():
        snapshot = load_latest_snapshot(source, data_dir)
        entry = report_sources.get(source)
        if not isinstance(entry, dict):
            entry = {}

        state = entry.get("state")
        if state not in {"ok", "stale", "unavailable", "skipped", "unknown"}:
            state = "unknown" if snapshot else "unavailable"
        snapshot_date = _status_date(entry.get("snapshot_date"))
        if snapshot_date is None and snapshot:
            snapshot_date = snapshot.date
        if (
            state == "ok"
            and snapshot is None
            and _status_date(entry.get("checked_date")) is None
        ):
            state = "unavailable"
        # A source only counts as on-schedule while its snapshot is still
        # within cadence. "skipped" records what the *last* fetch run decided,
        # so a weekly source can read as healthy for days after it silently
        # stopped being fetched (e.g. an upstream outage on its one weekday).
        checked_date = _status_date(entry.get("checked_date")) or snapshot_date
        overdue_by = 0
        if checked_date is not None:
            overdue_by = (reference - checked_date).days - int(cfg["cadence_days"])
        if overdue_by > 0 and state in {"ok", "skipped"}:
            state = "stale"
        raw_stories = entry.get("stories", len(snapshot.stories) if snapshot else 0)
        try:
            stories_count = int(raw_stories)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            stories_count = len(snapshot.stories) if snapshot else 0

        labels = {
            "ok": "Current",
            "stale": "Overdue · retrying daily",
            "unavailable": "Unavailable",
            "skipped": "On schedule",
            "unknown": "No fetch report",
        }
        detail = str(entry.get("error", ""))[:240]
        if state == "stale" and overdue_by > 0 and not detail:
            detail = (
                f"No successful check in {overdue_by + int(cfg['cadence_days'])} days "
                f"(usual cadence {cfg['cadence_days']}d); retrying daily until current."
            )
        sources[source] = {
            "key": source,
            "label": cfg["label"],
            "state": state,
            "state_label": labels[state],
            "snapshot_date": snapshot_date,
            "checked_date": checked_date,
            "stories": stories_count,
            "detail": detail,
            "is_issue": state in {"stale", "unavailable"},
        }

    snapshot_dates = [
        row["snapshot_date"] for row in sources.values() if row["snapshot_date"]
    ]
    latest_snapshot = max(snapshot_dates) if snapshot_dates else None
    oldest_snapshot = min(snapshot_dates) if snapshot_dates else None
    return {
        "date": report_date,
        "latest_snapshot": latest_snapshot,
        # The oldest snapshot still feeding the edition. A digest merges each
        # source's latest stories, so the edition spans a range: arXiv is
        # weekly while HN is daily, and on any given day the slowest source
        # decides how far back the edition really reaches.
        "oldest_snapshot": oldest_snapshot,
        "has_issues": any(row["is_issue"] for row in sources.values()),
        "sources": sources,
    }


def load_all_snapshots(data_dir: Path) -> list[SourceSnapshot]:
    sources = sorted(
        {
            parts[0]
            for path in data_dir.glob("source_*_*.json")
            if (parts := _snapshot_parts(path))
        }
    )
    snapshots: list[SourceSnapshot] = []
    for source in sources:
        for date_obj in list_snapshot_dates(source, data_dir):
            snap = load_snapshot(source, date_obj, data_dir)
            if snap:
                snapshots.append(snap)
    return snapshots


def latest_stories_by_source(data_dir: Path) -> dict[str, list[Story]]:
    """Latest fetch of every source that has been archived."""
    return {
        s.source: s.stories
        for s in (load_latest_snapshot(s, data_dir) for s in sorted(_sources(data_dir)))
        if s
    }


def _sources(data_dir: Path) -> list[str]:
    return sorted(
        {
            parts[0]
            for path in data_dir.glob("source_*_*.json")
            if (parts := _snapshot_parts(path))
        }
    )


def latest_stories(
    source: str, data_dir: Path, limit: int | None = None
) -> list[Story]:
    """The latest ``limit`` distinct stories archived for a source.

    Snapshots only archive genuinely new stories (see `unseen_stories`), so the
    newest snapshot alone under-represents rolling sources — a story that stays
    on a blog or GitHub's trending list for several days is archived once and
    then drops out of the digest. Merge newest-first, backfilling from older
    snapshots (deduplicated by external_id/url) until the source's limit is
    reached.
    """
    cap = limit if limit is not None else int(SOURCES.get(source, {}).get("limit", 20))
    if cap is not None and cap <= 0:
        return []
    seen: set[str] = set()
    merged: list[Story] = []
    for snapshot_date in reversed(list_snapshot_dates(source, data_dir)):
        snapshot = load_snapshot(source, snapshot_date, data_dir)
        if snapshot is None:
            continue
        # Only stories not already kept by a *newer* snapshot (dedupe across
        # editions, not within one — a day's own listing keeps its full order).
        fresh = {s.external_id or s.url for s in snapshot.stories} - seen
        if not fresh:
            continue
        for story in snapshot.stories:
            if (story.external_id or story.url) not in fresh:
                continue
            merged.append(story)
            if cap is not None and len(merged) >= cap:
                return merged
        seen |= fresh
    return merged


def sibling_snapshots(
    source: str, date_obj: date, data_dir: Path
) -> tuple[SourceSnapshot | None, SourceSnapshot | None]:
    """The snapshots adjacent to ``date_obj`` for this source (nav arrows).

    Loads only this source's snapshots instead of materializing the whole
    archive, which keeps snapshot navigation fast on large histories.
    """
    dates = list_snapshot_dates(source, data_dir)
    if date_obj not in dates:
        return None, None
    index = dates.index(date_obj)
    previous = load_snapshot(source, dates[index - 1], data_dir) if index > 0 else None
    following = (
        load_snapshot(source, dates[index + 1], data_dir)
        if index < len(dates) - 1
        else None
    )
    return previous, following


def combined_digest(data_dir: Path, day: date | None = None) -> Digest | None:
    """A Digest combining the latest stories from every source (for RSS/markdown).

    Sources are interleaved round-robin so one source (e.g. a large HN pull)
    doesn't dominate the top of the feed.

    The digest is dated from the newest snapshot actually archived, so a
    published page never claims a later date than its own data.

    Empty-archive contract: returns None when there are no stories. The live
    home page synthesizes an empty edition for a friendly first-run; the
    static build exits (Pages needs data), and feed/digest endpoints 404
    while search returns [].
    """
    per_source: list[list[Story]] = []
    latest: date | None = None
    for source in SOURCES:
        snap = load_latest_snapshot(source, data_dir)
        if snap is None:
            continue
        stories = latest_stories(source, data_dir)
        if stories:
            per_source.append(stories)
            if latest is None or snap.date > latest:
                latest = snap.date
    stories = interleave(per_source)
    if not stories:
        return None
    return Digest(date=day or latest or today_utc(), stories=stories)


def interleave(groups: list[list[Story]]) -> list[Story]:
    """Round-robin across groups so every group appears early in the result."""
    result: list[Story] = []
    remaining = [list(g) for g in groups if g]
    while remaining:
        still_going: list[list[Story]] = []
        for group in remaining:
            result.append(group.pop(0))
            if group:
                still_going.append(group)
        remaining = still_going
    return result


def source_registry(data_dir: Path) -> list[dict]:
    """Registry rows for the Sources page: config plus latest snapshot info."""
    rows: list[dict] = []
    status_by_source = fetch_status(data_dir)["sources"]
    for key, cfg in SOURCES.items():
        snap = load_latest_snapshot(key, data_dir)
        status = status_by_source[key]
        cadence = cadence_label(key)
        detail = status["detail"]
        if not detail and status["state"] == "skipped":
            detail = f"Nothing due at last check ({cadence} cadence)."
        rows.append(
            {
                "key": key,
                "label": cfg.get("label") or key,
                "tag": cfg.get("tag") or key,
                "url": cfg.get("url"),
                "cadence": cadence,
                "limit": cfg.get("limit"),
                "last_fetched": snap.date if snap else None,
                "last_checked": status["checked_date"],
                "stories": len(snap.stories) if snap else 0,
                "state": status["state"],
                "state_label": status["state_label"],
                "status_detail": detail,
                "is_issue": status["is_issue"],
            }
        )
    return rows


def site_stats(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> SiteStats:
    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    total = 0
    by_source: dict[str, int] = {}
    snapshots_by_source: dict[str, int] = {}
    for snap in snapshots:
        snapshots_by_source[snap.source] = snapshots_by_source.get(snap.source, 0) + 1
        for story in snap.stories:
            total += 1
            by_source[story.source] = by_source.get(story.source, 0) + 1
    dates = [s.date for s in snapshots]
    return SiteStats(
        total_stories=total,
        editions=len(snapshots),
        first_edition=min(dates) if dates else None,
        last_edition=max(dates) if dates else None,
        by_source=dict(sorted(by_source.items())),
        snapshots_by_source=dict(sorted(snapshots_by_source.items())),
    )


def weekly_trends(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> list[dict]:
    """Story counts by source per ISO week, for the stats trends table.

    Returns a list of dicts (oldest first):
      {"week": "2026-W32", "start": date, "end": date,
       "counts": {"hn": 25, ...}, "total": 27}
    """
    from collections import defaultdict

    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    buckets: dict[tuple[int, int], dict] = {}
    for snap in snapshots:
        iso = snap.date.isocalendar()
        key = (iso.year, iso.week)
        bucket = buckets.setdefault(key, {"counts": defaultdict(int), "dates": set()})
        bucket["dates"].add(snap.date)
        for story in snap.stories:
            bucket["counts"][story.source] += 1
    rows: list[dict] = []
    for (year, week_num), bucket in sorted(buckets.items()):
        counts = dict(sorted(bucket["counts"].items()))
        rows.append(
            {
                "week": f"{year}-W{week_num:02d}",
                "start": min(bucket["dates"]),
                "end": max(bucket["dates"]),
                "counts": counts,
                "total": sum(counts.values()),
            }
        )
    return rows


def daily_counts(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> list[dict]:
    """Total story counts per calendar day, zero-filled across the archive span.

    Returns a list of dicts (oldest first), one per day from the first to the
    last snapshot date: {"date": date, "count": int}. Days with no snapshots
    are included with a count of 0 so the stats chart shows gaps.
    """
    from collections import defaultdict
    from datetime import timedelta

    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    counts: dict[date, int] = defaultdict(int)
    for snap in snapshots:
        counts[snap.date] += len(snap.stories)
    if not counts:
        return []
    first = min(counts)
    last = max(counts)
    rows: list[dict] = []
    day = first
    while day <= last:
        rows.append({"date": day, "count": counts[day]})
        day += timedelta(days=1)
    return rows


def top_domains(
    data_dir: Path,
    limit: int = 10,
    snapshots: list[SourceSnapshot] | None = None,
) -> list[tuple[str, int]]:
    """Most common story URL hostnames across all archived snapshots."""
    from collections import Counter
    from urllib.parse import urlparse

    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    counter: Counter[str] = Counter()
    for snap in snapshots:
        for story in snap.stories:
            host = urlparse(story.url).netloc
            host = host.removeprefix("www.")
            if host:
                counter[host] += 1
    return counter.most_common(limit)


def arxiv_category_counts(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> list[tuple[str, int]]:
    """Most common arXiv primary categories across archived arXiv stories."""
    from collections import Counter

    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    counter: Counter[str] = Counter()
    for snap in snapshots:
        for story in snap.stories:
            if story.category:
                counter[story.category] += 1
    return counter.most_common()


def days_archiving(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> int:
    """Number of calendar days spanned by the archive (1 if a single day)."""
    dates = [
        s.date
        for s in (load_all_snapshots(data_dir) if snapshots is None else snapshots)
    ]
    if not dates:
        return 0
    return (max(dates) - min(dates)).days + 1


def fetch_health(
    data_dir: Path, snapshots: list[SourceSnapshot] | None = None
) -> list[dict]:
    """Per-source fetch success: actual snapshots vs expected by cadence.

    Expected count = number of fetch dates the source's cadence implies,
    anchored at the source's own first snapshot and spanning through the
    most recent archive date.
    """
    from datetime import timedelta

    from .config import SOURCES

    snapshots = load_all_snapshots(data_dir) if snapshots is None else snapshots
    if not snapshots:
        return []
    by_source: dict[str, list] = {}
    for snap in snapshots:
        by_source.setdefault(snap.source, []).append(snap.date)

    last_archive = max(s.date for s in snapshots)
    rows: list[dict] = []
    for source in sorted(SOURCES):
        cfg = SOURCES[source]
        actual = sorted(by_source.get(source, []))
        expected = 0
        if actual:
            first = actual[0]
            weekday = cfg.get("weekday")
            day = first
            if weekday is not None:
                delta = (weekday - day.weekday()) % 7
                day += timedelta(days=delta)
            while day <= last_archive:
                expected += 1
                day += timedelta(days=cfg["cadence_days"])
        rate = min(len(actual) / expected * 100, 100.0) if expected else 100.0
        rows.append(
            {
                "source": source,
                "expected": expected,
                "actual": len(actual),
                "rate": round(rate, 1),
                "last_fetched": actual[-1] if actual else None,
            }
        )
    return rows
