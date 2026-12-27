"""Information extraction module for job skills, YoE, and seniority with AI fallback."""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
import requests

logger = logging.getLogger("job_alerts.extractor")

_AI_SESSION = requests.Session()


@dataclass
class JobInsights:
    skills: List[str] = field(default_factory=list)
    yoe: Optional[str] = None
    seniority: str = "Not Specified"
    level_code: str = "mid_senior"  # 'internship', 'entry_level', 'associate', 'mid_senior', 'senior', 'lead'
    summary: Optional[str] = None
    source: str = "rule-based"  # 'rule-based' or 'ai'


def clean_job_text(text: str) -> str:
    """Normalize markdown escapes, non-breaking spaces, and typography for reliable regex parsing."""
    if not text:
        return ""
    # Unescape markdown-escaped punctuation (e.g. 5\+ -> 5+, 3\-5 -> 3-5, C\+\+ -> C++)
    cleaned = re.sub(r"\\([+\-*_#&\\./()\[\]])", r"\1", text)
    cleaned = cleaned.replace("’", "'").replace("‘", "'").replace("`", "'")
    cleaned = cleaned.replace("\u00a0", " ").replace("\xa0", " ").replace("\u200b", " ")
    return cleaned


# Curated CS, SI, Tech & Product Skills grouped by stream affinity:
# (regex_pattern, canonical_display_name, category)
# Categories: "core", "tech_engineering", "product_and_analysis", "data_and_ai", "general"
_SKILL_SPECS: List[Tuple[str, str, str]] = [
    # Core Cross-Stream Languages
    (r"\bpython\b", "Python", "core"),
    (r"\bsql\b", "SQL", "core"),

    # Programming Languages
    (r"\btypescript\b", "TypeScript", "tech_engineering"),
    (r"\bjavascript\b", "JavaScript", "tech_engineering"),
    # Ambiguous English words ("go", "react", "swift", "express", "excel", "spark", "spring", "notion")
    # need tech context or exact capitalization via scoped (?-i:...) with negative lookaheads,
    # otherwise ordinary prose produces fake skills.
    (
        r"\bgolang\b|\bgo\s*(?:lang(?:uage)?|programming)\b|(?<=[,/(])\s*(?-i:Go)\b|(?-i:\bGo\b)(?=\s*[,/])",
        "Go",
        "tech_engineering",
    ),
    (r"(?<!west )(?<!east )(?<!central )(?<!north )\bjava\b", "Java", "tech_engineering"),
    (r"\bkotlin\b", "Kotlin", "tech_engineering"),
    (
        r"(?-i:\bSwiftUI\b)|(?-i:\bSwift\b)(?!\s+(?:delivery|action|response|execution|decision|resolution)\b)",
        "Swift",
        "tech_engineering",
    ),
    (r"\bdart\b", "Dart", "tech_engineering"),
    (r"\brust\b", "Rust", "tech_engineering"),
    (r"\bc\+\+(?!\w)", "C++", "tech_engineering"),
    (r"\bc#(?!\w)", "C#", "tech_engineering"),
    (r"(?:(?<!\w)\.net\b|\bdotnet\b)", ".NET", "tech_engineering"),
    (r"\bphp\b", "PHP", "tech_engineering"),
    (r"\bruby\b", "Ruby", "tech_engineering"),
    (r"\br\s+programming\b|\br\s+lang\b", "R", "data_and_ai"),

    # Frontend Technologies
    (
        r"\breact\.?js\b|(?-i:\bReact\b)(?!\s+(?:quickly|fast|rapidly|to|well|positively|promptly)\b)",
        "React",
        "tech_engineering",
    ),
    (r"\bnext\.?js\b", "Next.js", "tech_engineering"),
    (r"\bvue\b|\bvue\.js\b|\bvuejs\b", "Vue.js", "tech_engineering"),
    (r"\bnuxt\.?js\b", "Nuxt.js", "tech_engineering"),
    (r"\bangular\b", "Angular", "tech_engineering"),
    (r"\bsvelte\b", "Svelte", "tech_engineering"),
    (r"\btailwind\b|\btailwindcss\b", "Tailwind CSS", "tech_engineering"),
    (r"\bhtml5?\b|\bcss3?\b", "HTML/CSS", "general"),
    (r"\bredux\b", "Redux", "tech_engineering"),

    # Backend & API Frameworks
    (r"\bnode\.?js\b|\bnodejs\b", "Node.js", "tech_engineering"),
    (r"\bexpress\.?js\b|\bnode(?:\.?js)?\s*(?:/|&|\+|and)\s*express\b", "Express.js", "tech_engineering"),
    (r"\bnest\.?js\b|\bnestjs\b", "NestJS", "tech_engineering"),
    (r"\bfastapi\b", "FastAPI", "tech_engineering"),
    (r"\bdjango\b", "Django", "tech_engineering"),
    (r"\bflask\b", "Flask", "tech_engineering"),
    (r"\bspring\s*boot\b", "Spring Boot", "tech_engineering"),
    (
        r"\bspring\s+(?:framework|mvc|cloud|security|data|batch|webflux)\b"
        r"|(?-i:\bSpring\b)(?!\s+(?:boot|20\d{2}|semester|term|cohort|break|season|intern(?:ship)?|recruitment|program)\b)",
        "Spring",
        "tech_engineering",
    ),
    (r"\blaravel\b", "Laravel", "tech_engineering"),
    (r"\bgraphql\b", "GraphQL", "tech_engineering"),
    (r"\brest\s*api\b|\brestful\b", "REST API", "tech_engineering"),
    (r"\bgrpc\b", "gRPC", "tech_engineering"),
    (r"\bopenapi\b|\bswagger\b", "OpenAPI/Swagger", "tech_engineering"),

    # Mobile & BaaS
    (r"\bflutter\b", "Flutter", "tech_engineering"),
    (r"\breact\s*native\b", "React Native", "tech_engineering"),
    (r"\bandroid\b", "Android", "tech_engineering"),
    (r"\bios\b", "iOS", "tech_engineering"),
    (r"\bfirebase\b", "Firebase", "tech_engineering"),
    (r"\bsupabase\b", "Supabase", "tech_engineering"),

    # Product Management, Collaboration & Agile / Scrum
    (r"\bjira\b", "Jira", "product_and_analysis"),
    (r"\bconfluence\b", "Confluence", "product_and_analysis"),
    (r"\bfigma\b", "Figma", "product_and_analysis"),
    (r"\bwireframing\b|\bwireframe\b", "Wireframing", "product_and_analysis"),
    (r"\bprd\b|\bproduct\s*requirements?\s*doc(?:ument)?\b", "PRD", "product_and_analysis"),
    (r"\bproduct\s*roadmap\b", "Product Roadmap", "product_and_analysis"),
    (r"\buser\s*stories\b", "User Stories", "product_and_analysis"),
    (r"\ba/b\s*test(?:ing)?\b", "A/B Testing", "product_and_analysis"),
    (r"\bmixpanel\b", "Mixpanel", "product_and_analysis"),
    (r"\bamplitude\b", "Amplitude", "product_and_analysis"),
    (r"\bgoogle\s+analytics\b|\bga4\b", "Google Analytics / GA4", "product_and_analysis"),
    (r"\bproduct\s*lifecycle\b", "Product Lifecycle", "product_and_analysis"),
    (r"\bagile\b|\bscrum\b", "Agile/Scrum", "product_and_analysis"),
    (r"(?-i:\bNotion\b)(?!\s+(?:of|that)\b)", "Notion", "product_and_analysis"),
    (r"\bmiro\b", "Miro", "product_and_analysis"),
    (r"\bn8n\b", "n8n", "product_and_analysis"),

    # Business Analysis, Enterprise Systems & ERP (SI)
    (r"\bbpmn\b", "BPMN", "product_and_analysis"),
    (r"\buml\b", "UML", "product_and_analysis"),
    (r"\bflowchart\b|\bdata\s*flow\s*diagram\b|\bdfd\b", "Flowchart/DFD", "product_and_analysis"),
    (r"\bbrd\b|\bbusiness\s*requirements?\b", "BRD", "product_and_analysis"),
    (r"\bfsd\b|\bfunctional\s*specifications?\b", "FSD", "product_and_analysis"),
    (r"\bgap\s*analysis\b", "Gap Analysis", "product_and_analysis"),
    (r"\bstakeholder\s*management\b", "Stakeholder Management", "product_and_analysis"),
    (r"\bdata\s*modeling\b", "Data Modeling", "data_and_ai"),
    (r"\bsap\b", "SAP", "product_and_analysis"),
    (r"\bodoo\b", "Odoo", "product_and_analysis"),
    (r"\bsalesforce\b", "Salesforce", "product_and_analysis"),

    # Business Intelligence & Analytics
    (r"\bpower\s*bi\b", "Power BI", "data_and_ai"),
    (r"\btableau\b", "Tableau", "data_and_ai"),
    (r"\blooker\b|\blooker\s*studio\b", "Looker", "data_and_ai"),
    (r"\bmetabase\b", "Metabase", "data_and_ai"),
    (r"\bdax\b", "DAX", "data_and_ai"),
    (
        r"\b(?:ms|microsoft|advanced)\s*excel\b|(?-i:\bExcel\b)(?!\s+(?:in|at|with|as|beyond)\b)",
        "Excel",
        "product_and_analysis",
    ),
    (r"\bdata\s*warehouse\b|\bdwh\b", "Data Warehouse", "data_and_ai"),
    (r"\betl\b|\belt\b", "ETL", "data_and_ai"),
    (r"\bdbt\b", "dbt", "data_and_ai"),
    (r"\bsnowflake\b", "Snowflake", "data_and_ai"),
    (r"\bbigquery\b", "BigQuery", "data_and_ai"),
    (r"\bdatabricks\b", "Databricks", "data_and_ai"),
    (r"\bclickhouse\b", "ClickHouse", "data_and_ai"),

    # Databases & Caching
    (r"\bpostgresql\b|\bpostgres\b", "PostgreSQL", "tech_engineering"),
    (r"\bmysql\b", "MySQL", "tech_engineering"),
    (r"\bmongodb\b|\bmongo\b", "MongoDB", "tech_engineering"),
    (r"\bredis\b", "Redis", "tech_engineering"),
    (r"\belasticsearch\b", "Elasticsearch", "tech_engineering"),

    # Cloud, DevOps & Infrastructure
    (r"\bdocker\b", "Docker", "tech_engineering"),
    (r"\bkubernetes\b|\bk8s\b", "Kubernetes", "tech_engineering"),
    (r"\baws\b|\bamazon\s*web\s*services\b", "AWS", "tech_engineering"),
    (r"\bgcp\b|\bgoogle\s*cloud\b", "GCP", "tech_engineering"),
    (r"\bazure\b", "Azure", "tech_engineering"),
    (r"\bterraform\b", "Terraform", "tech_engineering"),
    (r"\bci[/-]cd\b", "CI/CD", "tech_engineering"),
    (r"\blinux\b", "Linux", "general"),
    (r"\bgit\b", "Git", "general"),
    (r"\bkafka\b", "Apache Kafka", "tech_engineering"),
    (r"\brabbitmq\b", "RabbitMQ", "tech_engineering"),

    # Data Engineering, AI & Machine Learning
    (r"\bpytorch\b", "PyTorch", "data_and_ai"),
    (r"\btensorflow\b", "TensorFlow", "data_and_ai"),
    (r"\bscikit[/-]learn\b", "Scikit-Learn", "data_and_ai"),
    (r"\bpandas\b", "Pandas", "data_and_ai"),
    (r"\bnumpy\b", "NumPy", "data_and_ai"),
    (
        r"\bapache\s+spark\b|\bpyspark\b|\bspark\s+(?:sql|streaming)\b"
        r"|(?-i:\bSpark\b)(?!\s+(?:innovation|curiosity|interest|creativity|ideas?|change|growth)\b)",
        "Apache Spark",
        "data_and_ai",
    ),
    (r"\bairflow\b", "Apache Airflow", "data_and_ai"),
    (r"\bllm\b|\blarge\s+language\s+models?\b", "LLM", "data_and_ai"),
    (r"\blangchain\b", "LangChain", "data_and_ai"),
    (r"\blanggraph\b", "LangGraph", "data_and_ai"),
    (
        r"\brag\b(?!\s+(?:status|report|rating|indicator|tracker)\b)|\bretrieval[- ]augmented\b",
        "RAG",
        "data_and_ai",
    ),
    (r"\bnlp\b|\bnatural\s+language\b", "NLP", "data_and_ai"),
    (r"\bcomputer\s*vision\b|\bopencv\b", "Computer Vision", "data_and_ai"),

    # QA, Testing & Architecture Practices
    (r"\bplaywright\b", "Playwright", "tech_engineering"),
    (r"\bcypress\b", "Cypress", "tech_engineering"),
    (r"\bselenium\b", "Selenium", "tech_engineering"),
    (r"\bpostman\b", "Postman", "tech_engineering"),
    (r"\bmicroservices\b", "Microservices", "tech_engineering"),
    (r"\bsystem\s*design\b", "System Design", "tech_engineering"),
    (r"\bclean\s*architecture\b", "Clean Architecture", "tech_engineering"),
    (r"\bunit\s*test(?:ing)?\b|\btdd\b", "Testing / TDD", "tech_engineering"),
]

