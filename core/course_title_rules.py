"""Conservative guards for public degree names, shared by crawler and repair."""
import re
from html import unescape
from unicodedata import normalize

_ICON = re.compile(
    r'(?:keyboard_(?:double_)?arrow_(?:up|down|left|right)|expand_(?:more|less)|'
    r'arrow_(?:drop_(?:up|down)|forward(?:_ios)?|back(?:_ios)?)|chevron_(?:left|right)|'
    r'open_in_new|add_circle_outline|remove_circle_outline|unfold_more|unfold_less|'
    r'check_circle|calendar_month)\b|새창열림',
    re.I,
)
_QUESTION = re.compile(
    r"^(?:(?:faqs?|q)\s*[:.\-]\s*)?(?:(?:am|can|could|should|will|must|do|would) i\b|"
    r"(?:how|why|where|when|what|which|who)\s+(?:much|long|can|do|does|is|isn't|are|will|to|should|study|choose|the)\b|"
    r"(?:is|are|does)\s+(?:(?:a|an|the|this|my|your)\s+)?(?:mba|msc|bsc|master|bachelor|course|degree|program)\b|"
    r"what's\s+the\s+difference\b)",
    re.I,
)
_HUB = re.compile(
    r"(?:mba|master of business administration(?: \(mba\))?)\s+"
    r"(?:mentoring program(?:me)?|speciali[sz]ations|faqs?|frequently asked questions|"
    r"entry requirements|tuition fees|how to apply|information sessions?|launchpad)"
    r"(?:\s*[-–—]\s*\d+\s*years?)?(?:\s+add)?",
    re.I,
)
_NON_PROGRAM_TITLE_RE = re.compile(
    r"(?:"
    r"^apply\s+for\s+"
    r"|^find\s+out\s+more$"
    r"|^find\s+your\b"
    r"|^explore\s+(?:bdes\b|the\s+.+\bpathways\b)"
    r"|^start\s+(?:studying|in)\b"
    r"|^book\s+our\b"
    r"|^join\s+us\s+for\b"
    r"|^read\s+their\s+story\b"
    r"|^view\s+program\b"
    r"|^learn\s+more\b"
    r"|^services?\s+for\s+students\b"
    r"|^library\s*\((?:undergraduate|graduate)\s+major\)$"
    r"|^housing\s*\((?:undergraduate|graduate)\s+major\)$"
    r"|^counseling\s*&\s*mentoring\b"
    r"|^alumni\s*\((?:undergraduate|graduate)\s+major\)$"
    r"|^departments?\s*\((?:undergraduate|graduate)\s+major\)$"
    r"|^certificate\s+request(?:\s*\(non-degree\s+program\))?"
    r"|^master['’]s\s+events?(?:\s+page)?\.?$"
    r"|^(?:department|faculty)\s+of\s+.+\s+taught\s+postgraduate\s+courses"
    r"|^bachelor\s+degrees\s*\(undergraduate\s+programs\)\s*\|"
    r"|^course\s+descriptions\s+are\s+currently\s+unavailable\b"
    r"|^degree\s+in\s+[a-z\s]+$"
    r"|^formal\s+online$"
    r"|^(?:undergraduate|graduate)$"
    r"|^(?:academic|m\.?eng\.?\s+course)\s+calendar\b"
    r"|^master['’]s\s+thesis$"
    r"|^mit\s+(?:engaged\s+faculty|professor\s+on|joins\s+asia)"
    r"|^my\s+mba\s*\+"
    r"|^master\s+of\s+central\s+banking\s+program\s+untuk\b"
    r"|ranked\s+number\s+1\s+in\s+australia\s+by\s+qs"
    r"|\bopen\s+(?:day|evening)\b"
    r"|\balumni$"
    r"|^certhe\b"
    r"|^lebuhraya\s+tun\s+razak\b"
    r"|\b(?:scholarships?|bursaries)\s*\((?:undergraduate|graduate)\)"
    r"|메인\s*콘텐츠로\s*건너뛰기"
    r"|^학과\(전공\)\s*\("
    r"|모집요강|특별전형|합격자|면접고사|등록금\s*납부|자체평가보고서|학비\s*및\s*생활비"
    r"|행정실|관련규정|학사일정|학사운영\s*내규|학사종합안내|학사공지|학사행정|학사안내|학사제도|학사정보$"
    r"|문의\s*전화|교수소개|홈페이지|학부활동|교육과제전|집단상담|선배멘토제|교원자격무시험"
    r"|정부초청장학|외국인\s*(?:유학생\s*)?모집학과|유학생지원프로그램|외국인\s*입학|학부\s*입학|대학원\s*입학"
    r"|^(?:대학·대학원|대학원|전문대학원)$"
    r"|동물병원|단과대학\s*소개|우리\s*학부\(과\)를\s*소개|총장직속학부|역대\s*대학원장"
    r"|학업생활소개|특수대학원\s*안내|수상\s*-\s*학부생"
    r")",
    re.I,
)
_NON_PROGRAM_URL_RE = re.compile(
    r"/(?:start-your-application|our-people/students-and-alumni|student-stories|"
    r"students/(?:library|counseling|housing)|faculty-and-staff/|capsule-stories/|"
    r"records/certificate_request|academics/calendar|bbs/|news-old/|events$|masters-events$)",
    re.I,
)
_SAFE_WRAPPER_RE = re.compile(
    r"^(?:find\s+out\s+more(?:\s+about\s+the)?|more\s+info\s+about)\s+",
    re.I,
)


def without_icons(title):
    cleaned = _ICON.sub(' ', unescape(title or ''))
    cleaned = cleaned.replace('↗', ' ').replace('→', ' ')
    return ' '.join(cleaned.split())


def clean_program_title(title):
    """Strip safe Material icons and UI wrapper chrome without altering questions/FAQs."""
    value = without_icons(title).strip(' -|:•')
    if not value or non_program_reason(value):
        return value
    m_parens = re.match(r'^find\s+out\s+more\s*\((.+)\)$', value, re.I)
    if m_parens:
        value = m_parens.group(1).strip()
    else:
        value = _SAFE_WRAPPER_RE.sub('', value).strip(' -|:•')
    value = re.sub(
        r'\s*\|\s*UniSC\s*\|\s*University\s+of\s+the\s+Sunshine\s+Coast.*$',
        '',
        value,
        flags=re.I,
    ).strip(' -|:•')
    return ' '.join(value.split())


def non_program_reason(title, source_url=''):
    value = normalize('NFKC', without_icons(title)).replace('’', "'").strip(' -|:•')
    if not value:
        return 'Empty or icon-only label'
    if _QUESTION.match(value) or (
        value.endswith('?')
        and re.match(
            r'^(is|how|why|what|can|does|do|where|who|which|will|are|when|should|am)\b',
            value,
            re.I,
        )
    ):
        return 'FAQ question'
    if _HUB.fullmatch(value):
        return 'MBA support or programme group label'
    if re.search(r'\b(?:FAQs?|frequently asked questions)\b', value, re.I):
        return 'FAQ heading'
    if _NON_PROGRAM_TITLE_RE.search(value):
        return 'Non-program navigation, admin, CTA, or promotional label'
    if source_url and _NON_PROGRAM_URL_RE.search(source_url):
        return 'Non-program official source URL'
    return ''
