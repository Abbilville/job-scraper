"""Main entry point for Job Alert Bot with multi-stream routing and negative keyword filtering."""

import argparse
from collections import Counter
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from company_filter import CompanyMatcher
from config import Config, load_config
from dedup import JobDeduplicator
from discord_notifier import DiscordNotifier
from extractor import extract_job_insights
from scraper import fetch_jobs_with_stats, fetch_linkedin_descriptions

logger = logging.getLogger("job_alerts.main")

AI_CIRCUIT_BREAKER_THRESHOLD = 3


def setup_logging(verbose: bool = False) -> None:
    """Configure console logging with clean formatting."""
    log_level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


JABODETABEK_KEYWORDS = (
    "jakarta", "tangerang", "depok", "bogor", "bekasi",
    "bsd", "bintaro", "karawaci", "serpong", "cikarang",
)

INDONESIAN_REGION_KEYWORDS = (
    "indonesia", "jakarta", "bandung", "surabaya", "yogyakarta", "jogja",
    "semarang", "medan", "tangerang", "depok", "bogor", "bekasi", "batam",
    "bali", "denpasar", "malang", "solo", "surakarta", "banten", "jawa",
    "sumatera", "kalimantan", "sulawesi", "bsd", "bintaro", "karawaci",
    "serpong", "cikarang",
)

REMOTE_KEYWORDS = (
    "remote", "wfh", "telecommute", "work from home", "anywhere",
)

GLOBAL_REMOTE_ALLOW_KEYWORDS = (
    "worldwide", "global", "anywhere", "apac", "asia pacific",
    "asia-pacific", "southeast asia", "south east asia", "sea",
)

FOREIGN_LOCATION_KEYWORDS = (
    "united states", "usa", "us", "united kingdom", "uk", "england", "scotland", "wales",
    "canada", "australia", "new zealand",
    "germany", "france", "netherlands", "spain", "italy", "poland", "ireland",
    "sweden", "switzerland", "austria", "belgium", "portugal", "czech",
    "europe", "emea", "latam", "latin america", "north america", "south america",
    "india", "brazil", "mexico", "argentina", "colombia", "chile",
    "china", "japan", "south korea", "korea", "taiwan", "hong kong",
    "singapore", "malaysia", "philippines", "vietnam", "thailand",
    "uae", "united arab emirates", "dubai", "saudi arabia", "israel", "turkey",
    "south africa", "nigeria", "kenya", "egypt", "pakistan", "bangladesh",
    "california", "texas", "new york", "florida", "washington", "illinois",
    "massachusetts", "colorado", "georgia", "virginia", "pennsylvania",
    "north carolina", "ohio", "new jersey", "arizona", "oregon", "utah",
    "minnesota", "michigan", "tennessee", "maryland", "connecticut", "nevada", "idaho",
    "london", "paris", "berlin", "munich", "amsterdam", "dublin", "toronto",
    "vancouver", "sydney", "melbourne", "san francisco", "seattle", "austin",
    "boston", "chicago", "los angeles", "houston", "bangalore", "bengaluru",
    "mumbai", "hyderabad", "manila", "kuala lumpur", "bangkok", "ho chi minh",
)

_US_STATE_ABBREV_RE = re.compile(
    r",\s*(?:al|ak|az|ar|ca|co|ct|de|fl|ga|hi|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|"
    r"ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc)\b",
    re.IGNORECASE,
)
_US_DOTTED_RE = re.compile(r"(?<!\w)u\.s\.a?(?!\w)", re.IGNORECASE)


def _matches_any_keyword(text: str, keywords: Tuple[str, ...]) -> bool:
    """Return True if any keyword appears in `text` as a whole word/phrase."""
    return any(re.search(rf"\b{re.escape(kw)}\b", text) for kw in keywords)


def _is_foreign_location(loc: str) -> bool:
    """Return True if `loc` explicitly references a foreign country, region, or US state."""
    return (
        _matches_any_keyword(loc, FOREIGN_LOCATION_KEYWORDS)
        or bool(_US_STATE_ABBREV_RE.search(loc))
        or bool(_US_DOTTED_RE.search(loc))
    )


