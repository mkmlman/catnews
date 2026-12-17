from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import (
    DATA_DIR,
    FETCH_ATTEMPTS,
    FETCH_BACKOFF_SECONDS,
    REQUEST_TIMEOUT,
    SOURCES,
    USER_AGENT,
    today_utc,
)
from app.fetchers import get_fetcher
from app.models import SourceSnapshot, Story
from app.store import (
    dedupe_stories,
    last_checked,
    last_fetched,
    load_latest_snapshot,
    save_fetch_report,
    save_snapshot,
    unseen_stories,
)


def load_curation(day: date, data_dir: Path) -> dict:
    """Load optional curation overrides from data/curation_YYYY-MM-DD.json.

    Shape: {"stories": {"<source>:<external_id>": {"why_read": "...", "summary": "..."}}}
    Returns {} on missing/malformed files so schema drift can't crash a fetch.
    """
    path = data_dir / f"curation_{day.isoformat()}.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        print(f"[catnews] warning: could not parse curation file {path}")
        return {}
    if not isinstance(data, dict):
        print(f"[catnews] warning: curation file {path} must be an object")
        return {}
    stories = data.get("stories", {})
    if stories is None:
        return {}
    if not isinstance(stories, dict):
        print(f"[catnews] warning: curation 'stories' must be an object in {path}")
        return {}
    return stories


def apply_curation(stories: list[Story], curation: dict) -> list[Story]:
    if not isinstance(curation, dict):
        return stories
    for story in stories:
        key = f"{story.source}:{story.external_id}" if story.external_id else story.url
        overrides = curation.get(key) or curation.get(story.url)
        if not isinstance(overrides, dict) or not overrides:
            continue
        why = overrides.get("why_read")
        if isinstance(why, str) and why.strip():
            story.why_read = why
        summary = overrides.get("summary")
        if isinstance(summary, str) and summary.strip():
            story.summary = summary
    return stories


async def fetch_one(
    client,
    source: str,
    limit: int,
    day: date,
    data_dir: Path,
    *,
    apply_curation_overrides: bool = True,
) -> SourceSnapshot:
    try:
        fn = get_fetcher(SOURCES[source])
    except KeyError as exc:
        # Unknown type:key is a config error, not transient — fail fast
        # so build_with_status marks the source stale/unavailable.
        raise RuntimeError(str(exc)) from exc
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            stories = dedupe_stories(await fn(client))[:limit]
            if apply_curation_overrides:
                stories = apply_curation(stories, load_curation(day, data_dir))
            return SourceSnapshot(source=source, date=day, stories=stories)
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            if attempt >= FETCH_ATTEMPTS or not _retryable(exc):
                raise
            delay = _retry_delay(exc, attempt)
            print(
                f"[catnews] {source} attempt {attempt}/{FETCH_ATTEMPTS} failed; "
                f"retrying in {delay:g}s: {exc}"
            )
            await asyncio.sleep(delay)
    raise AssertionError("fetch retry loop exhausted without returning or raising")


_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return isinstance(exc, httpx.TransportError)


def _retry_delay(exc: Exception, attempt: int) -> float:
    if isinstance(exc, httpx.HTTPStatusError):
        retry_after = exc.response.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), 60.0))
            except ValueError:
                pass
    return FETCH_BACKOFF_SECONDS * (2 ** (attempt - 1))


async def build(
    day: date,
    data_dir: Path,
    sources: list[str],
    limits: dict[str, int],
    *,
    apply_curation_overrides: bool = True,
) -> list[SourceSnapshot]:
    snapshots, _ = await build_with_status(
        day,
        data_dir,
        sources,
        limits,
        apply_curation_overrides=apply_curation_overrides,
    )
    return snapshots


async def build_with_status(
    day: date,
    data_dir: Path,
    sources: list[str],
    limits: dict[str, int],
    *,
    apply_curation_overrides: bool = True,
) -> tuple[list[SourceSnapshot], dict[str, dict]]:
    """Fetch sources and return snapshots together with freshness diagnostics."""
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT
    ) as client:
        results = await asyncio.gather(
            *(
                fetch_one(
                    client,
                    source,
                    limits[source],
                    day,
                    data_dir,
                    apply_curation_overrides=apply_curation_overrides,
                )
                for source in sources
            ),
            return_exceptions=True,
        )
    snapshots: list[SourceSnapshot] = []
    statuses: dict[str, dict] = {}
    for source, result in zip(sources, results):
        if isinstance(result, BaseException):
            last = last_fetched(source, data_dir)
            stale_snapshot = load_latest_snapshot(source, data_dir)
            # A corrupt latest file yields a date with no readable data —
            # report unavailable, not stale.
            if last and stale_snapshot is None:
                last = None
            checked = last_checked(source, data_dir)
            statuses[source] = {
                "state": "stale" if last else "unavailable",
                "snapshot_date": last.isoformat() if last else None,
                "checked_date": checked.isoformat() if checked else None,
                "stories": len(stale_snapshot.stories) if stale_snapshot else 0,
                "error": str(result)[:240],
            }
            if last:
                print(
                    f"[catnews] WARNING: {source} fetch failed; keeping stale "
                    f"snapshot from {last}: {result}"
                )
            else:
                print(
                    f"[catnews] WARNING: {source} fetch failed; no snapshot available: {result}"
                )
            continue
        snapshots.append(result)
        statuses[source] = {
            "state": "ok",
            "snapshot_date": result.date.isoformat(),
            "checked_date": day.isoformat(),
            "stories": len(result.stories),
        }
    return snapshots, statuses


