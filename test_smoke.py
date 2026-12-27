"""Comprehensive smoke and unit tests for Job Alert Bot (SI & Multi-Stream Edition)."""

from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import extractor
from company_filter import CompanyMatch, CompanyMatcher
from config import Config, load_config
from dedup import JobDeduplicator
from discord_notifier import (
    COLOR_STREAM_DATA,
    COLOR_STREAM_PRODUCT,
    COLOR_STREAM_TECH,
    COLOR_TOP_TIER,
    DiscordNotifier,
    _is_valid_webhook_url,
    _resolve_thumbnail_url,
    build_job_embed,
)
from extractor import (
    JobInsights,
    _seniority_from_yoe,
    extract_job_insights,
    extract_seniority_rule_based,
    extract_skills_rule_based,
    extract_with_ai,
    extract_yoe_rule_based,
)
from main import (
    classify_stream,
    enrich_jobs,
    filter_by_company_blocklist,
    filter_by_stream_relevance,
    is_location_allowed,
    is_title_excluded,
    is_title_stream_relevant,
    run_job_alerts,
)
from scraper import fetch_jobs_with_stats, fetch_linkedin_descriptions


class TestConfigAndCompanyMatcher(unittest.TestCase):
    def test_new_companies_matcher(self):
        cfg = load_config("config.json")
        matcher = CompanyMatcher(top_companies_dict=cfg.top_companies)

        # SI / Tech additions
        m_tiket = matcher.match("PT Global Tiket Network (tiket.com)")
        self.assertIsNotNone(m_tiket)

        m_sirclo = matcher.match("PT Sirclo Teknologi Indonesia")
        self.assertIsNotNone(m_sirclo)

        m_dkatalis = matcher.match("DKATALIS Digital Lab")
        self.assertIsNotNone(m_dkatalis)

        m_komerce = matcher.match("Komerce Indonesia")
        self.assertIsNotNone(m_komerce)

        # FMCG & Healthcare additions
        m_mayora = matcher.match("PT Mayora Indah Tbk")
        self.assertIsNotNone(m_mayora)

        m_wings = matcher.match("Wings Group Indonesia")
        self.assertIsNotNone(m_wings)

        m_kalbe = matcher.match("PT Kalbe Farma Tbk")
        self.assertIsNotNone(m_kalbe)

    def test_sea_and_traveloka_company_match(self):
        cfg = load_config("config.json")
        matcher = CompanyMatcher(top_companies_dict=cfg.top_companies)
        m_sea = matcher.match("Sea")
        self.assertIsNotNone(m_sea)
        self.assertEqual(m_sea.canonical_name, "Shopee / Sea Group")
        self.assertIsNone(matcher.match("Sea Freight Logistics"))

    def test_ambiguous_company_names_require_exact_match(self):
        cfg = load_config("config.json")
        matcher = CompanyMatcher(top_companies_dict=cfg.top_companies)

        # Bank Mandiri matches the bank itself, not every PT with "Mandiri" in its name
        for valid in ("PT Bank Mandiri (Persero) Tbk.", "Bank Mandiri", "Mandiri"):
            m = matcher.match(valid)
            self.assertIsNotNone(m, valid)
            self.assertEqual(m.canonical_name, "Bank Mandiri")
        for unrelated in ("PT Mandiri Utama Finance", "PT Sinar Mandiri Jaya", "Mandiri Sekuritas"):
            self.assertIsNone(matcher.match(unrelated), unrelated)

        # Other generic words (DANA, Wings, Meta, Astra) behave the same way
        self.assertIsNotNone(matcher.match("DANA Indonesia"))
        self.assertIsNone(matcher.match("PT Dana Rupiah"))
        self.assertIsNotNone(matcher.match("Wings Group Indonesia"))
        self.assertIsNone(matcher.match("Wings Air"))
        self.assertIsNotNone(matcher.match("Meta"))
        self.assertIsNone(matcher.match("Meta Solusi Indonesia"))
        self.assertIsNotNone(matcher.match("PT Astra International Tbk"))
        self.assertIsNone(matcher.match("Astra Nusa Logistics"))