def is_location_allowed(job: Dict[str, Any], allowed_locations: List[str]) -> bool:
    """Check if job location matches allowed locations, Jabodetabek (for Jakarta), or valid remote."""
    if not allowed_locations:
        return True

    allowed_set = {a.strip().lower() for a in allowed_locations if a.strip()}
    if not allowed_set:
        return True

    loc = str(job.get("location") or "").strip().lower()
    is_remote = bool(job.get("is_remote"))

    # If location is not provided by scraper, allow it to prevent over-filtering
    if not loc:
        return True

    matches_allowed = any(re.search(rf"\b{re.escape(allowed)}\b", loc) for allowed in allowed_set)
    if not matches_allowed and "jakarta" in allowed_set:
        matches_allowed = _matches_any_keyword(loc, JABODETABEK_KEYWORDS)
    if not matches_allowed and "indonesia" in allowed_set:
        matches_allowed = _matches_any_keyword(loc, INDONESIAN_REGION_KEYWORDS)

    # Remote / WFH jobs: allow global/local remote, but reject foreign-locked remote postings
    # (e.g., "Remote, United States" or "Austin, TX (Remote)") when targeting Indonesia/Jakarta.
    if is_remote or _matches_any_keyword(loc, REMOTE_KEYWORDS):
        targeting_id = bool(
            allowed_set & ({"indonesia", "jakarta"} | set(JABODETABEK_KEYWORDS) | set(INDONESIAN_REGION_KEYWORDS))
        )
        if not targeting_id:
            return True
        if matches_allowed or _matches_any_keyword(loc, INDONESIAN_REGION_KEYWORDS):
            return True
        if _matches_any_keyword(loc, GLOBAL_REMOTE_ALLOW_KEYWORDS):
            return True
        if _is_foreign_location(loc):
            return False
        return True

    return matches_allowed


def is_title_excluded(title: str, exclude_keywords: List[str]) -> Tuple[bool, Optional[str]]:
    """Check if job title contains any forbidden exclusion keyword."""
    title_clean = title.strip()
    for kw in exclude_keywords:
        clean_kw = kw.strip()
        if not clean_kw:
            continue
        if re.search(rf"\b{re.escape(clean_kw)}\b", title_clean, re.IGNORECASE):
            return True, clean_kw
    return False, None


def _match_stream_keywords(text: str, streams: Dict[str, Any]) -> Optional[str]:
    """Return the first stream in `streams` whose keyword matches `text` as a whole word/phrase."""
    if not text:
        return None
    for stream_key, meta in streams.items():
        if not isinstance(meta, dict):
            continue
        for kw in meta.get("keywords", []):
            clean = str(kw).strip()
            if clean and re.search(rf"(?<!\w){re.escape(clean)}(?!\w)", text, re.IGNORECASE):
                return stream_key
    return None


def is_title_stream_relevant(job: Dict[str, Any], routing_cfg: Dict[str, Any]) -> bool:
    """Return True if the job title itself matches at least one configured stream keyword.

    Matches TITLE ONLY (ignoring `matched_query`) so irrelevant titles returned by broad
    search queries (e.g. 'Sales ADP Manager' for a 'Product Manager' search) are rejected.
    """
    streams = routing_cfg.get("streams") or {}
    if not streams:
        return True
    title = str(job.get("title") or "").strip()
    return _match_stream_keywords(title, streams) is not None


def classify_stream(
    job: Dict[str, Any],
    routing_cfg: Dict[str, Any],
    allow_fallback: bool = True,
) -> Optional[str]:
    """Classify job into a configured stream.

    Matches the job title first across `routing_cfg['streams']` in config order, and only falls back to
    `matched_query` when the title matches nothing—so a "Backend Developer" returned by a "Business Analyst"
    search still goes to the engineering channel.
    """
    streams = routing_cfg.get("streams") or {}
    fallback = routing_cfg.get("fallback_stream")
    if not fallback:
        fallback = next(reversed(streams), "tech_engineering")

    title = str(job.get("title") or "").strip()
    matched_query = str(job.get("matched_query") or "").strip()
    matched = _match_stream_keywords(title, streams) or _match_stream_keywords(matched_query, streams)
    if matched:
        return matched
    return fallback if allow_fallback else None


