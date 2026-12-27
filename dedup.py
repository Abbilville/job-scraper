"""Deduplication manager using seen_jobs.json to prevent duplicate alerts."""

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("job_alerts.dedup")


class JobDeduplicator:
    """Manages history of seen job postings to prevent duplicate alerts."""

    def __init__(
        self,
        filepath: str = "seen_jobs.json",
        max_history: int = 3000,
        repost_cooldown_days: int = 14,
        ttl_days: Optional[int] = 30,
    ):
        self.filepath = filepath
        self.max_history = max_history
        self.repost_cooldown_days = repost_cooldown_days
        self.ttl_days = ttl_days
        self.seen_data: Dict[str, Dict[str, Any]] = {}
        self._seen_urls: Set[str] = set()
        self._seen_fingerprints: Dict[Tuple[str, str], datetime] = {}
        self.dirty = False
        self.load()

    def _normalize_key(self, job_or_id: Any) -> str:
        if isinstance(job_or_id, dict):
            # Prefer id, fallback to job_url or job_url_direct
            key = job_or_id.get("id") or job_or_id.get("job_url") or job_or_id.get("job_url_direct")
        else:
            key = str(job_or_id) if job_or_id is not None else ""
        return str(key).strip()

    @staticmethod
    def _normalize_text(value: Any) -> str:
        if value is None:
            return ""
        text = str(value).strip().lower()
        if not text:
            return ""
        tokens = [re.sub(r"^[\W_]+|[\W_]+$", "", tok) for tok in re.split(r"\s+", text)]
        return " ".join(tok for tok in tokens if tok)

    @staticmethod
    def _normalize_fingerprint(title: Any, company: Any) -> Optional[Tuple[str, str]]:
        """Normalize (title, company) into a deduplication fingerprint (company, title)."""
        norm_title = JobDeduplicator._normalize_text(title)
        norm_company = JobDeduplicator._normalize_text(company)
        if not norm_title or not norm_company:
            return None
        return (norm_company, norm_title)

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime]:
        if not value:
            return None
        try:
            raw = str(value).strip()
            if not raw:
                return None
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None

    def _index_entry(self, entry: Dict[str, Any]) -> None:
        for url_field in ("job_url", "job_url_direct"):
            raw_url = entry.get(url_field)
            if raw_url:
                clean_url = str(raw_url).strip()
                if clean_url:
                    self._seen_urls.add(clean_url)

        first_seen_dt = self._parse_timestamp(entry.get("first_seen"))
        if first_seen_dt is not None:
            fp = self._normalize_fingerprint(entry.get("title"), entry.get("company"))
            if fp is not None:
                existing = self._seen_fingerprints.get(fp)
                if existing is None or first_seen_dt > existing:
                    self._seen_fingerprints[fp] = first_seen_dt

    def _rebuild_indexes(self) -> None:
        self._seen_urls = set()
        self._seen_fingerprints = {}
        for entry in self.seen_data.values():
            if isinstance(entry, dict):
                self._index_entry(entry)

    def load(self) -> None:
        """Load seen jobs from JSON file."""
        if not os.path.exists(self.filepath):
            logger.info("File '%s' belum ada. Riwayat seen jobs kosong.", self.filepath)
            self.seen_data = {}
            self._rebuild_indexes()
            return

        try:
            with open(self.filepath, "r", encoding="utf-8") as f:
                raw = json.load(f)

            if isinstance(raw, dict):
                # Standard format with metadata: {"jobs": {...}}
                if "jobs" in raw and isinstance(raw["jobs"], dict):
                    self.seen_data = raw["jobs"]
                else:
                    # Simple dict format: {"id": ...}
                    self.seen_data = {
                        str(k): (v if isinstance(v, dict) else {"first_seen": None})
                        for k, v in raw.items()
                    }
            elif isinstance(raw, list):
                # List format: ["id1", "id2"]
                self.seen_data = {str(item): {"first_seen": None} for item in raw}
            else:
                self.seen_data = {}

            self._rebuild_indexes()
            logger.info("Berhasil memuat %d riwayat lowongan dari '%s'.", len(self.seen_data), self.filepath)
        except Exception as exc:
            logger.warning("Gagal membaca '%s' (%s). Memulai dengan riwayat kosong.", self.filepath, exc)
            self.seen_data = {}
            self._rebuild_indexes()

    def is_seen(self, job_or_id: Any) -> bool:
        """Check if a job has already been seen by ID, URL, or recent (company, title) repost."""
        key = self._normalize_key(job_or_id)
        if key and (key in self.seen_data or key in self._seen_urls):
            return True

        if isinstance(job_or_id, dict):
            # Secondary check by URL (both job_url and job_url_direct)
            for url_field in ("job_url", "job_url_direct"):
                raw_url = job_or_id.get(url_field)
                if raw_url:
                    clean_url = str(raw_url).strip()
                    if clean_url and (clean_url in self._seen_urls or clean_url in self.seen_data):
                        return True

            # Repost cooldown check by normalized (company, title) fingerprint
            if self.repost_cooldown_days > 0:
                fp = self._normalize_fingerprint(job_or_id.get("title"), job_or_id.get("company"))
                if fp is not None:
                    last_seen = self._seen_fingerprints.get(fp)
                    if last_seen is not None:
                        if (datetime.now(timezone.utc) - last_seen) <= timedelta(days=self.repost_cooldown_days):
                            return True

        return False

    def mark_seen(self, job: Dict[str, Any], status: str = "sent") -> None:
        """Mark a single job as seen with metadata.

        status: "sent" for delivered alerts, "rejected" for jobs dropped after insight extraction
        (level / company filters) so later runs skip re-extracting them.
        """
        key = self._normalize_key(job)
        if not key:
            return

        now_iso = datetime.now(timezone.utc).isoformat()
        entry: Dict[str, Any] = {
            "title": job.get("title"),
            "company": job.get("company"),
            "location": job.get("location"),
            "site": job.get("site"),
            "job_url": job.get("job_url") or job.get("job_url_direct"),
            "date_posted": job.get("date_posted"),
            "first_seen": now_iso,
            "status": status,
        }
        self.seen_data[key] = entry
        self._index_entry(entry)
        direct_url = job.get("job_url_direct")
        if direct_url:
            clean_direct = str(direct_url).strip()
            if clean_direct:
                self._seen_urls.add(clean_direct)
        self.dirty = True

    def filter_unseen(self, jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Filter out already seen jobs and within-batch duplicates from a list."""
        unseen: List[Dict[str, Any]] = []
        batch_keys: Set[str] = set()
        batch_urls: Set[str] = set()
        batch_fingerprints: Set[Tuple[str, str]] = set()

        for job in jobs:
            if self.is_seen(job):
                continue

            key = self._normalize_key(job)
            if key and (key in batch_keys or key in batch_urls):
                continue

            urls: List[str] = []
            if isinstance(job, dict):
                for url_field in ("job_url", "job_url_direct"):
                    raw_url = job.get(url_field)
                    if raw_url:
                        clean_url = str(raw_url).strip()
                        if clean_url:
                            urls.append(clean_url)

            if any(u in batch_urls or u in batch_keys for u in urls):
                continue

            fp = (
                self._normalize_fingerprint(job.get("title"), job.get("company"))
                if isinstance(job, dict)
                else None
            )
            if fp is not None and fp in batch_fingerprints:
                continue

            unseen.append(job)
            if key:
                batch_keys.add(key)
            for u in urls:
                batch_urls.add(u)
            if fp is not None:
                batch_fingerprints.add(fp)

        logger.info(
            "Deduplikasi selesai: %d dari %d lowongan adalah lowongan baru.",
            len(unseen),
            len(jobs),
        )
        return unseen

    def _prune(self) -> None:
        """Prune entries older than ttl_days and oldest entries exceeding max_history."""
        if self.ttl_days is not None and self.ttl_days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=self.ttl_days)
            expired_keys = [
                key
                for key, entry in self.seen_data.items()
                if isinstance(entry, dict)
                and (dt := self._parse_timestamp(entry.get("first_seen"))) is not None
                and dt < cutoff
            ]
            for key in expired_keys:
                del self.seen_data[key]
            if expired_keys:
                logger.info(
                    "Memangkas %d riwayat seen jobs yang melewati TTL (%d hari).",
                    len(expired_keys),
                    self.ttl_days,
                )

        if len(self.seen_data) > self.max_history:
            overflow = len(self.seen_data) - self.max_history
            sorted_items = sorted(
                self.seen_data.items(),
                key=lambda item: (item[1].get("first_seen") or "") if isinstance(item[1], dict) else "",
            )
            for key, _ in sorted_items[:overflow]:
                del self.seen_data[key]
            logger.info("Memangkas %d riwayat seen jobs lama agar file tetap optimal.", overflow)

        self._rebuild_indexes()

    def save(self) -> None:
        """Save seen jobs to JSON file with atomic write."""
        self._prune()
        payload = {
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "total_seen": len(self.seen_data),
            "jobs": self.seen_data,
        }

        temp_filepath = f"{self.filepath}.tmp"
        try:
            with open(temp_filepath, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(temp_filepath, self.filepath)
            self.dirty = False
            logger.info("Riwayat lowongan berhasil disimpan ke '%s' (total: %d).", self.filepath, len(self.seen_data))
        except Exception as exc:
            if os.path.exists(temp_filepath):
                try:
                    os.remove(temp_filepath)
                except OSError:
                    pass
            logger.error("Gagal menyimpan riwayat seen jobs ke '%s': %s", self.filepath, exc)
            raise