class TestExclusionAndStreamRouting(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config("config.json")

    def test_negative_title_exclusion(self):
        exclude_kw = self.cfg.exclude_title_keywords

        # Forbidden titles
        is_ex, reason = is_title_excluded("Senior Product Manager", exclude_kw)
        self.assertTrue(is_ex)
        self.assertEqual(reason, "Senior")

        is_ex, reason = is_title_excluded("VP of Engineering", exclude_kw)
        self.assertTrue(is_ex)
        self.assertEqual(reason, "VP")

        is_ex, reason = is_title_excluded("Medical Representative", exclude_kw)
        self.assertTrue(is_ex)

        is_ex, reason = is_title_excluded("Product Marketing Lead", exclude_kw)
        self.assertTrue(is_ex)

        # Allowed titles
        is_ex, reason = is_title_excluded("Associate Product Manager", exclude_kw)
        self.assertFalse(is_ex)

        is_ex, reason = is_title_excluded("Junior Business Analyst", exclude_kw)
        self.assertFalse(is_ex)

        is_ex, reason = is_title_excluded("Software Engineer", exclude_kw)
        self.assertFalse(is_ex)

    def test_stream_classification(self):
        routing = self.cfg.discord_routing

        # Product & Analysis stream
        self.assertEqual(
            classify_stream({"title": "Associate Product Manager", "matched_query": ""}, routing),
            "product_and_analysis",
        )
        self.assertEqual(
            classify_stream({"title": "IT Business Analyst", "matched_query": ""}, routing),
            "product_and_analysis",
        )
        self.assertEqual(
            classify_stream({"title": "Product Owner", "matched_query": ""}, routing),
            "product_and_analysis",
        )

        # Data & AI stream
        self.assertEqual(
            classify_stream({"title": "Data Scientist", "matched_query": ""}, routing),
            "data_and_ai",
        )
        self.assertEqual(
            classify_stream({"title": "BI Analyst", "matched_query": ""}, routing),
            "data_and_ai",
        )
        self.assertEqual(
            classify_stream({"title": "Machine Learning Engineer", "matched_query": ""}, routing),
            "data_and_ai",
        )

        # Tech & Engineering stream
        self.assertEqual(
            classify_stream({"title": "Backend Developer", "matched_query": ""}, routing),
            "tech_engineering",
        )
        self.assertEqual(
            classify_stream({"title": "DevOps Engineer", "matched_query": ""}, routing),
            "tech_engineering",
        )

        # Title wins over a misleading search query
        self.assertEqual(
            classify_stream({"title": "Backend Developer", "matched_query": "Business Analyst @ Jakarta"}, routing),
            "tech_engineering",
        )
        self.assertEqual(
            classify_stream({"title": "Data Engineer", "matched_query": "Product Owner @ Jakarta"}, routing),
            "data_and_ai",
        )

    def test_location_filtering(self):
        allowed_locations = ["Indonesia", "Jakarta"]

        # Allowed locations
        self.assertTrue(is_location_allowed({"location": "Jakarta, Indonesia"}, allowed_locations))
        self.assertTrue(is_location_allowed({"location": "Bandung, Jawa Barat"}, allowed_locations))
        self.assertTrue(is_location_allowed({"location": "Batam, Kepulauan Riau"}, allowed_locations))
        self.assertTrue(is_location_allowed({"location": "Remote Friendly", "is_remote": True}, allowed_locations))
        self.assertTrue(is_location_allowed({"location": "Worldwide", "is_remote": True}, allowed_locations))
        self.assertTrue(is_location_allowed({"location": ""}, allowed_locations))

        # Rejected foreign locations
        self.assertFalse(is_location_allowed({"location": "Paris, France"}, allowed_locations))
        self.assertFalse(is_location_allowed({"location": "London, United Kingdom"}, allowed_locations))
        self.assertFalse(is_location_allowed({"location": "Munich, Germany"}, allowed_locations))
        self.assertFalse(is_location_allowed({"location": "Houston, TX"}, allowed_locations))
        self.assertFalse(is_location_allowed({"location": "São Paulo, Brazil"}, allowed_locations))
        # US state abbreviation ID (Idaho) must not match as Indonesia
        self.assertFalse(is_location_allowed({"location": "Boise, ID"}, allowed_locations))


class TestExtractorSIAndTech(unittest.TestCase):
    def test_si_and_product_skills_extraction(self):
        desc = (
            "Responsibilities: Gather business requirements and create BRD, FSD, and BPMN diagrams. "
            "Manage user stories in Jira and Confluence. Collaborate with UI/UX using Figma. "
            "Strong SQL and Power BI dashboarding skills are required."
        )
        skills = extract_skills_rule_based(desc)
        self.assertIn("Jira", skills)
        self.assertIn("Confluence", skills)
        self.assertIn("Figma", skills)
        self.assertIn("BPMN", skills)
        self.assertIn("BRD", skills)
        self.assertIn("FSD", skills)
        self.assertIn("Power BI", skills)
        self.assertIn("SQL", skills)

        # Ordinary English words and Indonesian island names must not produce fake skills
        prose = (
            "We go above and beyond. You will excel at fast-paced work, express ideas, "
            "swift delivery, react quickly and spark innovation in our Bandung, West Java office."
        )
        self.assertEqual(extract_skills_rule_based(prose), [])

    def test_level_code_normalization(self):
        _, lvl_intern = extract_seniority_rule_based("Product Intern", "")
        self.assertEqual(lvl_intern, "internship")

        _, lvl_junior = extract_seniority_rule_based("Junior Business Analyst", "")
        self.assertEqual(lvl_junior, "associate")

        _, lvl_senior = extract_seniority_rule_based("Senior BI Developer", "")
        self.assertEqual(lvl_senior, "senior")

        # Substring traps: "intern" inside Internal/International, "head" inside Headless, "lead" inside Leadership,
        # "entry" inside Data Entry, "mid" inside Middleware, and "specialist" on an IC support title
        for title in (
            "Internal Audit Staff",
            "International Business Analyst",
            "Headless CMS Developer",
            "Leadership Development Program",
            "Data Entry Clerk",
            "Middleware Engineer",
            "IT Support Specialist",
        ):
            _, lvl = extract_seniority_rule_based(title, "")
            self.assertEqual(lvl, "mid_senior", title)

        # Explicit Junior beats role noun "Architect"; a passing mention of an internship program does not make the job an internship
        self.assertEqual(extract_seniority_rule_based("Solution Architect (Junior)", "")[1], "associate")
        self.assertEqual(
            extract_seniority_rule_based("Backend Engineer", "We also offer an internship program for students.")[1],
            "mid_senior",
        )

    def test_seniority_fallback_not_false_positive_senior(self):
        # Mentions senior manager in description but role is Junior / General
        desc_with_senior_mgr = "Responsibilities: Report to Senior Engineering Manager. Work on frontend."
        _, lvl = extract_seniority_rule_based("Software Developer", desc_with_senior_mgr)
        self.assertNotEqual(lvl, "senior")
        self.assertEqual(lvl, "mid_senior")

        # Fresh graduate mentioning senior mentor
        desc_fresh_with_senior = "Open for fresh graduates. You will be mentored by senior engineers."
        _, lvl_fresh = extract_seniority_rule_based("Software Engineer", desc_fresh_with_senior)
        self.assertEqual(lvl_fresh, "entry_level")

    def test_markdown_unescaping_and_yoe_extraction(self):
        # Test escaped hyphens and pluses from jobspy markdown descriptions
        self.assertEqual(extract_yoe_rule_based("Qualifications: 3\\-5 years of working experience in software"), "3-5 tahun")
        self.assertEqual(extract_yoe_rule_based("* 5\\+ years of DevOps experience"), "5+ tahun")
        self.assertEqual(extract_yoe_rule_based("* 0\\-2 years of relevant work experience"), "0-2 tahun")
        self.assertEqual(extract_yoe_rule_based("with at least 10 years of professional experience"), "Min. 10 tahun")
        self.assertEqual(extract_yoe_rule_based("3\\+ years in software development (SQL, Power BI, Azure)"), "3+ tahun")
        self.assertEqual(extract_yoe_rule_based("You should have 15 years experiences."), "Min. 15 tahun")
        self.assertEqual(extract_yoe_rule_based("Pengalaman minimal 3 tahun di bidang backend"), "Min. 3 tahun")
        self.assertEqual(extract_yoe_rule_based("Minimal 2 tahun pengalaman kerja"), "Min. 2 tahun")
        self.assertEqual(extract_yoe_rule_based("Memiliki pengalaman 3 tahun dengan Python"), "Min. 3 tahun")
        self.assertEqual(extract_yoe_rule_based("Pengalaman kerja 2 - 4 tahun"), "2-4 tahun")

    def test_schema_experience_range_and_job_insights(self):
        # Test Naukri / JobPost schema experience_range field
        self.assertEqual(extract_yoe_rule_based("", experience_range="2-4 Yrs"), "2-4 tahun")
        self.assertEqual(extract_yoe_rule_based("", experience_range="3+ years"), "Min. 3 tahun")

        # Test extract_job_insights using schema fields
        job_post = {
            "title": "Data Analyst",
            "company": "Tech Corp",
            "description": "SQL and Tableau reporting.",
            "job_level": "entry level",
            "experience_range": "1-3 Yrs",
            "skills": ["SQL", "Tableau", "Python"],
        }
        insights = extract_job_insights(job_post)
        self.assertEqual(insights.yoe, "1-3 tahun")
        self.assertEqual(insights.seniority, "Entry Level")
        self.assertEqual(insights.level_code, "entry_level")
        self.assertIn("Python", insights.skills)
        self.assertIn("Tableau", insights.skills)

    def test_linkedin_job_level_seniority(self):
        # When title has no seniority, LinkedIn job_level takes precedence
        sen_entry, code_entry = extract_seniority_rule_based("Software Engineer", "", job_level="entry level")
        self.assertEqual(code_entry, "entry_level")
        self.assertEqual(sen_entry, "Entry Level")

        sen_assoc, code_assoc = extract_seniority_rule_based("Software Engineer", "", job_level="associate")
        self.assertEqual(code_assoc, "associate")
        self.assertEqual(sen_assoc, "Junior / Associate")

        sen_mid, code_mid = extract_seniority_rule_based("Software Engineer", "", job_level="mid-senior level")
        self.assertEqual(code_mid, "mid_senior")
        self.assertEqual(sen_mid, "Mid-Senior Level")

        sen_dir, code_dir = extract_seniority_rule_based("Software Engineer", "", job_level="director")
        self.assertEqual(code_dir, "lead")
        self.assertEqual(sen_dir, "Director / Lead")

        # When title explicitly has Senior, title overrides inaccurate LinkedIn job_level
        sen_sr, code_sr = extract_seniority_rule_based("Senior Software Engineer", "", job_level="associate")
        self.assertEqual(code_sr, "senior")
        self.assertEqual(sen_sr, "Senior")

    def test_inferred_seniority_from_yoe(self):
        _, code_sr = extract_seniority_rule_based("DevOps Engineer", "", yoe="Min. 5 tahun")
        self.assertEqual(code_sr, "senior")

        _, code_lead = extract_seniority_rule_based("Cloud Engineer", "", yoe="Min. 10 tahun")
        self.assertEqual(code_lead, "lead")

        _, code_jr = extract_seniority_rule_based("Backend Engineer", "", yoe="0-2 tahun")
        self.assertEqual(code_jr, "associate")

    def test_qualitative_experience_and_special_skills(self):
        desc_qual = (
            "**Required Experience:**\n"
            "* Prior experience in configuring network and security infrastructures.\n"
            "* Experience with C\\+\\+, C#, and .NET frameworks."
        )
        self.assertEqual(extract_yoe_rule_based(desc_qual), "Berpengalaman")
        skills = extract_skills_rule_based(desc_qual)
        self.assertIn("C++", skills)
        self.assertIn("C#", skills)
        self.assertIn(".NET", skills)

    def test_clean_job_record_with_list_fields(self):
        from scraper import clean_job_record
        raw_record = {
            "id": "12345",
            "title": "DevOps Engineer",
            "skills": ["Docker", "Kubernetes"],
            "description": "Great job",
        }
        cleaned = clean_job_record(raw_record, default_site="linkedin")
        self.assertEqual(cleaned["skills"], ["Docker", "Kubernetes"])
        self.assertEqual(cleaned["site"], "linkedin")


class TestDiscordNotifierStreamRouting(unittest.TestCase):
    def test_embed_color_by_stream(self):
        # Product job
        product_job = {
            "title": "Associate Product Manager",
            "company": "Sirclo",
            "stream_key": "product_and_analysis",
            "stream_name": "Product & Business Analysis",
        }
        embed_prod = build_job_embed(product_job)
        self.assertEqual(embed_prod["color"], COLOR_STREAM_PRODUCT)

        # Data job
        data_job = {
            "title": "Data Analyst",
            "company": "Komerce",
            "stream_key": "data_and_ai",
            "stream_name": "Data & AI",
        }
        embed_data = build_job_embed(data_job)
        self.assertEqual(embed_data["color"], COLOR_STREAM_DATA)

        # Tech job
        tech_job = {
            "title": "Software Engineer",
            "company": "Startup",
            "stream_key": "tech_engineering",
            "stream_name": "Tech & Engineering",
        }
        embed_tech = build_job_embed(tech_job)
        self.assertEqual(embed_tech["color"], COLOR_STREAM_TECH)

        # Top Tier priority (overrides stream color to Gold)
        top_job = {
            "title": "Software Engineer",
            "company": "Shopee",
            "stream_key": "tech_engineering",
            "stream_name": "Tech & Engineering",
            "company_match": CompanyMatch("Shopee", "Top Tech", "🚀 Top Tech"),
        }
        embed_top = build_job_embed(top_job)
        self.assertEqual(embed_top["color"], COLOR_TOP_TIER)

    def test_webhook_resolution_fallback(self):
        cfg = Config(
            discord_webhook_url="https://discord.com/api/webhooks/default/123",
            discord_webhook_tech="https://discord.com/api/webhooks/tech/456",
        )
        notifier = DiscordNotifier(default_webhook_url=cfg.discord_webhook_url, config=cfg)

        # Tech job resolves to tech webhook
        tech_job = {"stream_key": "tech_engineering"}
        self.assertEqual(notifier.get_webhook_for_job(tech_job), "https://discord.com/api/webhooks/tech/456")

        # Product job (not set) falls back to default webhook
        prod_job = {"stream_key": "product_and_analysis"}
        self.assertEqual(notifier.get_webhook_for_job(prod_job), "https://discord.com/api/webhooks/default/123")

        # Disabling stream routing forces every stream onto the default webhook
        cfg_single = Config(
            discord_webhook_url="https://discord.com/api/webhooks/default/123",
            discord_webhook_tech="https://discord.com/api/webhooks/tech/456",
            discord_routing={"enable_stream_routing": False},
        )
        notifier_single = DiscordNotifier(default_webhook_url=cfg_single.discord_webhook_url, config=cfg_single)
        self.assertEqual(notifier_single.get_webhook_for_job(tech_job), "https://discord.com/api/webhooks/default/123")

    def test_embed_cta_and_clean_fallbacks(self):
        from discord_notifier import _resolve_thumbnail_url

        # Test CTA button name is non-empty (\u200b)
        job_with_url = {
            "title": "Backend Developer",
            "company": "Tech Corp",
            "job_url": "https://linkedin.com/jobs/view/12345",
            "site": "LinkedIn",
        }
        embed = build_job_embed(job_with_url)
        cta_field = [f for f in embed["fields"] if "Lamar Sekarang" in f.get("value", "")][0]
        self.assertEqual(cta_field["name"], "\u200b")

        # Test clean fallbacks
        yoe_field = [f for f in embed["fields"] if "Pengalaman" in f.get("name", "")][0]
        level_field = [f for f in embed["fields"] if "Level" in f.get("name", "")][0]
        self.assertEqual(yoe_field["value"], "Tidak Disebutkan")
        self.assertEqual(level_field["value"], "Semua Level")

        # Thumbnail domain comes from the matched catalog entry (super.money does not match EY)
        cfg = load_config("config.json")
        matcher = CompanyMatcher(top_companies_dict=cfg.top_companies)
        logo_supermoney = _resolve_thumbnail_url({"company": "super.money", "company_match": matcher.match("super.money")})
        self.assertNotIn("ey.com", logo_supermoney)

        logo_ey = _resolve_thumbnail_url({"company": "EY Indonesia", "company_match": matcher.match("EY Indonesia")})
        self.assertIn("ey.com", logo_ey)


class TestConfigAndCatalogUpdates(unittest.TestCase):
    def test_filter_mode_env_override_and_invalid_fallback(self):
        for valid_mode in ("only_top", "all", "highlight"):
            with patch.dict(os.environ, {"FILTER_MODE": valid_mode}, clear=False):
                cfg = load_config("config.json")
                self.assertEqual(cfg.filter_mode, valid_mode)

        with patch.dict(os.environ, {"FILTER_MODE": "nonexistent_mode"}, clear=False):
            with self.assertLogs("job_alerts.config", level="WARNING"):
                cfg = load_config("config.json")
            self.assertEqual(cfg.filter_mode, "highlight")

    def test_custom_companies_ignores_dict_entries_and_preserves_strings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "custom_config.json")
            payload = {
                "top_companies": {
                    "Custom Companies": [
                        {"name": "Dict Company", "aliases": ["dict company"]},
                        "Acme Corp",
                        "   ",
                        "Beta Labs",
                    ]
                }
            }
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            env_clean = {k: v for k, v in os.environ.items() if k != "CUSTOM_TOP_COMPANIES"}
            with patch.dict(os.environ, env_clean, clear=True):
                cfg = load_config(cfg_path)
            self.assertEqual(cfg.custom_companies, ["Acme Corp", "Beta Labs"])

    def test_get_role_id_for_stream_env_override_and_fallback(self):
        cfg = load_config("config.json")
        role_env_keys = ("DISCORD_ROLE_TECH", "DISCORD_ROLE_DATA", "DISCORD_ROLE_PRODUCT")
        env_clean = {k: v for k, v in os.environ.items() if k not in role_env_keys}

        with patch.dict(os.environ, env_clean, clear=True):
            self.assertEqual(cfg.get_role_id_for_stream("tech_engineering"), "1555093143299432550")
            self.assertEqual(cfg.get_role_id_for_stream("data_and_ai"), "1555092804307521546")
            self.assertEqual(cfg.get_role_id_for_stream("product_and_analysis"), "1555093143597088848")
            self.assertIsNone(cfg.get_role_id_for_stream("unknown_stream"))
            self.assertIsNone(cfg.get_role_id_for_stream(None))

        with patch.dict(
            os.environ,
            {
                "DISCORD_ROLE_TECH": "900111222333",
                "DISCORD_ROLE_DATA": "900444555666",
            },
            clear=False,
        ):
            self.assertEqual(cfg.get_role_id_for_stream("tech_engineering"), "900111222333")
            self.assertEqual(cfg.get_role_id_for_stream("data_and_ai"), "900444555666")

    def test_new_config_fields_defaults_and_env_overrides(self):
        override_keys = (
            "EXCLUDE_COMPANIES",
            "REQUIRE_STREAM_MATCH",
            "REPOST_COOLDOWN_DAYS",
            "SEEN_TTL_DAYS",
            "MAX_SEEN_HISTORY",
        )
        env_clean = {k: v for k, v in os.environ.items() if k not in override_keys}
        with patch.dict(os.environ, env_clean, clear=True):
            cfg = load_config("config.json")
            self.assertEqual(cfg.exclude_companies, [])
            self.assertTrue(cfg.require_stream_match)
            self.assertEqual(cfg.repost_cooldown_days, 14)
            self.assertEqual(cfg.seen_ttl_days, 30)
            self.assertEqual(cfg.max_seen_history, 3000)

        with patch.dict(
            os.environ,
            {
                "EXCLUDE_COMPANIES": "Spam Agency, Fake Recruiting",
                "REQUIRE_STREAM_MATCH": "false",
                "REPOST_COOLDOWN_DAYS": "7",
                "SEEN_TTL_DAYS": "45",
                "MAX_SEEN_HISTORY": "1500",
            },
            clear=False,
        ):
            cfg_override = load_config("config.json")
            self.assertEqual(cfg_override.exclude_companies, ["Spam Agency", "Fake Recruiting"])
            self.assertFalse(cfg_override.require_stream_match)
            self.assertEqual(cfg_override.repost_cooldown_days, 7)
            self.assertEqual(cfg_override.seen_ttl_days, 45)
            self.assertEqual(cfg_override.max_seen_history, 1500)

    def test_updated_company_catalog(self):
        cfg = load_config("config.json")
        matcher = CompanyMatcher(top_companies_dict=cfg.top_companies)

        for alias in ("Monee", "SeaMoney"):
            m = matcher.match(alias)
            self.assertIsNotNone(m, alias)
            self.assertEqual(m.canonical_name, "Shopee / Sea Group")

        m_smbc = matcher.match("SMBC Indonesia")
        self.assertIsNotNone(m_smbc)
        self.assertEqual(m_smbc.canonical_name, "SMBC Indonesia (BTPN / Jenius)")

        m_eyp = matcher.match("EY-Parthenon")
        self.assertIsNotNone(m_eyp)
        self.assertEqual(m_eyp.canonical_name, "EY (Ernst & Young)")

        m_paragon = matcher.match("Paragon")
        self.assertIsNotNone(m_paragon)
        self.assertTrue(bool(m_paragon.domain))
        self.assertEqual(m_paragon.domain, "paragon-innovation.com")

        self.assertIsNone(matcher.match("eFishery"))
        all_names = [
            entry.get("name", "").lower()
            for entries in cfg.top_companies.values()
            if isinstance(entries, list)
            for entry in entries
            if isinstance(entry, dict)
        ]
        self.assertFalse(any("efishery" in name for name in all_names))