# Backward-compatible pattern -> canonical skill name mapping
SKILLS_DICTIONARY: Dict[str, str] = {pattern: name for pattern, name, _ in _SKILL_SPECS}

_COMPILED_SKILL_SPECS: List[Tuple[re.Pattern[str], str, str]] = [
    (re.compile(pattern, re.IGNORECASE), name, category)
    for pattern, name, category in _SKILL_SPECS
]

COMPILED_SKILLS: List[Tuple[re.Pattern[str], str]] = [
    (regex, name) for regex, name, _ in _COMPILED_SKILL_SPECS
]

_STREAM_CATEGORY_PRIORITY: Dict[str, Dict[str, int]] = {
    "data_and_ai": {
        "data_and_ai": 0,
        "core": 1,
        "tech_engineering": 2,
        "product_and_analysis": 3,
        "general": 4,
    },
    "product_and_analysis": {
        "product_and_analysis": 0,
        "core": 1,
        "data_and_ai": 2,
        "tech_engineering": 3,
        "general": 4,
    },
    "tech_engineering": {
        "tech_engineering": 0,
        "core": 0,
        "data_and_ai": 1,
        "product_and_analysis": 2,
        "general": 3,
    },
}


def extract_skills_rule_based(
    text: str,
    max_skills: int = 12,
    stream_key: Optional[str] = None,
) -> List[str]:
    """Grep and extract matched technical skills from text using regex patterns.

    When `stream_key` is provided (e.g. 'data_and_ai', 'product_and_analysis', 'tech_engineering'),
    skills aligned with that stream are prioritized ahead of generic skills like HTML/CSS, Git, and Linux.
    """
    if not text:
        return []

    cleaned = clean_job_text(text)
    priority_map = _STREAM_CATEGORY_PRIORITY.get(stream_key or "")

    matched: List[Tuple[int, str]] = []
    seen = set()
    for regex, skill_name, category in _COMPILED_SKILL_SPECS:
        if skill_name in seen:
            continue
        if regex.search(cleaned):
            seen.add(skill_name)
            if priority_map is None:
                matched.append((0, skill_name))
                if len(matched) >= max_skills:
                    break
            else:
                matched.append((priority_map.get(category, 99), skill_name))

    if priority_map is not None:
        matched.sort(key=lambda item: item[0])

    return [skill_name for _, skill_name in matched[:max_skills]]


