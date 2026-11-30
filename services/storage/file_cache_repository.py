import time
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from services.logger import logger as logging
from services.storage.models import DownloadedFile
from utils.media_cache import build_cache_key_aliases, extract_twitter_status_id

logging = logging.bind(service="db_files")


class FileCacheRepositoryMixin:
    async def add_file(self, url: str, file_id: str, file_type: str | None) -> None:
        async with self.SessionLocal() as session:
            try:
                if self._dialect_name == "postgresql":
                    stmt = (
                        pg_insert(DownloadedFile)
                        .values(url=url, file_id=file_id, file_type=file_type)
                        .on_conflict_do_update(
                            index_elements=[DownloadedFile.url],
                            set_={
                                "file_id": file_id,
                                "file_type": file_type,
                                "date_added": func.now(),
                            },
                        )
                    )
                elif self._dialect_name == "sqlite":
                    stmt = (
                        sqlite_insert(DownloadedFile)
                        .values(url=url, file_id=file_id, file_type=file_type)
                        .on_conflict_do_update(
                            index_elements=[DownloadedFile.url],
                            set_={
                                "file_id": file_id,
                                "file_type": file_type,
                                "date_added": func.now(),
                            },
                        )
                    )
                else:
                    existing = await session.execute(select(DownloadedFile).where(DownloadedFile.url == url))
                    record = existing.scalar_one_or_none()
                    if record:
                        await session.execute(
                            update(DownloadedFile)
                            .where(DownloadedFile.url == url)
                            .values(
                                file_id=file_id,
                                file_type=file_type,
                                date_added=func.now(),
                            )
                        )
                        stmt = None
                    else:
                        stmt = DownloadedFile.__table__.insert().values(
                            url=url,
                            file_id=file_id,
                            file_type=file_type,
                        )
                if stmt is not None:
                    await session.execute(stmt)
                await session.commit()
                now = time.monotonic()
                self._file_cache[url] = (now, file_id)
                for alias in build_cache_key_aliases(url):
                    self._file_cache[alias] = (now, file_id)
            except Exception as exc:
                logging.error("Error in add_file: %s", exc)
                await session.rollback()

    async def get_file_id(self, url: str) -> str | None:
        now = time.monotonic()
        self._prune_local_caches(now)
        aliases = build_cache_key_aliases(url) or [url]

        for candidate in aliases:
            cached = self._file_cache.get(candidate)
            if cached and cached[1] is not None:
                ttl_seconds = self._file_cache_hit_ttl_seconds
                if ttl_seconds is None or now - cached[0] <= ttl_seconds:
                    self._file_cache_hits = getattr(self, "_file_cache_hits", 0) + 1
                    return cached[1]

        cached = self._file_cache.get(url)
        if cached and cached[1] is None:
            ttl_seconds = self._file_cache_miss_ttl_seconds
            if ttl_seconds is None or now - cached[0] <= ttl_seconds:
                self._file_cache_misses = getattr(self, "_file_cache_misses", 0) + 1
                return None

        async with self.SessionLocal() as session:
            try:
                if len(aliases) == 1:
                    stmt = select(DownloadedFile.file_id).where(DownloadedFile.url == url)
                else:
                    stmt = select(DownloadedFile.file_id).where(DownloadedFile.url.in_(aliases)).limit(1)
                result = await session.execute(stmt)
                file_id = result.scalar()

                if file_id is None:
                    tw_parsed = extract_twitter_status_id(url)
                    if tw_parsed:
                        tweet_id, suffix = tw_parsed
                        tw_stmt = (
                            select(DownloadedFile.file_id)
                            .where(DownloadedFile.url.like(f"%/status/{tweet_id}{suffix}"))
                            .limit(1)
                        )
                        tw_result = await session.execute(tw_stmt)
                        file_id = tw_result.scalar()

                self._file_cache[url] = (now, file_id)
                if file_id is not None:
                    for alias in aliases:
                        self._file_cache[alias] = (now, file_id)
                    self._file_cache_hits = getattr(self, "_file_cache_hits", 0) + 1
                else:
                    self._file_cache_misses = getattr(self, "_file_cache_misses", 0) + 1
                return file_id
            except Exception as exc:
                logging.error("Error in get_file_id: %s", exc)
                return None

    def get_file_cache_stats(self) -> dict[str, float | int]:
        hits = getattr(self, "_file_cache_hits", 0)
        misses = getattr(self, "_file_cache_misses", 0)
        total = hits + misses
        hit_rate = (hits / total * 100.0) if total > 0 else 0.0
        return {
            "hits": hits,
            "misses": misses,
            "total": total,
            "hit_rate_pct": hit_rate,
        }

    async def cleanup_expired_files(self, max_age_days: int = 30) -> int:
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(days=max(int(max_age_days), 1))
        total_deleted = 0
        batch_size = 1000

        while True:
            async with self.SessionLocal() as session:
                async with session.begin():
                    expired_ids = await session.execute(
                        select(DownloadedFile.id)
                        .where(DownloadedFile.date_added < cutoff)
                        .order_by(DownloadedFile.date_added, DownloadedFile.id)
                        .limit(batch_size)
                    )
                    ids = expired_ids.scalars().all()
                    if not ids:
                        deleted = 0
                    else:
                        result = await session.execute(
                            delete(DownloadedFile).where(DownloadedFile.id.in_(ids))
                        )
                        deleted = int(result.rowcount or 0)
            total_deleted += deleted

            if not ids or deleted < batch_size:
                break

        if total_deleted > 0:
            self._file_cache.clear()
            logging.info("cleanup_expired_files: deleted %d entries older than %d days", total_deleted, max_age_days)

        return total_deleted
