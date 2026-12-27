"""Scraper module utilizing python-jobspy with multi-search, fallback, and two-stage LinkedIn enrichment."""

import datetime
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

from config import Config

logger = logging.getLogger("job_alerts.scraper")

LINKEDIN_JOB_POSTING_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
LINKEDIN_GUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "max-age=0",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}
_LINKEDIN_URL_ID_RE = re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d+)")


def _job_dedup_key(job: Dict[str, Any]) -> str:
    """Return a stable non-empty deduplication key for a job, or empty string if unavailable."""
    raw = job.get("id") or job.get("job_url") or job.get("job_url_direct")
    return str(raw).strip() if raw else ""


def _extract_linkedin_job_id(job: Dict[str, Any]) -> Optional[str]:
    """Extract the numeric LinkedIn job ID from job['id'] or job URL fields."""
    raw_id = str(job.get("id") or "").strip()
    if raw_id:
        candidate = raw_id[3:].strip() if raw_id.lower().startswith("li-") else raw_id
        if candidate.isdigit():
            return candidate

    for field in (raw_id, job.get("job_url"), job.get("job_url_direct")):
        if not field:
            continue
        match = _LINKEDIN_URL_ID_RE.search(str(field))
        if match:
            return match.group(1)

    return None


def _parse_linkedin_job_posting_html(html: str) -> Dict[str, Optional[str]]:
    """Parse description, seniority level, employment type, and company logo from a LinkedIn guest posting page."""
    result: Dict[str, Optional[str]] = {
        "description": None,
        "job_level": None,
        "job_type": None,
        "company_logo": None,
    }
    if not html:
        return result

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        # Lightweight regex fallback if BeautifulSoup is unavailable
        markup_match = re.search(
            r'<div[^>]*show-more-less-html__markup[^>]*>(.*?)</div>',
            html,
            re.IGNORECASE | re.DOTALL,
        )
        if markup_match:
            text = re.sub(r"<[^>]+>", "\n", markup_match.group(1))
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            if text:
                result["description"] = text
        return result

    soup = BeautifulSoup(html, "html.parser")

    # 1. Description markup (matches JobSpy's selector with fallback)
    div_content = soup.find(
        "div",
        class_=lambda x: bool(x and "show-more-less-html__markup" in x),
    ) or soup.find(
        "div",
        class_=lambda x: bool(x and "description__text" in x),
    )
    if div_content is not None:
        desc_text = div_content.get_text(separator="\n", strip=True)
        desc_text = re.sub(r"\n{3,}", "\n\n", desc_text).strip()
        if desc_text:
            result["description"] = desc_text

    # 2. Job criteria items (Seniority level & Employment type)
    for h3_tag in soup.find_all(
        "h3",
        class_=lambda x: bool(x and "description__job-criteria-subheader" in x),
    ):
        header_text = h3_tag.get_text(strip=True).lower()
        value_span = h3_tag.find_next_sibling("span") or h3_tag.find_next(
            "span",
            class_=lambda x: bool(x and "description__job-criteria-text" in x),
        )
        if not value_span:
            continue
        value_text = value_span.get_text(strip=True)
        if not value_text:
            continue

        if "seniority level" in header_text and not result["job_level"]:
            result["job_level"] = value_text.lower()
        elif "employment type" in header_text and not result["job_type"]:
            result["job_type"] = value_text.lower().replace("-", "_")

    # 3. Company logo (if present)
    logo_img = soup.find("img", class_=lambda x: bool(x and "artdeco-entity-image" in x))
    if logo_img is not None:
        logo_url = logo_img.get("data-delayed-url") or logo_img.get("src")
        if logo_url and isinstance(logo_url, str) and logo_url.startswith(("http://", "https://")):
            result["company_logo"] = logo_url.strip()

    return result