_REQ_HEADING_NAMES = (
    r"(?:(?:minimum|basic|required|key|job|role|preferred)\s+)?qualifications?"
    r"|(?:(?:minimum|basic|required|key|job|role|technical)\s+)?requirements?"
    r"|required\s+experience"
    r"|skills?\s*(?:&|and)\s*(?:qualifications?|experience|requirements?)"
    r"|experience\s*(?:&|and)\s*(?:qualifications?|skills?|requirements?)"
    r"|what\s+you(?:'ll|\s+will)?\s+(?:bring|need)"
    r"|what\s+we(?:'re|\s+are)\s+looking\s+for"
    r"|who\s+you\s+are"
    r"|your\s+(?:profile|background|qualifications?|skills?)"
    r"|ideal\s+candidate"
    r"|kualifikasi(?:\s+(?:umum|khusus|pekerjaan|pengalaman))?"
    r"|persyaratan(?:\s+(?:umum|khusus|kerja|pekerjaan|pengalaman))?"
    r"|syarat(?:\s+(?:umum|khusus|kerja|pengalaman))?"
    r"|kriteria(?:\s+(?:kandidat|pelamar))?"
)

_END_HEADING_NAMES = (
    r"about\s+(?:us|the\s+company|our\s+company)"
    r"|benefits?(?:\s*(?:&|and)\s*perks?)?"
    r"|perks?(?:\s*(?:&|and)\s*benefits?)?"
    r"|compensation\s*(?:&|and)\s*benefits?"
    r"|what\s+we\s+offer"
    r"|why\s+(?:join\s+us|work\s+with\s+us|us)"
    r"|what\s+you(?:'ll|\s+will)?\s+get"
    r"|equal\s+(?:employment\s+)?opportunity"
    r"|our\s+culture|company\s+culture"
    r"|how\s+to\s+apply"
    r"|tentang\s+(?:kami|perusahaan)"
    r"|keuntungan|fasilitas|cara\s+melamar"
)