def filter_by_location(jobs: List[Dict[str, Any]], allowed_locations: List[str]) -> List[Dict[str, Any]]:
    """Drop jobs whose location falls outside `allowed_locations`."""
    kept: List[Dict[str, Any]] = []
    for job in jobs:
        if is_location_allowed(job, allowed_locations):
            kept.append(job)
        else:
            logger.debug("Exclude lowongan '%s' karena lokasi '%s' di luar target", job.get("title"), job.get("location"))

    dropped = len(jobs) - len(kept)
    if dropped > 0:
        logger.info("Filter lokasi: Mengabaikan %d lowongan di luar target wilayah (tersisa %d).", dropped, len(kept))
    return kept


def filter_by_title(jobs: List[Dict[str, Any]], exclude_keywords: List[str]) -> List[Dict[str, Any]]:
    """Drop jobs whose title matches any negative exclusion keyword."""
    kept: List[Dict[str, Any]] = []
    for job in jobs:
        is_ex, reason = is_title_excluded(job.get("title", ""), exclude_keywords)
        if is_ex:
            logger.debug("Exclude lowongan '%s' karena mengandung '%s'", job.get("title"), reason)
        else:
            kept.append(job)

    dropped = len(jobs) - len(kept)
    if dropped > 0:
        logger.info("Filter kata kunci negatif: Mengabaikan %d lowongan tidak relevan (tersisa %d).", dropped, len(kept))
    return kept


def filter_by_company_blocklist(jobs: List[Dict[str, Any]], exclude_companies: List[str]) -> List[Dict[str, Any]]:
    """Drop jobs whose company name matches any keyword in `exclude_companies`."""
    patterns = [
        re.compile(rf"(?<!\w){re.escape(kw.strip())}(?!\w)", re.IGNORECASE)
        for kw in exclude_companies
        if str(kw).strip()
    ]
    if not patterns:
        return list(jobs)

    kept: List[Dict[str, Any]] = []
    for job in jobs:
        company = str(job.get("company") or "").strip()
        if company and any(pat.search(company) for pat in patterns):
            logger.debug("Exclude lowongan '%s' karena perusahaan '%s' ada di blocklist", job.get("title"), company)
        else:
            kept.append(job)

    dropped = len(jobs) - len(kept)
    if dropped > 0:
        logger.info("Filter blokir perusahaan: Mengabaikan %d lowongan dari perusahaan yang diblokir (tersisa %d).", dropped, len(kept))
    return kept