def fetch_linkedin_descriptions(
    jobs: List[Dict[str, Any]],
    delay: float = 0.8,
    timeout: float = 10.0,
) -> int:
    """Enrich LinkedIn jobs lacking descriptions via LinkedIn's guest jobPosting endpoint.

    Attaches `description` and `job_level` (plus `job_type`/`company_logo` if missing) in place.
    Returns the number of jobs enriched.
    """
    candidates: List[Tuple[Dict[str, Any], str]] = []
    for job in jobs:
        if str(job.get("site") or "").lower() != "linkedin":
            continue
        if str(job.get("description") or "").strip():
            continue
        numeric_id = _extract_linkedin_job_id(job)
        if not numeric_id:
            logger.debug("Melewati fetch deskripsi LinkedIn: ID numerik tidak ditemukan untuk '%s'.", job.get("title"))
            continue
        candidates.append((job, numeric_id))

    if not candidates:
        return 0

    enriched = 0
    max_429_retries = 2

    with requests.Session() as session:
        session.headers.update(LINKEDIN_GUEST_HEADERS)

        for idx, (job, numeric_id) in enumerate(candidates):
            if idx > 0 and delay > 0:
                time.sleep(delay)

            url = LINKEDIN_JOB_POSTING_URL.format(job_id=numeric_id)
            for attempt in range(max_429_retries + 1):
                try:
                    response = session.get(url, timeout=timeout)
                except requests.RequestException as exc:
                    logger.warning(
                        "Gagal mengambil deskripsi LinkedIn untuk ID %s ('%s'): %s",
                        numeric_id,
                        job.get("title"),
                        exc,
                    )
                    break
                except Exception as exc:
                    logger.warning(
                        "Kesalahan tak terduga saat fetch deskripsi LinkedIn ID %s: %s",
                        numeric_id,
                        exc,
                    )
                    break

                if response.status_code == 429:
                    if attempt < max_429_retries:
                        retry_after = response.headers.get("Retry-After")
                        wait_secs = max(delay, 1.5) * (2 ** attempt)
                        if retry_after:
                            try:
                                wait_secs = float(retry_after)
                            except (ValueError, TypeError):
                                pass
                        wait_secs = max(0.5, min(wait_secs, 30.0))
                        logger.warning(
                            "LinkedIn 429 untuk job ID %s; menunggu %.1f detik (retry %d/%d)...",
                            numeric_id,
                            wait_secs,
                            attempt + 1,
                            max_429_retries,
                        )
                        time.sleep(wait_secs)
                        continue
                    logger.warning(
                        "LinkedIn 429 berulang untuk job ID %s setelah %d retry; melewati.",
                        numeric_id,
                        max_429_retries,
                    )
                    break

                if response.status_code != 200:
                    logger.debug(
                        "LinkedIn jobPosting HTTP %d untuk ID %s ('%s').",
                        response.status_code,
                        numeric_id,
                        job.get("title"),
                    )
                    break

                final_url = str(getattr(response, "url", "") or "").lower()
                if "linkedin.com/signup" in final_url or "linkedin.com/authwall" in final_url:
                    logger.debug("LinkedIn mengarahkan ke halaman login untuk ID %s.", numeric_id)
                    break

                try:
                    parsed = _parse_linkedin_job_posting_html(response.text)
                except Exception as exc:
                    logger.debug("Gagal mem-parsing HTML deskripsi LinkedIn ID %s: %s", numeric_id, exc)
                    break

                updated = False
                if parsed.get("description"):
                    job["description"] = parsed["description"]
                    updated = True
                if parsed.get("job_level") and not job.get("job_level"):
                    job["job_level"] = parsed["job_level"]
                    updated = True
                if parsed.get("job_type") and not job.get("job_type"):
                    job["job_type"] = parsed["job_type"]
                if parsed.get("company_logo") and not job.get("company_logo"):
                    job["company_logo"] = parsed["company_logo"]

                if updated:
                    enriched += 1
                break

    logger.info("Two-stage LinkedIn fetch: %d/%d kandidat berhasil diperkaya deskripsinya.", enriched, len(candidates))
    return enriched


def clean_job_record(record: Dict[str, Any], default_site: str = "") -> Dict[str, Any]:
    """Clean pandas record by replacing NaN with None and converting dates to string."""
    cleaned: Dict[str, Any] = {}
    for k, v in record.items():
        if isinstance(v, (list, tuple, dict, set)):
            cleaned[k] = v
        elif pd.isna(v):
            cleaned[k] = None
        elif isinstance(v, (datetime.date, datetime.datetime)):
            cleaned[k] = v.isoformat()
        else:
            cleaned[k] = v

    # Ensure site identifier exists
    if not cleaned.get("site") and default_site:
        cleaned["site"] = default_site

    # Ensure a stable identifier key exists
    job_id = cleaned.get("id")
    job_url = cleaned.get("job_url") or cleaned.get("job_url_direct")
    if not job_id and job_url:
        cleaned["id"] = str(job_url)

    return cleaned