_REQ_SECTION_START_RE = re.compile(
    rf"(?:(?:^|\n)[ \t#*_•\-]*(?:{_REQ_HEADING_NAMES})(?:[ \t*_]*[:：])?[ \t*_]*(?=\n|$)"
    rf"|(?:^|[\n.;|])[ \t#*_•\-]*(?:{_REQ_HEADING_NAMES})[ \t*_]*[:：])",
    re.IGNORECASE,
)

_REQ_SECTION_END_RE = re.compile(
    rf"(?:\n[ \t#*_•\-]*(?:{_END_HEADING_NAMES})(?:[ \t*_]*[:：])?[ \t*_]*(?=\n|$)"
    rf"|[\n.;|][ \t#*_•\-]*(?:{_END_HEADING_NAMES})[ \t*_]*[:：])",
    re.IGNORECASE,
)


def _extract_requirements_section(cleaned: str) -> Optional[str]:
    """Locate the qualification/requirements section of a job description, stopping before
    any trailing 'Benefits' / 'About Us' / 'What We Offer' section if present.
    """
    if not cleaned:
        return None
    start_match = _REQ_SECTION_START_RE.search(cleaned)
    if not start_match:
        return None
    end_match = _REQ_SECTION_END_RE.search(cleaned, pos=start_match.end())
    end_idx = end_match.start() if end_match else len(cleaned)
    section = cleaned[start_match.start():end_idx].strip()
    return section or None