class TestJobDeduplicator(unittest.TestCase):
    def test_id_and_secondary_url_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            dedup = JobDeduplicator(filepath=seen_path, repost_cooldown_days=0)

            dedup.mark_seen(
                {
                    "id": "li-1001",
                    "title": "Software Engineer",
                    "company": "Alpha Tech",
                    "job_url": "https://www.linkedin.com/jobs/view/1001",
                    "job_url_direct": "https://alpha.example.com/careers/1001",
                }
            )

            self.assertTrue(dedup.is_seen("li-1001"))
            self.assertTrue(
                dedup.is_seen(
                    {
                        "id": "different-id",
                        "title": "Other Role",
                        "company": "Other Co",
                        "job_url": "https://www.linkedin.com/jobs/view/1001",
                    }
                )
            )
            self.assertTrue(
                dedup.is_seen(
                    {
                        "title": "Other Role",
                        "company": "Other Co",
                        "job_url_direct": "https://alpha.example.com/careers/1001",
                    }
                )
            )
            self.assertTrue(
                dedup.is_seen(
                    {
                        "id": "yet-another-id",
                        "job_url": "https://alpha.example.com/careers/1001",
                    }
                )
            )
            self.assertFalse(
                dedup.is_seen(
                    {
                        "id": "li-2002",
                        "title": "Backend Engineer",
                        "company": "Beta Tech",
                        "job_url": "https://www.linkedin.com/jobs/view/2002",
                    }
                )
            )

    def test_company_title_repost_cooldown_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            dedup = JobDeduplicator(filepath=seen_path, repost_cooldown_days=14)

            dedup.mark_seen(
                {
                    "id": "orig-1",
                    "title": "Backend Engineer",
                    "company": "Shopee",
                    "job_url": "https://www.linkedin.com/jobs/view/1",
                }
            )

            repost = {
                "id": "repost-2",
                "title": "Backend Engineer!",
                "company": "  shopee ",
                "job_url": "https://www.linkedin.com/jobs/view/2",
            }
            self.assertTrue(dedup.is_seen(repost))

            expired_ts = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
            dedup.seen_data["orig-1"]["first_seen"] = expired_ts
            dedup._rebuild_indexes()
            self.assertFalse(dedup.is_seen(repost))

    def test_within_batch_company_title_dedup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            dedup = JobDeduplicator(filepath=seen_path)

            batch = [
                {
                    "id": "batch-1",
                    "title": "Data Analyst",
                    "company": "GoTo",
                    "job_url": "https://www.linkedin.com/jobs/view/11",
                },
                {
                    "id": "batch-2",
                    "title": "Data Analyst",
                    "company": "GoTo",
                    "job_url": "https://www.linkedin.com/jobs/view/22",
                },
                {
                    "id": "batch-3",
                    "title": "Data Engineer",
                    "company": "GoTo",
                    "job_url": "https://www.linkedin.com/jobs/view/33",
                },
            ]
            unseen = dedup.filter_unseen(batch)
            self.assertEqual([j["id"] for j in unseen], ["batch-1", "batch-3"])

    def test_ttl_and_timestamp_sorted_prune_with_reversed_insertion(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            dedup = JobDeduplicator(filepath=seen_path, max_history=2, ttl_days=30)

            now = datetime.now(timezone.utc)
            # Insert in reversed chronological order to verify timestamp sorting, not dict order
            dedup.seen_data = {
                "newest": {
                    "title": "Role A",
                    "company": "Co A",
                    "first_seen": (now - timedelta(days=1)).isoformat(),
                },
                "expired": {
                    "title": "Role Expired",
                    "company": "Co Exp",
                    "first_seen": (now - timedelta(days=45)).isoformat(),
                },
                "middle": {
                    "title": "Role B",
                    "company": "Co B",
                    "first_seen": (now - timedelta(days=5)).isoformat(),
                },
                "oldest_valid": {
                    "title": "Role C",
                    "company": "Co C",
                    "first_seen": (now - timedelta(days=12)).isoformat(),
                },
            }

            dedup._prune()
            self.assertEqual(set(dedup.seen_data.keys()), {"newest", "middle"})

    def test_atomic_save_and_load_roundtrip_preserves_location_and_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen_jobs.json")
            dedup = JobDeduplicator(filepath=seen_path)

            dedup.mark_seen(
                {
                    "id": "job-sent",
                    "title": "Software Engineer",
                    "company": "Traveloka",
                    "location": "Jakarta Selatan, Indonesia",
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/777",
                },
                status="sent",
            )
            dedup.mark_seen(
                {
                    "id": "job-rejected",
                    "title": "Principal Engineer",
                    "company": "Startup X",
                    "location": "Bandung, Indonesia",
                    "site": "indeed",
                    "job_url": "https://id.indeed.com/viewjob?jk=888",
                },
                status="rejected",
            )
            dedup.save()

            self.assertFalse(dedup.dirty)
            self.assertTrue(os.path.exists(seen_path))
            self.assertFalse(os.path.exists(f"{seen_path}.tmp"))

            reloaded = JobDeduplicator(filepath=seen_path)
            self.assertEqual(reloaded.seen_data["job-sent"]["location"], "Jakarta Selatan, Indonesia")
            self.assertEqual(reloaded.seen_data["job-sent"]["status"], "sent")
            self.assertEqual(reloaded.seen_data["job-rejected"]["location"], "Bandung, Indonesia")
            self.assertEqual(reloaded.seen_data["job-rejected"]["status"], "rejected")
            self.assertTrue(reloaded.is_seen({"job_url": "https://www.linkedin.com/jobs/view/777"}))


class TestExtractorFixes(unittest.TestCase):
    def test_mid_senior_job_level_refinement(self):
        _, code_lead = extract_seniority_rule_based(
            "Software Engineer",
            "Requirements: Minimum 8 years experience building distributed systems.",
            job_level="Mid-Senior level",
        )
        self.assertEqual(code_lead, "lead")

        _, code_mid = extract_seniority_rule_based(
            "Software Engineer",
            "Build reliable web services with our engineering team.",
            job_level="Mid-Senior level",
        )
        self.assertEqual(code_mid, "mid_senior")

    def test_seniority_from_yoe_high_ranges(self):
        res_senior = _seniority_from_yoe("5-8 tahun")
        self.assertIsNotNone(res_senior)
        self.assertEqual(res_senior[1], "senior")

        res_lead = _seniority_from_yoe("8-10 tahun")
        self.assertIsNotNone(res_lead)
        self.assertEqual(res_lead[1], "lead")

    def test_extract_with_ai_mid_senior_and_non_dict_payload(self):
        mock_resp_mid = MagicMock()
        mock_resp_mid.status_code = 200
        mock_resp_mid.json.return_value = {
            "skills": ["Python", "SQL"],
            "yoe": "3-5 tahun",
            "seniority": "Mid-Senior Level",
            "summary": "Backend platform role.",
        }
        with patch.object(extractor._AI_SESSION, "post", return_value=mock_resp_mid):
            insights = extract_with_ai(
                title="Software Engineer",
                company="GoTo",
                description="Python and SQL.",
                api_url="https://ai.example.com/extract",
                api_key="secret",
            )
        self.assertIsNotNone(insights)
        self.assertEqual(insights.level_code, "mid_senior")
        self.assertEqual(insights.source, "ai")

        mock_resp_list = MagicMock()
        mock_resp_list.status_code = 200
        mock_resp_list.json.return_value = ["unexpected", "list"]
        with patch.object(extractor._AI_SESSION, "post", return_value=mock_resp_list):
            with self.assertLogs("job_alerts.extractor", level="WARNING"):
                bad_insights = extract_with_ai(
                    title="Software Engineer",
                    company="GoTo",
                    description="Python.",
                    api_url="https://ai.example.com/extract",
                )
        self.assertIsNone(bad_insights)

    def test_yoe_about_us_vs_requirements_and_inverted_range(self):
        desc = (
            "About Us: With over 15 years in the industry, we serve millions of users.\n"
            "Requirements: Fresh graduate or minimum 1 year experience in analytics."
        )
        self.assertEqual(extract_yoe_rule_based(desc), "Min. 1 tahun")
        self.assertIsNone(extract_yoe_rule_based("5-2 years"))
        self.assertEqual(extract_yoe_rule_based("5-2 years; 2-4 years"), "2-4 tahun")

    def test_skill_false_positives_and_stream_prioritization(self):
        noisy = (
            "Excel in a fast-paced team. Track RAG status. "
            "React quickly. Spark innovation. Swift delivery."
        )
        self.assertEqual(extract_skills_rule_based(noisy), [])

        data_ai_desc = (
            "Tech stack includes HTML5, CSS3, Git, Linux, JavaScript, TypeScript, Docker, "
            "Kubernetes, PostgreSQL, Python, SQL, PyTorch, TensorFlow, LLM, RAG, Apache Spark, "
            "and Apache Airflow."
        )
        top_skills = extract_skills_rule_based(data_ai_desc, max_skills=8, stream_key="data_and_ai")
        self.assertEqual(len(top_skills), 8)
        for expected in ("PyTorch", "LLM", "RAG", "Apache Spark"):
            self.assertIn(expected, top_skills)
        for generic in ("HTML/CSS", "Git", "Linux"):
            self.assertNotIn(generic, top_skills)


class TestScraperFixes(unittest.TestCase):
    def test_fetch_jobs_with_stats_missing_id_and_url_do_not_collide(self):
        cfg = Config(
            search_terms=["Software Engineer"],
            locations=["Jakarta"],
            site_names=["linkedin"],
            enable_indeed_fallback=False,
        )
        mock_records = [
            {"id": None, "job_url": None, "job_url_direct": None, "title": "Engineer A"},
            {"id": None, "job_url": None, "job_url_direct": None, "title": "Engineer B"},
        ]
        with patch("scraper._scrape_site_with_status", return_value=(mock_records, True)):
            jobs, stats = fetch_jobs_with_stats(cfg, query_delay_range=(0.0, 0.0))

        self.assertEqual(len(jobs), 2)
        self.assertEqual([j["title"] for j in jobs], ["Engineer A", "Engineer B"])
        self.assertEqual(stats["total_found"], 2)
        self.assertEqual(stats["queries_attempted"], 1)
        self.assertEqual(stats["queries_failed"], 0)

    def test_fetch_jobs_with_stats_tracks_failures_and_indeed_fallback(self):
        cfg = Config(
            search_terms=["Software Engineer", "Data Analyst"],
            locations=["Jakarta"],
            site_names=["linkedin"],
            enable_indeed_fallback=True,
        )

        def fake_scrape(site, search_term, location, cfg, results_wanted=None, fetch_descriptions=None):
            if site == "linkedin" and search_term == "Software Engineer":
                return [], True
            if site == "indeed" and search_term == "Software Engineer":
                return [{"id": "ind-1", "title": "Software Engineer", "site": "indeed"}], True
            if site == "linkedin" and search_term == "Data Analyst":
                return [], False
            if site == "indeed" and search_term == "Data Analyst":
                return [], False
            return [], True

        with patch("scraper._scrape_site_with_status", side_effect=fake_scrape) as mocked:
            jobs, stats = fetch_jobs_with_stats(cfg, query_delay_range=(0.0, 0.0))

        self.assertEqual(mocked.call_count, 4)
        self.assertEqual(stats["queries_attempted"], 4)
        self.assertEqual(stats["queries_failed"], 2)
        self.assertEqual(stats["total_found"], 1)
        self.assertEqual(jobs[0]["id"], "ind-1")

    def test_fetch_linkedin_descriptions_parses_html_and_retries_429(self):
        guest_html = """
        <html>
          <body>
            <div class="show-more-less-html__markup">
              <p>Build scalable backend services using Python and PostgreSQL.</p>
              <p>Requirements: 1-3 years experience.</p>
            </div>
            <ul class="description__job-criteria-list">
              <li>
                <h3 class="description__job-criteria-subheader">Seniority level</h3>
                <span class="description__job-criteria-text">Associate</span>
              </li>
              <li>
                <h3 class="description__job-criteria-subheader">Employment type</h3>
                <span class="description__job-criteria-text">Full-time</span>
              </li>
            </ul>
          </body>
        </html>
        """
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "1"}

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.url = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4012345678"
        resp_200.text = guest_html

        mock_session = MagicMock()
        mock_session.__enter__.return_value = mock_session
        mock_session.__exit__.return_value = False
        mock_session.get.side_effect = [resp_429, resp_200]

        jobs = [
            {
                "id": "li-4012345678",
                "site": "linkedin",
                "title": "Backend Engineer",
                "description": None,
                "job_level": None,
            }
        ]

        with patch("scraper.requests.Session", return_value=mock_session), patch("scraper.time.sleep") as mock_sleep:
            with self.assertLogs("job_alerts.scraper", level="WARNING"):
                enriched = fetch_linkedin_descriptions(jobs, delay=0.0)

        self.assertEqual(enriched, 1)
        self.assertEqual(mock_session.get.call_count, 2)
        mock_sleep.assert_called_once_with(1.0)
        self.assertIn("Build scalable backend services", jobs[0]["description"])
        self.assertEqual(jobs[0]["job_level"], "associate")
        self.assertEqual(jobs[0]["job_type"], "full_time")