def _scrape_site_with_status(
    site: str,
    search_term: str,
    location: str,
    cfg: Config,
    results_wanted: Optional[int] = None,
    fetch_descriptions: Optional[bool] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Scrape a single job site, returning `(records, ok)` so 0 results differs from scrape failure."""
    target_results = results_wanted or cfg.results_wanted
    logger.info(
        "Memulai scraping dari '%s' (Search: '%s', Lokasi: '%s', Limit: %d, Hours: %d, Remote: %s)...",
        site,
        search_term,
        location,
        target_results,
        cfg.hours_old,
        cfg.is_remote,
    )

    try:
        try:
            from jobspy import scrape_jobs
        except ImportError:
            logger.error("Library 'python-jobspy' belum terpasang. Jalankan: pip install python-jobspy")
            return [], False

        scrape_kwargs: Dict[str, Any] = {
            "site_name": [site],
            "search_term": search_term,
            "location": location,
            "results_wanted": target_results,
            "hours_old": cfg.hours_old,
            "is_remote": cfg.is_remote,
            "country_indeed": cfg.country_indeed,
            "verbose": 0,
        }
        if site == "linkedin":
            li_fetch_desc = (
                getattr(cfg, "linkedin_fetch_description", True)
                if fetch_descriptions is None
                else bool(fetch_descriptions)
            )
            scrape_kwargs["linkedin_fetch_description"] = li_fetch_desc

        df = scrape_jobs(**scrape_kwargs)

        if df is None or df.empty:
            logger.info("Scraping '%s' untuk '%s' di '%s': 0 lowongan.", site, search_term, location)
            return [], True

        records = [clean_job_record(r, default_site=site) for r in df.to_dict("records")]
        logger.info("Scraping '%s' untuk '%s' di '%s': %d lowongan ditemukan.", site, search_term, location, len(records))
        return records, True

    except Exception as exc:
        logger.warning(
            "Peringatan: Gagal scraping '%s' untuk '%s' (%s): %s",
            site,
            search_term,
            location,
            exc,
            exc_info=False,
        )
        return [], False


def scrape_site_safely(
    site: str,
    search_term: str,
    location: str,
    cfg: Config,
    results_wanted: Optional[int] = None,
    fetch_descriptions: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Scrape a single job site with error handling."""
    records, _ = _scrape_site_with_status(
        site=site,
        search_term=search_term,
        location=location,
        cfg=cfg,
        results_wanted=results_wanted,
        fetch_descriptions=fetch_descriptions,
    )
    return records


def _append_unique_jobs(
    all_jobs: List[Dict[str, Any]],
    seen_keys: set,
    new_jobs: List[Dict[str, Any]],
    matched_query: str,
) -> None:
    """Append jobs deduplicating by non-empty key; jobs without a key are still retained."""
    for job in new_jobs:
        key = _job_dedup_key(job)
        if key:
            if key in seen_keys:
                continue
            seen_keys.add(key)
        job["matched_query"] = matched_query
        all_jobs.append(job)


def fetch_jobs_with_stats(
    cfg: Config,
    fetch_descriptions: Optional[bool] = None,
    query_delay_range: Tuple[float, float] = (0.5, 1.5),
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Fetch jobs across all configured search terms, locations, and sites, returning `(jobs, stats)`."""
    all_jobs: List[Dict[str, Any]] = []
    seen_keys: set = set()
    stats: Dict[str, int] = {
        "queries_attempted": 0,
        "queries_failed": 0,
        "total_found": 0,
    }

    search_terms = cfg.search_terms
    locations = cfg.locations
    sites_to_query = list(cfg.site_names)

    total_combinations = len(search_terms) * len(locations)
    logger.info(
        "Menjalankan pencarian untuk %d kombinasi (%d kata kunci x %d lokasi) pada situs: %s",
        total_combinations,
        len(search_terms),
        len(locations),
        ", ".join(sites_to_query),
    )

    has_run_query = False

    def _sleep_between_queries() -> None:
        nonlocal has_run_query
        if has_run_query and query_delay_range:
            low, high = query_delay_range
            if high > 0:
                time.sleep(random.uniform(max(0.0, low), max(low, high)))
        has_run_query = True

    for term in search_terms:
        for loc in locations:
            linkedin_results_count = 0
            linkedin_attempted = False
            matched_query = f"{term} @ {loc}"

            for site in sites_to_query:
                if site == "linkedin":
                    linkedin_attempted = True

                _sleep_between_queries()
                stats["queries_attempted"] += 1
                site_jobs, ok = _scrape_site_with_status(
                    site=site,
                    search_term=term,
                    location=loc,
                    cfg=cfg,
                    fetch_descriptions=fetch_descriptions,
                )
                if not ok:
                    stats["queries_failed"] += 1

                if site == "linkedin":
                    linkedin_results_count = len(site_jobs)

                _append_unique_jobs(all_jobs, seen_keys, site_jobs, matched_query)

            # Check Indeed fallback condition per query
            if (
                cfg.enable_indeed_fallback
                and linkedin_attempted
                and linkedin_results_count == 0
                and "indeed" not in sites_to_query
            ):
                logger.info(
                    "LinkedIn 0 hasil untuk '%s' di '%s'. Menjalankan fallback Indeed...",
                    term,
                    loc,
                )
                _sleep_between_queries()
                stats["queries_attempted"] += 1
                indeed_jobs, ok = _scrape_site_with_status(
                    site="indeed",
                    search_term=term,
                    location=loc,
                    cfg=cfg,
                    fetch_descriptions=fetch_descriptions,
                )
                if not ok:
                    stats["queries_failed"] += 1

                _append_unique_jobs(all_jobs, seen_keys, indeed_jobs, matched_query)

    stats["total_found"] = len(all_jobs)
    logger.info("Total lowongan unik hasil scraping semua kombinasi: %d", len(all_jobs))
    return all_jobs, stats


def fetch_jobs(cfg: Config) -> List[Dict[str, Any]]:
    """Fetch jobs across all configured search terms, locations, and job sites with fallback."""
    jobs, _ = fetch_jobs_with_stats(cfg)
    return jobs