def filter_by_stream_relevance(jobs: List[Dict[str, Any]], routing_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Drop jobs whose title does not match any configured stream keyword."""
    kept: List[Dict[str, Any]] = []
    for job in jobs:
        if is_title_stream_relevant(job, routing_cfg):
            kept.append(job)
        else:
            logger.debug("Exclude lowongan '%s' karena judul tidak cocok dengan stream manapun", job.get("title"))

    dropped = len(jobs) - len(kept)
    if dropped > 0:
        logger.info("Filter relevansi judul stream: Mengabaikan %d lowongan tidak relevan (tersisa %d).", dropped, len(kept))
    return kept


def enrich_jobs(jobs: List[Dict[str, Any]], matcher: CompanyMatcher, cfg: Config) -> None:
    """Attach `company_match` and `insights` in place, tripping a circuit breaker after consecutive AI failures."""
    logger.info(
        "Mengekstrak keterampilan (skills), pengalaman (YoE), dan level jabatan untuk %d lowongan baru...",
        len(jobs),
    )
    active_ai_url: Optional[str] = cfg.ai_api_url or None
    consecutive_ai_failures = 0
    total = len(jobs)

    for idx, job in enumerate(jobs, 1):
        job["company_match"] = matcher.match(job.get("company"))
        insights = extract_job_insights(
            job=job,
            ai_api_url=active_ai_url,
            ai_api_key=cfg.ai_api_key,
            stream_key=job.get("stream_key"),
        )
        if active_ai_url:
            if insights.source == "ai":
                consecutive_ai_failures = 0
            else:
                consecutive_ai_failures += 1
                if consecutive_ai_failures >= AI_CIRCUIT_BREAKER_THRESHOLD:
                    remaining = total - idx
                    logger.warning(
                        "AI endpoint gagal %d kali berturut-turut; menonaktifkan AI untuk sisa %d lowongan di run ini.",
                        consecutive_ai_failures,
                        remaining,
                    )
                    active_ai_url = None
        job["insights"] = insights


def split_by_level(
    jobs: List[Dict[str, Any]],
    allowed_levels: List[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Partition jobs into (kept, rejected) by `allowed_experience_levels`."""
    if not allowed_levels:
        return list(jobs), []

    allowed_set = {lvl.lower().strip() for lvl in allowed_levels if lvl.strip()}
    kept: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for job in jobs:
        lvl_code = getattr(job.get("insights"), "level_code", "mid_senior")
        if lvl_code in allowed_set:
            kept.append(job)
        else:
            rejected.append(job)
            logger.debug("Exclude lowongan '%s' karena level '%s' tidak diizinkan", job.get("title"), lvl_code)

    if rejected:
        logger.info(
            "Filter level pengalaman: Mengabaikan %d lowongan level senior/lead (tersisa %d).",
            len(rejected),
            len(kept),
        )
    return kept, rejected


def split_by_company_mode(
    jobs: List[Dict[str, Any]],
    filter_mode: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Partition jobs into (eligible, rejected) according to `filter_mode` ('only_top' / 'highlight' / 'all')."""
    if filter_mode == "only_top":
        eligible = [j for j in jobs if j.get("company_match")]
        rejected = [j for j in jobs if not j.get("company_match")]
        logger.info(
            "Filter 'only_top': Menyaring %d lowongan dari perusahaan Top Tier (dari total %d).",
            len(eligible),
            len(jobs),
        )
        return eligible, rejected

    eligible = list(jobs)
    if filter_mode == "highlight":
        eligible.sort(key=lambda j: 0 if j.get("company_match") else 1)
    return eligible, []


def assign_streams(
    jobs: List[Dict[str, Any]],
    routing_cfg: Dict[str, Any],
    cfg: Optional[Config] = None,
) -> None:
    """Populate `stream_key`, `stream_name`, and `role_id` on each job."""
    streams = routing_cfg.get("streams", {})
    for job in jobs:
        stream_key = classify_stream(job, routing_cfg)
        stream_meta = streams.get(stream_key, {}) if stream_key else {}
        job["stream_key"] = stream_key
        job["stream_name"] = stream_meta.get("name", stream_key)
        if cfg is not None and hasattr(cfg, "get_role_id_for_stream"):
            job["role_id"] = cfg.get_role_id_for_stream(stream_key)
        else:
            job["role_id"] = stream_meta.get("role_id")


def log_job_preview(jobs: List[Dict[str, Any]]) -> None:
    """Log a one-line preview per job (used by both --dry-run and the no-webhook fallback)."""
    for i, job in enumerate(jobs, 1):
        badge = f"[{job['company_match'].badge}] " if job.get("company_match") else ""
        stream_tag = f"[{job.get('stream_name')}] "
        ins = job.get("insights")
        skills_str = f" | Skills: {', '.join(ins.skills[:5])}" if ins and ins.skills else ""
        yoe_str = f" | YoE: {ins.yoe}" if ins and ins.yoe else ""
        lvl_str = f" | Level: {ins.seniority}" if ins and ins.seniority else ""
        logger.info(
            "[%d] %s%s%s | %s%s%s%s | %s",
            i,
            stream_tag,
            badge,
            job.get("title"),
            job.get("company"),
            lvl_str,
            yoe_str,
            skills_str,
            job.get("job_url"),
        )


def _write_step_summary(summary: Dict[str, Any]) -> None:
    """Write a concise Markdown run summary to GITHUB_STEP_SUMMARY when available."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    lines = [
        "## 🔔 Job Alert Bot Run Summary",
        "",
        f"- **Status:** {summary.get('status', 'OK')}",
        f"- **Scraping Queries:** {summary.get('queries_attempted', 0)} attempted, {summary.get('queries_failed', 0)} failed",
        f"- **Scraped (unique):** {summary.get('scraped', 0)}",
        f"- **Filtered (location / title / company / stream relevance):** "
        f"{summary.get('dropped_location', 0)} / {summary.get('dropped_title', 0)} / "
        f"{summary.get('dropped_company_blocklist', 0)} / {summary.get('dropped_stream_relevance', 0)}",
        f"- **New (unseen) jobs:** {summary.get('new_jobs', 0)}",
        f"- **Rejected (level / company mode):** {summary.get('rejected_post_enrich', 0)}",
        f"- **Eligible for alert:** {summary.get('eligible', 0)}",
        f"- **Sent to Discord:** {summary.get('sent', 0)}",
        f"- **Failed Discord sends:** {summary.get('failed_sends', 0)}",
    ]

    sent_by_stream: Dict[str, int] = summary.get("sent_by_stream") or {}
    if sent_by_stream:
        lines.extend([
            "",
            "### Sent per Stream",
            "| Stream | Sent |",
            "| :--- | ---: |",
        ])
        for stream_name, count in sorted(sent_by_stream.items()):
            lines.append(f"| {stream_name} | {count} |")

    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")
    except OSError as exc:
        logger.warning("Gagal menulis GITHUB_STEP_SUMMARY ke '%s': %s", summary_path, exc)


def parse_arguments() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description="Job Alert Bot - Scrapes jobs and sends alerts to Discord.")
    parser.add_argument("--config-file", type=str, default=None, help="Path to custom config.json")
    parser.add_argument("--search-terms", type=str, default=None, help="Comma-separated search terms")
    parser.add_argument("--locations", type=str, default=None, help="Comma-separated job locations")
    parser.add_argument("--hours-old", type=int, default=None, help="Max age of job postings in hours")
    parser.add_argument("--results-wanted", type=int, default=None, help="Number of results desired per site/query")
    parser.add_argument("--sites", type=str, default=None, help="Comma-separated sites (e.g. linkedin,indeed)")
    parser.add_argument("--filter-mode", type=str, choices=["highlight", "only_top", "all"], default=None,
                        help="Company filter mode: highlight (default), only_top, all")
    parser.add_argument("--custom-companies", type=str, default=None,
                        help="Comma-separated additional top companies to recognize")
    parser.add_argument("--remote", action="store_true", default=None, help="Filter for remote jobs only")
    parser.add_argument("--dry-run", action="store_true", default=None, help="Scrape without sending to Discord or saving")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose debug logging")
    return parser.parse_args()