class TestDiscordNotifierFixes(unittest.TestCase):
    def test_dynamic_has_any_webhook_detects_custom_stream_key(self):
        cfg = Config(
            discord_webhook_url="",
            discord_routing={
                "enable_stream_routing": True,
                "streams": {
                    "custom_security": {
                        "name": "Security",
                        "channel_webhook_env": "DISCORD_WEBHOOK_CUSTOM_SEC",
                    }
                },
            },
        )
        notifier = DiscordNotifier(default_webhook_url="", config=cfg)

        env_clean = {k: v for k, v in os.environ.items() if k != "DISCORD_WEBHOOK_CUSTOM_SEC"}
        with patch.dict(os.environ, env_clean, clear=True):
            self.assertFalse(notifier.has_any_webhook())

        with patch.dict(
            os.environ,
            {"DISCORD_WEBHOOK_CUSTOM_SEC": "https://discord.com/api/webhooks/12345/token"},
            clear=False,
        ):
            self.assertTrue(notifier.has_any_webhook())

    def test_is_valid_webhook_url_domains(self):
        for valid in (
            "https://discord.com/api/webhooks/123/abc",
            "https://discordapp.com/api/webhooks/123/abc",
            "https://canary.discord.com/api/webhooks/123/abc",
            "https://ptb.discord.com/api/webhooks/123/abc",
        ):
            self.assertTrue(_is_valid_webhook_url(valid), valid)

        for invalid in (
            "",
            "https://discord.com/api/webhooks/",
            "https://example.com/api/webhooks/123/abc",
            "http://discord.com/api/webhooks/123/abc",
            "https://discord.com/api/webhooks/123/abc def",
        ):
            self.assertFalse(_is_valid_webhook_url(invalid), invalid)

    def test_send_single_job_error_and_retry_behavior(self):
        notifier = DiscordNotifier(
            default_webhook_url="https://discord.com/api/webhooks/123/token",
            delay=0.2,
        )
        sample_job = {
            "title": "Software Engineer",
            "company": "Tech Co",
            "stream_key": "tech_engineering",
            "stream_name": "Tech & Engineering",
        }

        # Permanent client errors (400 / 404) abort immediately on attempt 1
        for status_code in (400, 404):
            resp_err = MagicMock(status_code=status_code, text="Client Error")
            with patch.object(notifier.session, "post", return_value=resp_err) as mock_post, patch(
                "discord_notifier.time.sleep"
            ) as mock_sleep:
                with self.assertLogs("job_alerts.discord", level="ERROR"):
                    ok = notifier.send_single_job(sample_job, max_retries=3)
            self.assertFalse(ok)
            self.assertEqual(mock_post.call_count, 1)
            mock_sleep.assert_not_called()

        # HTTP 429 retries with retry_after clamped to <= 30s
        resp_429 = MagicMock(status_code=429, text="Rate limited")
        resp_429.json.return_value = {"retry_after": 120.0}
        resp_ok = MagicMock(status_code=204, text="")
        with patch.object(notifier.session, "post", side_effect=[resp_429, resp_ok]) as mock_post, patch(
            "discord_notifier.time.sleep"
        ) as mock_sleep:
            with self.assertLogs("job_alerts.discord", level="WARNING"):
                ok = notifier.send_single_job(sample_job, max_retries=3)
        self.assertTrue(ok)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(30.0)

        # HTTP 500 retries with linear backoff (1.5 * attempt)
        resp_500 = MagicMock(status_code=500, text="Server Error")
        with patch.object(notifier.session, "post", side_effect=[resp_500, resp_ok]) as mock_post, patch(
            "discord_notifier.time.sleep"
        ) as mock_sleep:
            with self.assertLogs("job_alerts.discord", level="ERROR"):
                ok = notifier.send_single_job(sample_job, max_retries=3)
        self.assertTrue(ok)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(1.5)

    def test_notify_jobs_mentions_once_per_stream_and_invokes_on_sent(self):
        notifier = DiscordNotifier(
            default_webhook_url="https://discord.com/api/webhooks/123/token",
            delay=0.2,
        )
        jobs = [
            {"id": "1", "title": "Backend Dev", "company": "A", "stream_key": "tech_engineering", "role_id": "111"},
            {"id": "2", "title": "Frontend Dev", "company": "B", "stream_key": "tech_engineering", "role_id": "111"},
            {"id": "3", "title": "Data Analyst", "company": "C", "stream_key": "data_and_ai", "role_id": "222"},
            {"id": "4", "title": "ML Engineer", "company": "D", "stream_key": "data_and_ai", "role_id": "222"},
        ]
        sent_callbacks = []
        resp_ok = MagicMock(status_code=204, text="")

        with patch.object(notifier.session, "post", return_value=resp_ok) as mock_post, patch(
            "discord_notifier.time.sleep"
        ):
            sent = notifier.notify_jobs(jobs, on_sent=lambda j: sent_callbacks.append(j["id"]))

        self.assertEqual(len(sent), 4)
        self.assertEqual(sent_callbacks, ["1", "2", "3", "4"])

        payloads = [call.kwargs["json"] for call in mock_post.call_args_list]
        self.assertEqual(payloads[0].get("content"), "<@&111>")
        self.assertNotIn("content", payloads[1])
        self.assertEqual(payloads[2].get("content"), "<@&222>")
        self.assertNotIn("content", payloads[3])

    def test_build_job_embed_formatting_and_safety(self):
        job = {
            "title": "Software Engineer",
            "company": "Example Corp",
            "location": "Jakarta",
            "job_type": "fulltime",
            "job_url": "not a valid url",
            "company_logo": "https://cdn.example.com/brand.svg?v=2",
            "site": "linkedin",
        }
        embed = build_job_embed(job)

        # Divider length <= 32
        divider_line = embed["description"].splitlines()[-1]
        self.assertTrue(set(divider_line) == {"─"})
        self.assertLessEqual(len(divider_line), 32)

        # "fulltime" -> "Full-time"
        type_field = [f for f in embed["fields"] if "Tipe Kerja" in f["name"]][0]
        self.assertEqual(type_field["value"], "Full-time")

        # Malformed URL omitted safely
        self.assertNotIn("url", embed)
        self.assertFalse(any("Lamar Sekarang" in f["value"] for f in embed["fields"]))

        # .svg?v=2 thumbnail skipped in favor of raster fallback
        thumb_url = embed["thumbnail"]["url"]
        self.assertNotIn(".svg", thumb_url)
        self.assertEqual(thumb_url, _resolve_thumbnail_url(job))