def _extract_yoe_from_text(text: str, *, in_requirements: bool) -> Optional[str]:
    """Run YoE extraction regexes on a cleaned text segment."""
    # Pattern 1: Range (e.g. 0-2 years, 3 - 5 yrs, 2 to 4 years, 1-3 tahun, 2 s/d 4 tahun)
    for m in re.finditer(
        r"\b([0-9]|1[0-9]|20)\s*(?:-|to|sampai|hingga|s/?d|s\.d\.)\s*([0-9]|1[0-9]|20)\+?\s*(?:years?|yrs?|thn|tahun)\b",
        text,
        re.IGNORECASE,
    ):
        low, high = int(m.group(1)), int(m.group(2))
        if low <= high:
            return f"{low}-{high} tahun"

    # Pattern 2a: Explicit minimum / at least notation (unambiguous anywhere)
    m = re.search(
        r"\b(?:at\s+least|minimum|min\.?|minimal|sekurang-kurangnya)\s*(?:of\s*)?([1-9]|1[0-9]|20)\+?\s*(?:years?|yrs?|thn|tahun)\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return f"Min. {m.group(1)} tahun"

    # Pattern 2b: "over / more than / lebih dari" requires experience context outside requirements
    # to avoid matching company-age prose like "About Us: With over 15 years in the industry..."
    m = re.search(
        r"\b(?:lebih\s+dari|more\s+than|over)\s+([1-9]|1[0-9]|20)\+?\s*(?:years?|yrs?|thn|tahun)"
        r"(?:'s|'|\s+of|\s+in)?\s+(?:working\s+|hands-on\s+|professional\s+|relevant\s+|proven\s+|related\s+)?"
        r"(?:experience|experiences|pengalaman|working|hands-on|relevant|proven|software|engineering|development|data|product|analytics|in\s+a\s+similar)\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return f"Min. {m.group(1)} tahun"

    if in_requirements:
        m = re.search(
            r"\b(?:lebih\s+dari|more\s+than|over)\s+([1-9]|1[0-9]|20)\+?\s*(?:years?|yrs?|thn|tahun)\b",
            text,
            re.IGNORECASE,
        )
        if m:
            return f"Min. {m.group(1)} tahun"

    # Pattern 3: Plus notation (e.g. 5+ years, 3+ yrs, 2+ tahun, 4 + years, 3+ thn)
    m = re.search(
        r"\b([1-9]|1[0-9]|20)\s*\+\s*(?:years?|yrs?|thn|tahun)\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return f"{m.group(1)}+ tahun"

    # Pattern 4: General "X years of experience" / "X years in [field]" / "X tahun pengalaman"
    m = re.search(
        r"\b([1-9]|1[0-9]|20)\s*(?:years?|yrs?|thn|tahun)(?:'s|'|\s+of|\s+in)?\s*"
        r"(?:working\s+|hands-on\s+|professional\s+|relevant\s+|proven\s+|related\s+|industry\s+)?"
        r"(?:experience|experiences|pengalaman|software|engineering|development)\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return f"Min. {m.group(1)} tahun"

    # Pattern 4b: Indonesian "pengalaman [kerja] X tahun"
    m = re.search(
        r"\b(?:memiliki\s+|punya\s+)?(?:pengalaman|pengalaman kerja|berpengalaman)\s*(?:selama\s+|minimal\s+|min\.?\s*)?([1-9]|1[0-9]|20)\s*(?:tahun|thn)\b",
        text,
        re.IGNORECASE,
    )
    if m:
        return f"Min. {m.group(1)} tahun"

    # Pattern 5: Fresh Graduate indicator
    if re.search(
        r"\b(?:fresh\s*graduates?|freshgrad|lulusan\s*baru|entry\s*level|entry-level|tanpa\s*pengalaman|no\s*experience\s*required)\b",
        text,
        re.IGNORECASE,
    ):
        return "Fresh Graduate (0-1 tahun)"

    # Internship is decided from title / job_level / job_type in extract_job_insights: a description
    # that merely mentions an "internship program" says nothing about this role.

    # Pattern 7: Qualitative experience indicator in requirements (no specific years stated)
    if re.search(
        r"(?:required\s+experience|kualifikasi\s+pengalaman|persyaratan\s+pengalaman|syarat\s+pengalaman)\s*:?[\s\S]{0,120}\b(?:prior\s+experience|previous\s+experience|proven\s+experience|hands-on\s+experience|berpengalaman|pengalaman\s+kerja)\b",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"\b(?:prior\s+experience|previous\s+experience|proven\s+experience\s+as|berpengalaman\s+di\s+bidang|memiliki\s+pengalaman\s+kerja\s+di\s+bidang)\b",
        text,
        re.IGNORECASE,
    ):
        return "Berpengalaman"

    return None


def extract_yoe_rule_based(text: str, experience_range: Optional[str] = None) -> Optional[str]:
    """Extract required Years of Experience (YoE) using regex patterns and JobPost schema."""
    # 1. Parse from structured experience_range schema if present (e.g. Naukri or job boards)
    if experience_range and str(experience_range).strip():
        exp_str = clean_job_text(str(experience_range)).strip()
        m_range = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", exp_str, re.IGNORECASE)
        if m_range and int(m_range.group(1)) <= int(m_range.group(2)):
            return f"{m_range.group(1)}-{m_range.group(2)} tahun"
        m_min = re.search(r"(\d+)\+?", exp_str)
        if m_min:
            return f"Min. {m_min.group(1)} tahun"

    if not text:
        return None

    cleaned = clean_job_text(text)

    # 2. Prefer the qualifications/requirements section to avoid false matches in "About Us"
    req_section = _extract_requirements_section(cleaned)
    if req_section:
        yoe = _extract_yoe_from_text(req_section, in_requirements=True)
        if yoe:
            return yoe

    # 3. Fallback to full cleaned text when no requirements section exists or it states no YoE
    return _extract_yoe_from_text(cleaned, in_requirements=False)


INTERN_TITLE_RE = re.compile(r"\b(?:intern|internship|magang|praktik\s*kerja\s*lapangan|pkl)\b", re.IGNORECASE)
_JUNIOR_TITLE_RE = re.compile(r"\b(?:junior|jr|entry[\s-]level|fresh\s*grad(?:uate)?s?)\b", re.IGNORECASE)
_LEAD_TITLE_RE = re.compile(
    r"\b(?:lead|principal|staff\s+(?:software\s+)?engineer|head|architect|director|vp|vice\s+president)\b",
    re.IGNORECASE,
)
_SENIOR_TITLE_RE = re.compile(r"\b(?:senior|sr|expert)\b", re.IGNORECASE)
_ASSOCIATE_TITLE_RE = re.compile(r"\bassociate\b", re.IGNORECASE)
_MID_TITLE_RE = re.compile(r"\b(?:mid|mid-level|intermediate)\b", re.IGNORECASE)


def _seniority_from_yoe(yoe: str) -> Optional[tuple[str, str]]:
    """Map a normalized YoE string (e.g. 'Min. 5 tahun', '0-2 tahun', '5-8 tahun', '3+ tahun') to a seniority level."""
    yoe_lower = yoe.lower()
    if "fresh graduate" in yoe_lower or "intern" in yoe_lower:
        return "Fresh Graduate / Entry", "entry_level"

    nums = [int(n) for n in re.findall(r"\d+", yoe_lower)]
    if not nums:
        return None

    if len(nums) >= 2:
        low, high = nums[0], nums[1]
        if low == 0 and high <= 1:
            return "Fresh Graduate / Entry", "entry_level"
        if low <= 1 and high <= 3:
            return "Junior / Associate", "associate"
        if low >= 8:
            return "Lead / Principal", "lead"
        if low >= 5 or (low >= 4 and high >= 7):
            return "Senior", "senior"
        return None

    if "+" in yoe_lower or "min." in yoe_lower:
        if nums[0] >= 8:
            return "Lead / Principal", "lead"
        if nums[0] >= 5:
            return "Senior", "senior"
    return None


def extract_seniority_rule_based(
    title: str,
    text: str = "",
    job_level: Optional[str] = None,
    yoe: Optional[str] = None,
    job_type: Optional[str] = None,
) -> tuple[str, str]:
    """Determine seniority level and normalized level_code prioritizing job title, followed by explicit
    LinkedIn job_level, job_type, description keywords, inferred YoE, and finally ambiguous 'mid-senior' metadata.
    All keyword checks are whole-word.
    Returns: (display_name, level_code)
    """
    title = title or ""
    cleaned_text = clean_job_text(text)
    full_str = clean_job_text(f"{title} {text}").lower()
    req_section = _extract_requirements_section(cleaned_text)
    req_or_full = req_section.lower() if req_section else full_str
    norm_job_level = (job_level or "").strip().lower()

    # 1. Title check (most explicit & authoritative). Explicit junior markers beat role nouns like "Architect".
    if INTERN_TITLE_RE.search(title):
        return "Internship", "internship"
    if _JUNIOR_TITLE_RE.search(title):
        return "Junior / Associate", "associate"
    if _LEAD_TITLE_RE.search(title):
        return "Lead / Principal", "lead"
    if _SENIOR_TITLE_RE.search(title):
        return "Senior", "senior"
    if _ASSOCIATE_TITLE_RE.search(title):
        return "Junior / Associate", "associate"
    if _MID_TITLE_RE.search(title):
        return "Mid-Level", "mid_senior"

    # 2. Explicit non-ambiguous LinkedIn job_level metadata (defer 'mid-senior' until after description/YoE)
    if norm_job_level and norm_job_level != "not applicable":
        if "intern" in norm_job_level:
            return "Internship", "internship"
        if "entry" in norm_job_level:
            return "Entry Level", "entry_level"
        if "associate" in norm_job_level:
            return "Junior / Associate", "associate"
        if "director" in norm_job_level or "executive" in norm_job_level:
            return "Director / Lead", "lead"

    # 3. Structured job_type (e.g. jobspy 'internship')
    if "intern" in (job_type or "").lower():
        return "Internship", "internship"

    # 4. Description keywords (prioritize entry/junior to avoid false exclusion; check 8+ before 5+)
    if re.search(r"\b(?:fresh\s+grad(?:uate)?s?|lulusan\s+baru|entry[\s-]level|tanpa\s+pengalaman)\b", full_str):
        return "Fresh Graduate / Entry", "entry_level"
    if re.search(r"\bjunior\s+(?:developer|engineer|analyst|position|role)\b", full_str):
        return "Junior / Associate", "associate"
    if re.search(
        r"\b(?:minimum\s+(?:[89]|1[0-9]|20)\s*(?:years?|yrs?|tahun|thn)|(?:[89]|1[0-9]|20)\+\s*(?:years?|yrs?|tahun|thn))\b",
        req_or_full,
    ):
        return "Lead / Principal", "lead"
    if re.search(
        r"\b(?:senior\s+(?:level|position|role|developer|engineer|analyst)|minimum\s+[5-7]\s*(?:years?|yrs?|tahun|thn)|[5-7]\+\s*(?:years?|yrs?|tahun|thn))\b",
        req_or_full,
    ):
        return "Senior", "senior"

    # 5. Inference from YoE if available
    if yoe:
        inferred = _seniority_from_yoe(yoe)
        if inferred:
            return inferred

    # 6. Ambiguous LinkedIn "Mid-Senior level" fallback (only when description & YoE did not refine it)
    if "mid-senior" in norm_job_level or "mid_senior" in norm_job_level:
        return "Mid-Senior Level", "mid_senior"

    # 7. Generic fallback
    return "Mid-Level / General", "mid_senior"


def extract_with_ai(
    title: str,
    company: str,
    description: str,
    api_url: str,
    api_key: Optional[str] = None,
    timeout: float = 8.0,
) -> Optional[JobInsights]:
    """Call external AI extraction endpoint (VPS microservice/LLM API)."""
    if not api_url or not api_url.strip():
        return None

    headers = {"Content-Type": "application/json"}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    payload = {
        "title": title,
        "company": company,
        "description": description[:4000] if description else "",
    }

    try:
        response = _AI_SESSION.post(api_url.strip(), json=payload, headers=headers, timeout=timeout)
        if response.status_code == 200:
            data = response.json()
            if not isinstance(data, dict):
                logger.warning("AI endpoint mengembalikan payload non-dict (%s).", type(data).__name__)
                return None

            skills = data.get("skills", [])
            if isinstance(skills, str):
                skills = [s.strip() for s in skills.split(",") if s.strip()]

            seniority_display = data.get("seniority", "Not Specified")
            # Map seniority to level_code (check mid-senior before senior)
            sen_lower = str(seniority_display).lower()
            if "intern" in sen_lower:
                lvl_code = "internship"
            elif "entry" in sen_lower or "fresh" in sen_lower:
                lvl_code = "entry_level"
            elif "junior" in sen_lower or "associate" in sen_lower:
                lvl_code = "associate"
            elif "mid-senior" in sen_lower or "mid_senior" in sen_lower or "mid senior" in sen_lower:
                lvl_code = "mid_senior"
            elif "lead" in sen_lower or "principal" in sen_lower or "director" in sen_lower:
                lvl_code = "lead"
            elif "senior" in sen_lower:
                lvl_code = "senior"
            else:
                lvl_code = "mid_senior"

            return JobInsights(
                skills=skills[:8] if isinstance(skills, list) else [],
                yoe=data.get("yoe"),
                seniority=seniority_display,
                level_code=lvl_code,
                summary=data.get("summary"),
                source="ai",
            )
        else:
            logger.warning("AI endpoint mengembalikan HTTP %d: %s", response.status_code, response.text[:200])
    except Exception as exc:
        logger.info("AI service tidak merespon (%s). Menggunakan rule-based extractor lokal.", exc)

    return None


def extract_job_insights(
    job: Dict[str, Any],
    ai_api_url: Optional[str] = None,
    ai_api_key: Optional[str] = None,
    stream_key: Optional[str] = None,
) -> JobInsights:
    """Extract job insights using AI service if available, otherwise rule-based extractor."""
    title = str(job.get("title") or "")
    company = str(job.get("company") or "")
    description = str(job.get("description") or "")
    job_level = job.get("job_level")
    experience_range = job.get("experience_range")
    job_type = job.get("job_type")
    raw_skills = job.get("skills")
    effective_stream_key = stream_key or job.get("stream_key")
    combined_text = f"{title}\n{description}"

    # Try AI endpoint if configured
    if ai_api_url:
        ai_insights = extract_with_ai(
            title=title,
            company=company,
            description=description,
            api_url=ai_api_url,
            api_key=ai_api_key,
        )
        if ai_insights:
            # If AI didn't catch skills, augment with rule-based
            if not ai_insights.skills:
                ai_insights.skills = extract_skills_rule_based(combined_text, stream_key=effective_stream_key)
            if not ai_insights.yoe:
                ai_insights.yoe = extract_yoe_rule_based(combined_text, experience_range=experience_range)
            if not ai_insights.seniority or ai_insights.seniority == "Not Specified":
                ai_insights.seniority, ai_insights.level_code = extract_seniority_rule_based(
                    title=title,
                    text=combined_text,
                    job_level=job_level,
                    yoe=ai_insights.yoe,
                    job_type=job_type,
                )
            return ai_insights

    # Local Rule-Based Extraction
    skills = extract_skills_rule_based(combined_text, stream_key=effective_stream_key)
    # Merge pre-parsed skills from schema (e.g. Naukri or direct data)
    if raw_skills:
        if isinstance(raw_skills, str):
            extra_skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
        elif isinstance(raw_skills, list):
            extra_skills = [str(s).strip() for s in raw_skills if str(s).strip()]
        else:
            extra_skills = []
        for s in extra_skills:
            if s not in skills and len(skills) < 12:
                skills.append(s)

    yoe = extract_yoe_rule_based(combined_text, experience_range=experience_range)
    # If still None, check title, job_type or job_level for internship/entry indicators
    if not yoe:
        norm_lvl = str(job_level or "").lower().strip()
        norm_type = str(job_type or "").lower().strip()
        if INTERN_TITLE_RE.search(title) or "intern" in norm_lvl or "intern" in norm_type:
            yoe = "Internship / Mahasiswa"
        elif "entry" in norm_lvl:
            yoe = "Entry Level (0-1 tahun)"

    seniority, level_code = extract_seniority_rule_based(
        title=title,
        text=combined_text,
        job_level=job_level,
        yoe=yoe,
        job_type=job_type,
    )

    return JobInsights(
        skills=skills,
        yoe=yoe,
        seniority=seniority,
        level_code=level_code,
        summary=None,
        source="rule-based",
    )