def build_config_from_args(args: argparse.Namespace) -> Config:
    """Load config.json and merge with CLI arguments."""
    cfg = load_config(args.config_file) if args.config_file else load_config()

    if args.search_terms is not None:
        cfg.search_terms = [s.strip() for s in args.search_terms.split(",") if s.strip()]

    if args.locations is not None:
        cfg.locations = [s.strip() for s in args.locations.split(",") if s.strip()]

    if args.hours_old is not None:
        cfg.hours_old = args.hours_old

    if args.results_wanted is not None:
        cfg.results_wanted = args.results_wanted

    if args.remote is not None:
        cfg.is_remote = args.remote

    if args.filter_mode is not None:
        cfg.filter_mode = args.filter_mode

    if args.sites is not None:
        cfg.site_names = [s.strip().lower() for s in args.sites.split(",") if s.strip()]

    if args.custom_companies is not None:
        extra = [c.strip() for c in args.custom_companies.split(",") if c.strip()]
        cfg.custom_companies.extend(extra)

    if args.dry_run is not None:
        cfg.dry_run = args.dry_run

    return cfg


def run_job_alerts(cfg: Config) -> int:
    """Execute the job alert pipeline with exclusion filtering, two-stage scraping, and stream routing."""
    exclude_companies = getattr(cfg, "exclude_companies", []) or []
    require_stream_match = getattr(cfg, "require_stream_match", True)
    repost_cooldown_days = getattr(cfg, "repost_cooldown_days", 14)
    seen_ttl_days = getattr(cfg, "seen_ttl_days", 30)

    logger.info("=" * 65)
    logger.info("🚀 Menjalankan Job Alert Bot (SI & Tech Edition)")
    logger.info("  • Kata Kunci      : %d role (%s...)", len(cfg.search_terms), ", ".join(cfg.search_terms[:4]))
    logger.info("  • Lokasi          : %s (Remote: %s)", ", ".join(cfg.locations), cfg.is_remote)
    logger.info("  • Rentang Waktu   : %d jam terakhir", cfg.hours_old)
    logger.info("  • Target Hasil    : %d per query/situs", cfg.results_wanted)
    logger.info("  • Mode Filter     : %s (only_top / highlight / all)", cfg.filter_mode)
    if cfg.exclude_title_keywords:
        logger.info("  • Negative Exclude: %d kata kunci (%s...)", len(cfg.exclude_title_keywords), ", ".join(cfg.exclude_title_keywords[:5]))
    if exclude_companies:
        logger.info("  • Company Block   : %d perusahaan", len(exclude_companies))
    logger.info("  • Title Relevance : %s", "Ketat (Wajib cocok keyword stream)" if require_stream_match else "Longgar")
    logger.info("  • Stream Routing  : %s", "Aktif (Multi-Channel)" if cfg.discord_routing.get("enable_stream_routing", True) else "Single Channel")
    logger.info("  • AI Extractor    : %s", "Aktif (URL terpasang)" if cfg.ai_api_url else "Offline (Rule-based Regex)")
    logger.info("  • Mode Dry Run    : %s", cfg.dry_run)
    logger.info("=" * 65)

    summary: Dict[str, Any] = {
        "status": "OK",
        "queries_attempted": 0,
        "queries_failed": 0,
        "scraped": 0,
        "dropped_location": 0,
        "dropped_title": 0,
        "dropped_company_blocklist": 0,
        "dropped_stream_relevance": 0,
        "new_jobs": 0,
        "rejected_post_enrich": 0,
        "eligible": 0,
        "sent": 0,
        "failed_sends": 0,
        "sent_by_stream": {},
    }

    dedup = JobDeduplicator(
        filepath=cfg.seen_jobs_file,
        max_history=cfg.max_seen_history,
        repost_cooldown_days=repost_cooldown_days,
        ttl_days=seen_ttl_days,
    )
    matcher = CompanyMatcher(top_companies_dict=cfg.top_companies, custom_companies=cfg.custom_companies)

    # Stage 1 scraping: always defer LinkedIn full descriptions until after filtering & dedup
    scraped_jobs, stats = fetch_jobs_with_stats(cfg, fetch_descriptions=False)
    summary["queries_attempted"] = stats.get("queries_attempted", 0)
    summary["queries_failed"] = stats.get("queries_failed", 0)
    summary["scraped"] = len(scraped_jobs)

    if stats.get("queries_attempted", 0) > 0 and stats.get("queries_failed", 0) == stats.get("queries_attempted", 0):
        logger.error("Semua query scraping gagal! (%d/%d gagal)", stats["queries_failed"], stats["queries_attempted"])
        summary["status"] = "ERROR: All scraping queries failed"
        _write_step_summary(summary)
        return 1

    if not scraped_jobs:
        logger.info("Tidak ada lowongan ditemukan pada pencarian kali ini.")
        _write_step_summary(summary)
        return 0

    # Fast pre-filters before dedup and expensive description scraping
    filtered = filter_by_location(scraped_jobs, cfg.locations)
    summary["dropped_location"] = len(scraped_jobs) - len(filtered)
    if not filtered:
        logger.info("Semua lowongan hasil scraping tereliminasi oleh filter lokasi.")
        _write_step_summary(summary)
        return 0

    before_title = len(filtered)
    filtered = filter_by_title(filtered, cfg.exclude_title_keywords)
    summary["dropped_title"] = before_title - len(filtered)
    if not filtered:
        logger.info("Semua lowongan hasil scraping tereliminasi oleh filter kata kunci negatif.")
        _write_step_summary(summary)
        return 0

    if exclude_companies:
        before_co = len(filtered)
        filtered = filter_by_company_blocklist(filtered, exclude_companies)
        summary["dropped_company_blocklist"] = before_co - len(filtered)
        if not filtered:
            logger.info("Semua lowongan hasil scraping tereliminasi oleh filter blokir perusahaan.")
            _write_step_summary(summary)
            return 0

    if require_stream_match:
        before_rel = len(filtered)
        filtered = filter_by_stream_relevance(filtered, cfg.discord_routing)
        summary["dropped_stream_relevance"] = before_rel - len(filtered)
        if not filtered:
            logger.info("Semua lowongan hasil scraping tereliminasi oleh filter relevansi judul stream.")
            _write_step_summary(summary)
            return 0

    new_jobs = dedup.filter_unseen(filtered)
    summary["new_jobs"] = len(new_jobs)
    if not new_jobs:
        logger.info("Semua lowongan (%d) sudah ada di riwayat seen_jobs. Tidak ada alert baru.", len(filtered))
        _write_step_summary(summary)
        return 0

    # Assign streams BEFORE enrichment so skills extraction can prioritize by stream
    assign_streams(new_jobs, cfg.discord_routing, cfg=cfg)

    # Stage 2 scraping: fetch LinkedIn descriptions only for surviving unseen jobs
    if cfg.linkedin_fetch_description:
        fetch_linkedin_descriptions(new_jobs)

    enrich_jobs(new_jobs, matcher, cfg)
    filtered_by_level, rejected_by_level = split_by_level(new_jobs, cfg.allowed_experience_levels)
    eligible_jobs, rejected_by_company = split_by_company_mode(filtered_by_level, cfg.filter_mode)
    rejected_jobs = rejected_by_level + rejected_by_company

    summary["rejected_post_enrich"] = len(rejected_jobs)
    summary["eligible"] = len(eligible_jobs)

    if cfg.dry_run:
        logger.info("--- [MODE DRY RUN AKTIF - PREVIEW LOWONGAN & ROUTING STREAM] ---")
        log_job_preview(eligible_jobs)
        logger.info("Dry run selesai. Tidak ada pesan dikirim dan seen_jobs.json tidak diubah.")
        summary["status"] = "DRY RUN"
        _write_step_summary(summary)
        return 0

    notifier = DiscordNotifier(
        default_webhook_url=cfg.discord_webhook_url,
        config=cfg,
        delay=cfg.delay_between_alerts,
    )

    if not notifier.has_any_webhook():
        if eligible_jobs:
            logger.warning(
                "DISCORD_WEBHOOK_URL belum disetel! Menampilkan preview %d lowongan baru di konsol:",
                len(eligible_jobs),
            )
            log_job_preview(eligible_jobs)
            logger.info("Tips: Setel DISCORD_WEBHOOK_URL atau webhook per stream untuk mengirim otomatis ke Discord.")
        else:
            logger.info("Tidak ada lowongan yang sesuai dengan filter level atau perusahaan.")
        summary["status"] = "NO WEBHOOK CONFIGURED"
        _write_step_summary(summary)
        return 0

    # Real run: record post-extraction rejections too so future runs don't re-extract them,
    # and always flush seen_jobs.json in `finally` even if a later send raises.
    exit_code = 0
    try:
        for job in rejected_jobs:
            dedup.mark_seen(job, status="rejected")

        if not eligible_jobs:
            if not filtered_by_level:
                logger.info("Tidak ada lowongan yang sesuai dengan level pengalaman yang diizinkan.")
            else:
                logger.info("Tidak ada lowongan yang memenuhi kriteria filter perusahaan.")
            return 0

        top_count = sum(1 for j in eligible_jobs if j.get("company_match"))
        logger.info("Ditemukan %d lowongan baru (%d dari Top Tier/Big 4/Tech Giants)!", len(eligible_jobs), top_count)

        sent_jobs = notifier.notify_jobs(eligible_jobs, on_sent=dedup.mark_seen)
        summary["sent"] = len(sent_jobs)
        summary["failed_sends"] = len(eligible_jobs) - len(sent_jobs)
        summary["sent_by_stream"] = dict(
            Counter(j.get("stream_name") or j.get("stream_key") or "General" for j in sent_jobs)
        )

        if not sent_jobs:
            logger.error(
                "Semua pengiriman Discord gagal (0/%d terkirim)! Periksa konfigurasi webhook Discord.",
                len(eligible_jobs),
            )
            summary["status"] = "ERROR: All Discord deliveries failed"
            exit_code = 1
        elif summary["failed_sends"] > 0:
            summary["status"] = f"PARTIAL ({summary['sent']}/{len(eligible_jobs)} sent)"

        return exit_code
    finally:
        if dedup.dirty:
            dedup.save()
        _write_step_summary(summary)


def main() -> None:
    args = parse_arguments()
    setup_logging(verbose=args.verbose)
    cfg = build_config_from_args(args)
    exit_code = run_job_alerts(cfg)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