class TestMainPipelineFixes(unittest.TestCase):
    def test_is_location_allowed_jabodetabek_and_foreign_remote(self):
        jakarta_only = ["Jakarta"]
        for loc in ("Tangerang", "Depok", "Bekasi", "Bogor", "BSD City"):
            self.assertTrue(is_location_allowed({"location": loc}, jakarta_only), loc)

        # Foreign-locked remote postings rejected
        self.assertFalse(
            is_location_allowed({"location": "Remote - United States", "is_remote": True}, jakarta_only)
        )
        self.assertFalse(
            is_location_allowed({"location": "Austin, TX (Remote)", "is_remote": True}, jakarta_only)
        )
        self.assertFalse(
            is_location_allowed({"location": "Remote - United States", "is_remote": False}, jakarta_only)
        )

        # Global / Indonesian remote postings still allowed
        self.assertTrue(is_location_allowed({"location": "Remote Friendly", "is_remote": True}, jakarta_only))
        self.assertTrue(is_location_allowed({"location": "Worldwide", "is_remote": True}, jakarta_only))
        self.assertTrue(is_location_allowed({"location": "Remote - Indonesia", "is_remote": True}, jakarta_only))

    def test_company_blocklist_and_stream_relevance_filters(self):
        cfg = load_config("config.json")
        routing = cfg.discord_routing

        jobs_co = [
            {"title": "Backend Engineer", "company": "PT Spam Outsourcing"},
            {"title": "Backend Engineer", "company": "GoTo"},
        ]
        kept_co = filter_by_company_blocklist(jobs_co, ["Spam Outsourcing"])
        self.assertEqual([j["company"] for j in kept_co], ["GoTo"])

        noisy_titles = ("Specifier ADP", "Sales ADP Manager", "FORECASTING")
        for title in noisy_titles:
            self.assertFalse(
                is_title_stream_relevant({"title": title, "matched_query": "Product Manager @ Jakarta"}, routing),
                title,
            )

        valid_titles = (
            "Product Management, ShopeeFood",
            "Product Analyst",
            "Experience BA",
            "DotNet & React Dev",
        )
        for title in valid_titles:
            self.assertTrue(is_title_stream_relevant({"title": title}, routing), title)

        mixed_jobs = [{"title": t} for t in noisy_titles + valid_titles]
        kept_rel = filter_by_stream_relevance(mixed_jobs, routing)
        self.assertEqual([j["title"] for j in kept_rel], list(valid_titles))

    def test_enrich_jobs_ai_circuit_breaker(self):
        cfg = Config(ai_api_url="https://ai.example.com/extract", ai_api_key="test-key")
        matcher = CompanyMatcher()
        jobs = [{"title": f"Software Engineer {i}", "company": "Tech Co"} for i in range(7)]

        observed_urls = []
        # 2 failures -> 1 success (resets counter!) -> 3 failures (trips breaker) -> 7th job gets ai_api_url=None
        sources = ["rule-based", "rule-based", "ai", "rule-based", "rule-based", "rule-based", "rule-based"]

        def fake_extract(job, ai_api_url=None, ai_api_key=None, stream_key=None):
            idx = len(observed_urls)
            observed_urls.append(ai_api_url)
            return JobInsights(source=sources[idx])

        with patch("main.extract_job_insights", side_effect=fake_extract):
            with self.assertLogs("job_alerts.main", level="WARNING"):
                enrich_jobs(jobs, matcher, cfg)

        self.assertEqual(observed_urls[:6], ["https://ai.example.com/extract"] * 6)
        self.assertIsNone(observed_urls[6])

    def _make_pipeline_config(self, seen_path: str) -> Config:
        base = load_config("config.json")
        base.seen_jobs_file = seen_path
        base.discord_webhook_url = "https://discord.com/api/webhooks/12345/valid-token"
        base.discord_routing["enable_stream_routing"] = False
        base.linkedin_fetch_description = False
        base.delay_between_alerts = 0.2
        base.dry_run = False
        return base

    def test_run_job_alerts_exits_1_when_all_scrape_queries_fail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = self._make_pipeline_config(os.path.join(tmpdir, "seen.json"))
            failed_stats = {"queries_attempted": 3, "queries_failed": 3, "total_found": 0}
            with patch("main.fetch_jobs_with_stats", return_value=([], failed_stats)):
                with self.assertLogs("job_alerts.main", level="ERROR"):
                    code = run_job_alerts(cfg)
            self.assertEqual(code, 1)

    def test_run_job_alerts_exits_1_when_zero_discord_sends_succeed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = self._make_pipeline_config(os.path.join(tmpdir, "seen.json"))
            scraped = [
                {
                    "id": "li-9001",
                    "title": "Software Engineer",
                    "company": "GoTo",
                    "location": "Jakarta, Indonesia",
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/9001",
                    "description": "Python and Go backend engineering.",
                }
            ]
            stats = {"queries_attempted": 1, "queries_failed": 0, "total_found": 1}
            with patch("main.fetch_jobs_with_stats", return_value=(scraped, stats)), patch.object(
                DiscordNotifier, "notify_jobs", return_value=[]
            ):
                with self.assertLogs("job_alerts.main", level="ERROR"):
                    code = run_job_alerts(cfg)
            self.assertEqual(code, 1)

    def test_run_job_alerts_persists_sent_jobs_on_crash_in_finally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            cfg = self._make_pipeline_config(seen_path)
            scraped = [
                {
                    "id": "li-crash-1",
                    "title": "Backend Developer",
                    "company": "GoTo",
                    "location": "Jakarta, Indonesia",
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/10001",
                    "description": "Python backend developer.",
                },
                {
                    "id": "li-crash-2",
                    "title": "Data Analyst",
                    "company": "Traveloka",
                    "location": "Jakarta, Indonesia",
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/10002",
                    "description": "SQL and Tableau.",
                },
            ]
            stats = {"queries_attempted": 1, "queries_failed": 0, "total_found": 2}

            def crashing_notify(self_notifier, jobs, on_sent=None):
                if on_sent and jobs:
                    on_sent(jobs[0])
                raise RuntimeError("Simulated mid-batch crash")

            with patch("main.fetch_jobs_with_stats", return_value=(scraped, stats)), patch.object(
                DiscordNotifier, "notify_jobs", autospec=True, side_effect=crashing_notify
            ):
                with self.assertRaises(RuntimeError):
                    run_job_alerts(cfg)

            reloaded = JobDeduplicator(filepath=seen_path)
            self.assertTrue(reloaded.is_seen("li-crash-1"))
            self.assertEqual(reloaded.seen_data["li-crash-1"]["status"], "sent")
            self.assertFalse(reloaded.is_seen("li-crash-2"))

    def test_run_job_alerts_writes_github_step_summary(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            seen_path = os.path.join(tmpdir, "seen.json")
            summary_path = os.path.join(tmpdir, "step_summary.md")
            cfg = self._make_pipeline_config(seen_path)
            scraped = [
                {
                    "id": "li-sum-1",
                    "title": "Data Engineer",
                    "company": "Traveloka",
                    "location": "Jakarta, Indonesia",
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/20001",
                    "description": "Python, SQL, and Apache Airflow.",
                }
            ]
            stats = {"queries_attempted": 1, "queries_failed": 0, "total_found": 1}

            def fake_notify(self_notifier, jobs, on_sent=None):
                for j in jobs:
                    if on_sent:
                        on_sent(j)
                return list(jobs)

            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary_path}, clear=False), patch(
                "main.fetch_jobs_with_stats", return_value=(scraped, stats)
            ), patch.object(DiscordNotifier, "notify_jobs", autospec=True, side_effect=fake_notify):
                code = run_job_alerts(cfg)

            self.assertEqual(code, 0)
            self.assertTrue(os.path.exists(summary_path))
            with open(summary_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Job Alert Bot Run Summary", content)
            self.assertIn("**Sent to Discord:** 1", content)
            self.assertIn("Data & AI", content)


if __name__ == "__main__":
    unittest.main()
