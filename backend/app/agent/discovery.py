"""Bounded, credential-free research results. Treat source text as untrusted data."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..api.charts import get_charts
from ..charts import provider_for
from ..charts.youtube import YoutubeProvider, within_period
from ..config import get_settings
from ..db import get_sessionmaker
from ..downloader.options import equivalent_source_ids
from ..models import (
    AgentWorkflow,
    CreatorObservation,
    TrendSample,
    UploadTask,
    Video,
    iso_utc,
    utcnow,
)
from ..uploader.worker import submission_state
from .policy import Blocked, Creator, Platform, Policy, Source, read_policy, source_url

_SOURCE = TypeAdapter(Source)
_CREATOR = TypeAdapter(Creator)


def find_video(session: Session, source: str) -> Video | None:
    platform, key = source.split(":")
    return session.scalar(select(Video).where(
        Video.platform == platform, Video.source_id.in_(equivalent_source_ids(platform, key)),
    ))


def _candidate(platform: str, item: dict, policy: Policy) -> dict:
    source = f"{platform}:{item['source_id']}"
    try:
        _SOURCE.validate_python(source)
    except ValidationError:
        source = ""
    raw_id = item["extra"].get("channel_id") if platform == "youtube" else item["extra"].get("mid")
    try:
        creator = _CREATOR.validate_python(f"{platform}:{raw_id}")
    except ValidationError:
        creator = ""
    grant = policy.grant_for(source, creator)
    result = {
        "title": item["title"][:250], "published": item["published"][:50],
        "rank": item["extra"].get("rank"),
    }
    if not item["downloadable"]:
        return {**result, "kind": "topic", "heat": item["views"], "item": item["title"][:160]}
    return {
        **result, "kind": "video", "source": source or None, "item": source,
        "url": source_url(source) if source else None,
        "author": item["author"][:100], "creator": creator or None, "channel_id": item["extra"].get("channel_id"),
        "views": item["views"], "likes": item["likes"], "duration_seconds": item["duration"],
        "has_grant": bool(grant and grant.valid),
    }


def _observe_creators(items: list[dict], observed: str, policy: Policy) -> None:
    if not policy.creator_grants:
        return
    instant = datetime.fromisoformat(observed).astimezone(UTC).replace(tzinfo=None)
    rows = [
        {"source": i["source"], "creator": i["creator"], "observed_at": instant}
        for i in items if i.get("source") and i.get("creator")
    ]
    if rows:
        with get_sessionmaker()() as session:
            session.execute(delete(CreatorObservation).where(
                CreatorObservation.observed_at < utcnow() - timedelta(days=1)))
            stmt = insert(CreatorObservation).values(rows)
            session.execute(stmt.on_conflict_do_update(
                index_elements=["source"], set_={"creator": stmt.excluded.creator, "observed_at": instant},
                where=CreatorObservation.observed_at < instant,
            ))
            session.commit()


def _sample(chart: str, observed: str, items: list[dict]) -> None:
    instant = datetime.fromisoformat(observed).astimezone(UTC).replace(tzinfo=None)
    rows = [
        {"chart": chart, "item": i["item"], "observed_at": instant,
         "rank": i["rank"] or rank, "metric": i.get("heat", i.get("views", 0))}
        for rank, i in enumerate(items, start=1) if i["item"]
    ]
    if not rows:
        return
    with get_sessionmaker()() as session:
        session.execute(delete(TrendSample).where(TrendSample.observed_at < utcnow() - timedelta(days=14)))
        session.execute(insert(TrendSample).values(rows).on_conflict_do_nothing())
        session.commit()


def history(chart: str, item: str, limit: int) -> dict:
    with get_sessionmaker()() as session:
        rows = list(session.scalars(select(TrendSample).where(
            TrendSample.chart == chart, TrendSample.item == item,
            TrendSample.observed_at >= utcnow() - timedelta(days=14),
        ).order_by(TrendSample.observed_at.desc()).limit(limit)))
        return {"chart": chart, "item": item, "samples": [
            {"at": iso_utc(row.observed_at), "rank": row.rank, "metric": row.metric}
            for row in reversed(rows)
        ]}


def _chart(platform: Platform, category: str, period: str, limit: int, *, trending: bool) -> dict:
    provider = provider_for(platform)
    normalized = provider.normalize(category, period)
    if (category and normalized[0] != category) or (period and normalized[1] != period):
        raise Blocked("Unsupported category or period. Check get_operator_status.")
    category, period = normalized
    result = get_charts(platform, category, period)
    chart = f"{platform}/{category}/{period}"
    policy = read_policy()
    items = []
    for item in result["items"]:
        if platform == "youtube" and not trending and not within_period(item["published"], item["extra"], period):
            continue
        items.append(_candidate(platform, item, policy))
    if result["fetched_at"] and not result["degraded"]:
        _observe_creators(items, result["fetched_at"], policy)
        if trending:
            _sample(chart, result["fetched_at"], items)
    return {
        "chart": chart, "observed_at": result["fetched_at"], "cached": result["cached"],
        "degraded": result["degraded"], "items": items[:limit],
    }


def trending_topics(platform: Platform, category: str, period: str, limit: int) -> dict:
    if category.startswith("custom:"):
        raise Blocked("Use search_videos for keywords or tags.")
    return _chart(platform, category, period, limit, trending=True)


def search_videos(platform: Platform, query: str, period: str, channel_id: str, year: int | None, limit: int) -> dict:
    query = query.strip()
    if not query and not channel_id:
        raise Blocked("Specify a keyword or a YouTube channel ID.")
    if platform != "youtube":
        if channel_id or year or period != "all_time":
            raise Blocked("Channel, year and time windows are YouTube-only.")
        if platform == "tiktok":
            query = query.lstrip("#")
            if not query or any(c.isspace() for c in query):
                raise Blocked("TikTok requires a single tag.")
        period = ""
    if not channel_id and not year:
        return _chart(platform, f"custom:{query}", period, limit, trending=False)
    if year and period != "all_time":
        raise Blocked("Choose either a year or a relative time window.")
    settings = get_settings()
    if not settings.youtube.api_key:
        raise Blocked("Channel and year searches require an owner-configured YouTube Data API key.")
    policy = read_policy()
    rows = YoutubeProvider(settings).search_official(query, period, channel_id=channel_id, year=year)
    items = []
    for row in rows:
        if channel_id and row.extra.get("channel_id") != channel_id:
            continue
        timestamp = row.extra.get("published_ts") or 0
        if year and datetime.fromtimestamp(timestamp, UTC).year != year:
            continue
        if within_period(row.published, row.extra, period):
            items.append(_candidate(platform, row.to_dict(), policy))
    observed = iso_utc(utcnow())
    _observe_creators(items, observed, policy)
    return {"observed_at": observed, "cached": False, "degraded": False, "items": items[:limit]}


def library(query: str, limit: int) -> dict:
    if not read_policy().share_library:
        raise Blocked("Library search is disabled by the owner.")
    with get_sessionmaker()() as session:
        rows = session.scalars(select(Video).where(
            Video.title.icontains(query, autoescape=True) | Video.uploader.icontains(query, autoescape=True),
        ).order_by(Video.id.desc()).limit(limit))
        return {"items": [
            {"source": f"{v.platform}:{v.source_id.removesuffix('_p1') if v.platform == 'bilibili' else v.source_id}",
             "title": v.title[:250], "author": v.uploader[:100], "duration_seconds": v.duration}
            for v in rows
        ]}


def inspect_source(source: Source) -> dict:
    policy = read_policy()
    with get_sessionmaker()() as session:
        creator = policy.observed_creator(session, source)
    grant = policy.grant_for(source, creator)
    allowed = None
    if grant and grant.valid:
        allowed = {
            "languages": grant.languages, "modes": grant.modes, "platforms": grant.platforms,
            "expires_at": iso_utc(grant.expires_at), "share_transcript": grant.share_transcript,
            "auto_publish": {name: rule.visibility for name, rule in grant.auto_publish.items()},
        }
    result = {"source": source, "url": source_url(source), "grant": allowed, "creator": creator or None}
    if not allowed and not policy.share_library:
        return result
    with get_sessionmaker()() as session:
        video = find_video(session, source)
        result["workflows"] = [
            {"id": row.id, "status": row.status, "target_language": row.plan["target_language"],
             "platforms": [t["platform"] for t in row.plan["targets"]]}
            for row in session.scalars(select(AgentWorkflow).where(
                AgentWorkflow.source == source).order_by(AgentWorkflow.created_at.desc()).limit(20))
        ]
        result["in_library"] = video is not None
        if video:
            result.update(
                title=video.title[:250], author=video.uploader[:100], duration_seconds=video.duration,
                views=video.view_count, likes=video.like_count, published=video.upload_date,
                uploads=[
                    {"platform": row.platform, "language": row.language, "status": row.status,
                     "submission_state": submission_state(row), "visibility": row.visibility}
                    for row in session.scalars(select(UploadTask).where(
                        UploadTask.video_id == video.id).order_by(UploadTask.id.desc()).limit(20))
                ],
            )
        return result