def due_sources(day: date, data_dir: Path, force: bool = False) -> list[str]:
    """Sources that haven't been fetched within their cadence (or any if force)."""
    if force:
        return list(SOURCES)
    due: list[str] = []
    for source, meta in SOURCES.items():
        last = last_checked(source, data_dir)
        if last is None:
            due.append(source)
            continue
        elapsed = (day - last).days
        if elapsed < meta["cadence_days"]:
            continue
        # Honor a preferred weekday when the source is due on schedule, but
        # don't let a missed weekday delay retries for another full cadence.
        weekday = meta.get("weekday")
        if (
            weekday is not None
            and day.weekday() != weekday
            and elapsed <= meta["cadence_days"]
        ):
            continue
        due.append(source)
    return due


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch per-source digests for catnews."
    )
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=today_utc(),
        help="Fetch date, YYYY-MM-DD",
    )
    parser.add_argument(
        "--no-curation",
        action="store_true",
        help="Skip applying data/curation_YYYY-MM-DD.json overrides",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="Cap the number of stories per source (overrides config)",
    )
    parser.add_argument(
        "--source", default=None, help="Fetch only this source (e.g. hn, registerspill)"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Fetch every source regardless of cadence",
    )
    parser.add_argument(
        "--print",
        action="store_true",
        help="Print snapshots to stdout instead of saving",
    )
    args = parser.parse_args()

    if args.source and args.source not in SOURCES:
        raise SystemExit(f"Unknown source {args.source!r}. Known: {', '.join(SOURCES)}")

    sources = (
        [args.source]
        if args.source
        else due_sources(args.date, DATA_DIR, force=args.all)
    )
    if not sources:
        statuses = {}
        for source in SOURCES:
            snapshot = load_latest_snapshot(source, DATA_DIR)
            checked = last_checked(source, DATA_DIR)
            statuses[source] = {
                "state": "skipped",
                "snapshot_date": snapshot.date.isoformat() if snapshot else None,
                "checked_date": checked.isoformat() if checked else None,
                "stories": len(snapshot.stories) if snapshot else 0,
            }
        report_path = save_fetch_report(args.date, DATA_DIR, statuses)
        print("[catnews] no sources due today; nothing to fetch.")
        print(f"[catnews] saved fetch report -> {report_path}")
        return

    limits = {
        source: (args.limit if args.limit is not None else SOURCES[source]["limit"])
        for source in sources
    }
    snapshots, statuses = asyncio.run(
        build_with_status(
            args.date,
            DATA_DIR,
            sources,
            limits,
            apply_curation_overrides=not args.no_curation,
        )
    )

    if args.print:
        print(json.dumps([s.model_dump(mode="json") for s in snapshots], indent=2))
        return

    for snap in snapshots:
        fresh = unseen_stories(snap, DATA_DIR)
        if not fresh:
            prior = load_latest_snapshot(snap.source, DATA_DIR)
            print(
                f"[catnews] {snap.source}: no new stories since last fetch; "
                "not creating a snapshot"
            )
            statuses[snap.source] = {
                "state": "ok",
                "snapshot_date": prior.date.isoformat() if prior else None,
                "checked_date": args.date.isoformat(),
                "stories": len(prior.stories) if prior else 0,
            }
            continue
        snap = snap.model_copy(update={"stories": fresh})
        path = save_snapshot(snap, DATA_DIR)
        print(f"[catnews] saved {snap.source}: {len(snap.stories)} stories -> {path}")

    # Record both attempted sources and cadence-skipped sources. The report is
    # itself static content: the build publishes it as api/fetch-status.json.
    for source in SOURCES:
        if source in statuses:
            continue
        snapshot = load_latest_snapshot(source, DATA_DIR)
        checked = last_checked(source, DATA_DIR)
        statuses[source] = {
            "state": "skipped",
            "snapshot_date": snapshot.date.isoformat() if snapshot else None,
            "checked_date": checked.isoformat() if checked else None,
            "stories": len(snapshot.stories) if snapshot else 0,
        }
    report_path = save_fetch_report(args.date, DATA_DIR, statuses)
    print(f"[catnews] saved fetch report -> {report_path}")


if __name__ == "__main__":
    main()
