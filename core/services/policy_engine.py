"""
Phase 5 University Admission Policy Discovery, Evidence-Based Inheritance,
Bangladesh Qualification Engine, Teaching Language Verification & Zero-Course Audit.

Rules:
- Never fabricate GPA conversions, teaching languages, or admission criteria.
- Every stored or inherited policy retains exact official_source_url, scope,
  academic year, qualification applicability, source document, exceptions, and verification date.
- Respects FieldSyncPolicy (POLICY_LOCKED) and UniversityAdmissionPolicy.is_locked.
"""

from datetime import date
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urljoin, urlparse

from django.db.models import Q
from django.utils import timezone

from core.course_discovery import (
    _build_robot_parser,
    _is_blocked_or_captcha,
    _normalize_url,
    _same_domain,
    default_http_fetcher,
    extract_course_from_html,
    resolve_field_policy,
    strip_scraped_boilerplate,
)
from core.models import (
    Course,
    Country,
    CrawlQueueTask,
    EnglishRequirement,
    MoiPolicy,
    POLICY_LOCKED,
    University,
    UniversityAdmissionPolicy,
)
from core.services.ai_extractor import (
    AiAssistedExtractor,
    verify_teaching_language_from_text,
)


SCOPE_PRECEDENCE = {
    UniversityAdmissionPolicy.SCOPE_COURSE: 0,
    UniversityAdmissionPolicy.SCOPE_DEPARTMENT: 1,
    UniversityAdmissionPolicy.SCOPE_FACULTY: 2,
    UniversityAdmissionPolicy.SCOPE_CAMPUS: 3,
    UniversityAdmissionPolicy.SCOPE_DEGREE: 4,
    UniversityAdmissionPolicy.SCOPE_UNIVERSITY: 5,
}

BD_PAGE_KEYWORDS = (
    'bangladesh',
    'country-specific',
    'country specific',
    'south asia',
    'south-asia',
    'your country',
    'by country',
    'country-requirements',
    'qualifications-from',
    'recognised-qualifications',
    'international-high-school-requirements',
    'international-entry',
    'entry-requirements',
)
ENG_PAGE_KEYWORDS = (
    'english-language',
    'english-requirements',
    'english_language',
    'language-requirement',
    'language-proficiency',
    'ielts',
    'english proficiency',
)
TUITION_PAGE_KEYWORDS = (
    'tuition',
    'international-fees',
    'course-fees',
    'fee-schedule',
    'fees-and-funding',
    'fees-funding',
    'tuition-and-fees',
    'tuition-fees',
    'student-fees',
)

ANGLOPHONE_CHARTER_COUNTRIES = {'Australia', 'United Kingdom', 'New Zealand'}


def _parse_decimal_safe(raw_val, min_val=None, max_val=None):
    try:
        dec = Decimal(str(raw_val).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    if min_val is not None and dec < Decimal(str(min_val)):
        return None
    if max_val is not None and dec > Decimal(str(max_val)):
        return None
    return dec


def _extract_academic_year(text):
    m = re.search(r'\b(202[4-9](?:\s*[-/]\s*(?:20)?2[5-9])?)\b', text or '')
    return m.group(1).replace(' ', '') if m else ''


def _extract_text_from_html(html):
    """Strip scripts, styles, nav, header, footer, and HTML tags safely."""
    if not html:
        return ''
    cleaned = re.sub(r'<(?:script|style|noscript|svg|nav|header|footer)[^>]*>[\s\S]*?</(?:script|style|noscript|svg|nav|header|footer)>', ' ', html, flags=re.I)
    cleaned = re.sub(r'<br\s*/?>|</(?:p|div|li|tr|h[1-6]|td|th|section)>', '\n', cleaned, flags=re.I)
    cleaned = re.sub(r'<[^>]+>', ' ', cleaned)
    lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in cleaned.splitlines()]
    return '\n'.join(ln for ln in lines if ln)


def _extract_links_from_html(html, base_url):
    links = []
    if not html:
        return links
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        href = (m.group(1) or '').strip().split('#', 1)[0]
        txt = re.sub(r'<[^>]+>', ' ', m.group(2) or '')
        txt = re.sub(r'\s+', ' ', txt).strip()
        if not href or href.lower().startswith(('mailto:', 'tel:', 'javascript:', '#')):
            continue
        abs_url = _normalize_url(urljoin(base_url, href))
        if abs_url:
            links.append({'url': abs_url, 'text': txt})
    return links


def extract_bangladesh_policies_from_text(text, source_url=''):
    """
    Extract verified Bangladesh UG (HSC) and PG (3-year / 4-year Bachelor) policies.
    Returns list of dicts ready to upsert into UniversityAdmissionPolicy.
    Never treats Foundation/Diploma values as Bangladeshi HSC GPA.
    """
    if not text or not re.search(r'\bbangladesh|hsc|higher secondary certificate|alim\b', text, re.I):
        return []

    year = _extract_academic_year(text)
    policies = []

    # Reject non-admission noise contexts
    lines = [
        strip_scraped_boilerplate(ln)
        for ln in text.splitlines()
        if len(ln.strip()) >= 15
    ]
    bd_lines = [
        ln for ln in lines
        if re.search(r'bangladesh|hsc|higher secondary|alim|bachelor|honours|cgpa|gpa|master|foundation|pre-master', ln, re.I)
        and not re.search(r'discontinue programmes|cookie policy|copyright notice|all rights reserved', ln, re.I)
    ]
    joined_bd = '\n'.join(bd_lines) if bd_lines else text[:4000]

    # 1. Undergraduate / HSC policy
    ug_slice_m = re.search(
        r'(?:undergraduate|bachelor(?:\'?s)?|hsc|higher secondary certificate)[\s\S]{0,1600}?(?=(?:postgraduate|master(?:\'?s)?\s+(?:courses|degrees|programmes|entry))|\Z)',
        joined_bd,
        re.I,
    )
    ug_chunk = ug_slice_m.group(0) if ug_slice_m else joined_bd
    hsc_hits = []
    for m in re.finditer(
        r'(?:HSC|Higher Secondary Certificate|Alim)[\s\S]{0,180}?(?:GPA\s*(?:of\s*)?)?([1-5](?:\.[0-9]{1,2})?)\s*(?:/\s*5(?:\.00?)?|out of\s*5(?:\.00?)?)',
        ug_chunk,
        re.I,
    ):
        ctx = m.group(0)
        if re.search(r'foundation\s+cgpa|diploma\s+only|atar|stpm', ctx, re.I) and not re.search(r'\bhsc\b|higher secondary|bangladesh', ctx, re.I):
            continue
        val = _parse_decimal_safe(m.group(1), '1.00', '5.00')
        if val is not None:
            hsc_hits.append((val, ctx.strip()))

    hsc_pct_m = re.search(
        r'(?:HSC|Higher Secondary Certificate)[\s\S]{0,160}?\b([4-9][0-9])\s*%',
        ug_chunk,
        re.I,
    )
    pathway_ug = ''
    if re.search(r'foundation\s+(?:programme|program|year|pathway)|international\s+year\s+one', ug_chunk, re.I):
        pathway_ug = 'Foundation / International Year One pathway option listed for HSC applicants.'

    if hsc_hits or hsc_pct_m or (re.search(r'\bhsc\b|higher secondary certificate', ug_chunk, re.I) and pathway_ug):
        best_hsc_val, best_hsc_ctx = hsc_hits[0] if hsc_hits else (
            None,
            hsc_pct_m.group(0).strip() if hsc_pct_m else 'Bangladesh HSC applicants require Foundation / pathway entry.',
        )
        policies.append({
            'policy_scope': UniversityAdmissionPolicy.SCOPE_DEGREE,
            'policy_type': UniversityAdmissionPolicy.TYPE_BANGLADESH,
            'degree_level': Course.DEGREE_BACHELORS,
            'applicant_country': 'Bangladesh',
            'effective_academic_year': year,
            'min_hsc_gpa': best_hsc_val,
            'min_gpa_cgpa': _parse_decimal_safe(hsc_pct_m.group(1), '35', '100') if (not best_hsc_val and hsc_pct_m) else None,
            'grading_scale': '5.00 (Bangladesh HSC)' if best_hsc_val else ('% (Bangladesh HSC)' if hsc_pct_m else ''),
            'accepted_qualification': (
                'Bangladesh HSC + Foundation / Pathway Programme'
                if (pathway_ug and not best_hsc_val)
                else 'Bangladesh HSC (Higher Secondary Certificate) / Alim'
            ),
            'pathway_option': pathway_ug,
            'official_source_url': source_url[:500],
            'supporting_text': re.sub(r'\s+', ' ', best_hsc_ctx)[:500],
        })

    # 2. Postgraduate / Bangladeshi Bachelor CGPA + 3-yr vs 4-yr distinction
    pg_slice_m = re.search(
        r'(?:postgraduate|master(?:\'?s)?\s+(?:courses|degrees|programmes|entry)|four[\s-]year\s+bachelor|4[\s-]year\s+bachelor|three[\s-]year\s+bachelor|3[\s-]year\s+bachelor)[\s\S]{0,1800}',
        joined_bd,
        re.I,
    )
    pg_chunk = pg_slice_m.group(0) if pg_slice_m else joined_bd
    three_yr_policy = 'unspecified'
    if re.search(r'(?:3[\s-]*year|three[\s-]*year)\s+bachelor[^.\n]{0,140}?(?:\+\s*(?:a\s+)?master|plus\s+(?:a\s+)?master|with\s+(?:a\s+)?master)', pg_chunk, re.I):
        three_yr_policy = 'accepted_with_masters'
    elif re.search(r'(?:3[\s-]*year|three[\s-]*year)\s+bachelor[^.\n]{0,140}?(?:pre[\s-]*master|qualifying|pathway|graduate diploma)', pg_chunk, re.I):
        three_yr_policy = 'pathway_required'
    elif re.search(r'(?:3[\s-]*year|three[\s-]*year)\s+bachelor[^.\n]{0,120}?(?:not\s+(?:accepted|eligible|sufficient)|cannot\s+be\s+accepted)', pg_chunk, re.I):
        three_yr_policy = 'not_accepted'
    elif re.search(r'(?:3[\s-]*year|three[\s-]*year)\s+bachelor[^.\n]{0,100}?(?:accepted|eligible|considered)', pg_chunk, re.I):
        three_yr_policy = 'accepted'

    four_yr_policy = 'accepted' if re.search(r'(?:4[\s-]*year|four[\s-]*year)\s+(?:bachelor|honours|degree)', pg_chunk, re.I) else 'unspecified'

    bachelor_cgpa = None
    bachelor_ctx = ''
    for m in re.finditer(
        r'(?:bachelor(?:\'?s)?|honours|undergraduate\s+degree|postgraduate|master(?:\'?s)?|cgpa|gpa)[\s\S]{0,220}?(?:cgpa|gpa)?\s*(?:of\s*)?([2-3]\.[0-9]{1,2}|4\.00?)\s*(?:/\s*4(?:\.00?)?|out of\s*4(?:\.00?)?)',
        pg_chunk,
        re.I,
    ):
        val = _parse_decimal_safe(m.group(1), '2.00', '4.00')
        if val is not None:
            bachelor_cgpa = val
            bachelor_ctx = re.sub(r'\s+', ' ', m.group(0)).strip()
            break
    if bachelor_cgpa is None:
        m_pct_pg = re.search(
            r'(?:4[\s-]*year|four[\s-]*year|bangladesh[\s\S]{0,80})?\s*(?:bachelor|honours|postgraduate)[\s\S]{0,160}?\b([5-8][0-9])\s*%',
            pg_chunk,
            re.I,
        )
        bachelor_ctx = re.sub(r'\s+', ' ', m_pct_pg.group(0)).strip() if m_pct_pg else ''
        pg_pct_val = _parse_decimal_safe(m_pct_pg.group(1), '40', '100') if m_pct_pg else None
    else:
        pg_pct_val = None

    pathway_pg = ''
    if re.search(r'pre[\s-]*master|graduate\s+(?:certificate|diploma)|qualifying\s+year', pg_chunk, re.I):
        pathway_pg = 'Pre-Master / Graduate Diploma pathway listed when direct Honours CGPA is not met.'

    if bachelor_cgpa is not None or pg_pct_val is not None or three_yr_policy != 'unspecified' or four_yr_policy != 'unspecified':
        if not bachelor_ctx:
            b_line = next((ln for ln in bd_lines if re.search(r'bachelor|honours|master|cgpa|gpa', ln, re.I)), '')
            bachelor_ctx = b_line or pg_chunk[:350]
        policies.append({
            'policy_scope': UniversityAdmissionPolicy.SCOPE_DEGREE,
            'policy_type': UniversityAdmissionPolicy.TYPE_BANGLADESH,
            'degree_level': Course.DEGREE_MASTERS,
            'applicant_country': 'Bangladesh',
            'effective_academic_year': year,
            'min_bachelor_cgpa': bachelor_cgpa,
            'min_gpa_cgpa': pg_pct_val if bachelor_cgpa is None else None,
            'grading_scale': '4.00 (Bangladesh Bachelor CGPA)' if bachelor_cgpa else ('% (Bangladesh Bachelor)' if pg_pct_val else ''),
            'accepted_qualification': "4-Year Bachelor's (Honours) Degree" + ('; 3-Year Bachelor + Master' if three_yr_policy == 'accepted_with_masters' else ''),
            'bd_three_year_bachelor_policy': three_yr_policy,
            'bd_four_year_bachelor_policy': four_yr_policy,
            'pathway_option': pathway_pg,
            'official_source_url': source_url[:500],
            'supporting_text': bachelor_ctx[:500],
        })

    return policies


def extract_english_policies_from_text(text, source_url=''):
    """
    Extract degree-scoped English proficiency & exemption policies from official pages.
    Returns list of dicts matching UniversityAdmissionPolicy.
    """
    if not text:
        return []
    year = _extract_academic_year(text)
    results = []

    # Check UG / PG sections separately only when URL is compatible (never leak UG page scores into PG)
    url_low = (source_url or '').lower()
    url_is_ug_only = any(w in url_low for w in ('undergraduate', 'bachelor')) and not any(w in url_low for w in ('postgraduate', 'masters', 'master'))
    url_is_pg_only = any(w in url_low for w in ('postgraduate', 'masters', '/graduate')) and not any(w in url_low for w in ('undergraduate', 'bachelor'))

    sections = []
    if not url_is_pg_only:
        ug_match = re.search(r'(?:undergraduate|bachelor)[\s\S]{0,1600}', text, re.I)
        if ug_match:
            sections.append((Course.DEGREE_BACHELORS, UniversityAdmissionPolicy.SCOPE_DEGREE, ug_match.group(0)))
    if not url_is_ug_only:
        pg_match = re.search(r'(?:postgraduate|master(?:\'?s)?|graduate\s+admission)[\s\S]{0,1600}', text, re.I)
        if pg_match:
            sections.append((Course.DEGREE_MASTERS, UniversityAdmissionPolicy.SCOPE_DEGREE, pg_match.group(0)))
    if not sections:
        sections.append((
            Course.DEGREE_BACHELORS if url_is_ug_only else (Course.DEGREE_MASTERS if url_is_pg_only else UniversityAdmissionPolicy.DEGREE_ALL),
            UniversityAdmissionPolicy.SCOPE_DEGREE if (url_is_ug_only or url_is_pg_only) else UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
            text,
        ))

    seen_degrees = set()
    for deg, scope, chunk in sections:
        if deg in seen_degrees:
            continue
        parsed = AiAssistedExtractor.extract_structured_fields(chunk, source_url=source_url, degree_level=deg if deg != 'all' else '')
        eng_list = parsed.get('english') or []
        eng = {}
        for item in eng_list:
            t_up = (item.get('test_type') or '').upper()
            if t_up == 'IELTS' and item.get('minimum_overall_score') is not None:
                eng['min_ielts_overall'] = item['minimum_overall_score']
                if item.get('band_min') is not None:
                    eng['min_ielts_listening'] = eng['min_ielts_reading'] = eng['min_ielts_writing'] = eng['min_ielts_speaking'] = item['band_min']
                if item.get('supporting_text') and not eng.get('supporting_text'):
                    eng['supporting_text'] = item['supporting_text']
            elif t_up == 'PTE' and item.get('minimum_overall_score') is not None:
                eng['min_pte_overall'] = int(item['minimum_overall_score'])
                if item.get('supporting_text') and not eng.get('supporting_text'):
                    eng['supporting_text'] = item['supporting_text']
        moi = parsed.get('moi') or {}

        # Extract IELTS overall + "no band less than X" (enforce realistic IELTS range 4.0-9.0)
        ielts_ov = eng.get('min_ielts_overall')
        if ielts_ov is not None and (ielts_ov < Decimal('4.0') or ielts_ov > Decimal('9.0')):
            ielts_ov = None
        l_band = eng.get('min_ielts_listening')
        r_band = eng.get('min_ielts_reading')
        w_band = eng.get('min_ielts_writing')
        s_band = eng.get('min_ielts_speaking')
        m_min_all = re.search(
            r'ielts[^\n.]{0,120}?(?:no\s+(?:band|component|sub[\s-]*score)\s+(?:less|lower)\s+than|minimum\s+of|at\s+least)\s*([4-8]\.(?:0|5)|[4-8])\s*(?:in\s+(?:each|all|every))?',
            chunk,
            re.I,
        )
        if ielts_ov is not None and m_min_all and not any(v is not None for v in (l_band, r_band, w_band, s_band)):
            b_dec = _parse_decimal_safe(m_min_all.group(1), '4.0', '9.0')
            if b_dec is not None and b_dec <= ielts_ov:
                l_band = r_band = w_band = s_band = b_dec

        pte_ov = eng.get('min_pte_overall')
        if pte_ov is not None and (pte_ov < 30 or pte_ov > 90):
            pte_ov = None
        if pte_ov is None:
            m_pte = re.search(r'pte(?:\s+academic)?[^\n.]{0,80}?\b([3-8][0-9]|90)\b', chunk, re.I)
            if m_pte:
                pte_ov = int(m_pte.group(1))
        pte_notes = ''
        m_pte_band = re.search(r'pte[^\n.]{0,100}?(?:with\s+(?:no\s+band|at\s+least|minimum)\s+[0-9]{2}[^\n.]{0,50})', chunk, re.I)
        if m_pte_band:
            pte_notes = m_pte_band.group(0).strip()[:240]

        toefl = eng.get('toefl_requirement') or ''
        duolingo = eng.get('duolingo_requirement') or ''
        topik = eng.get('topik_requirement') or ''

        exemptions = ''
        ex_m = re.search(
            r'([^\n.]*(?:exemption|waiver|medium of instruction|taught (?:entirely|wholly) in english)[^\n.]*\.)',
            chunk,
            re.I,
        )
        if ex_m:
            exemptions = strip_scraped_boilerplate(ex_m.group(1))[:450]

        moi_policy = moi.get('policy') or ''
        if ielts_ov is None and pte_ov is None and not toefl and not duolingo and not topik and not exemptions and moi_policy in ('', Course.MOI_UNAVAILABLE, MoiPolicy.STATE_NOT_PUBLISHED):
            continue

        seen_degrees.add(deg)
        supporting = eng.get('supporting_text') or moi.get('conditions') or exemptions or ''
        if not supporting and ielts_ov is not None:
            m_ctx = re.search(r'[^\n.]{0,80}ielts[^\n.]{0,140}', chunk, re.I)
            supporting = m_ctx.group(0).strip() if m_ctx else ''

        results.append({
            'policy_scope': scope,
            'policy_type': UniversityAdmissionPolicy.TYPE_ENGLISH,
            'degree_level': deg,
            'applicant_country': 'International',
            'effective_academic_year': year,
            'min_ielts_overall': ielts_ov,
            'min_ielts_listening': l_band,
            'min_ielts_reading': r_band,
            'min_ielts_writing': w_band,
            'min_ielts_speaking': s_band,
            'min_pte_overall': pte_ov,
            'min_pte_band_notes': pte_notes,
            'toefl_requirement': toefl[:120],
            'duolingo_requirement': duolingo[:120],
            'topik_requirement': topik[:120],
            'english_exemptions': exemptions,
            'moi_policy': moi_policy if moi_policy not in (Course.MOI_UNAVAILABLE, MoiPolicy.STATE_NOT_PUBLISHED) else '',
            'official_source_url': source_url[:500],
            'supporting_text': supporting[:500],
        })

    return results


def extract_teaching_language_policy_from_text(text, source_url='', country_name=''):
    """
    Extract verified teaching-language policy ONLY from explicit official source evidence.
    Never infers teaching language purely from webpage display language.
    """
    if not text:
        return None
    label, evidence = verify_teaching_language_from_text(text)
    if label in (Course.TEACHING_LANG_UNKNOWN, ''):
        m_inst = re.search(
            r'([^\n.]*(?:(?:all|most)?\s*(?:our\s+)?(?:undergraduate|postgraduate|degree|taught)?\s*(?:courses|programmes|programs)\s+(?:are|will\s+be)\s+(?:taught|delivered|conducted|assessed|examined)(?:\s+and\s+(?:assessed|examined))?\s+(?:solely|entirely|exclusively|primarily)?\s*in\s+english|(?:primary\s+)?(?:language|medium)\s+of\s+(?:instruction|tuition|delivery|study)\s*(?:at\s+(?:the\s+)?[a-z\s]{2,40})?\s*(?:is|:)\s*english|english[\s-]+medium\s+instruction|teaching\s+language\s*[:\-]\s*english|100%\s+english[\s-]+taught)[^\n.]*)',
            text,
            re.I,
        )
        if m_inst:
            label = Course.TEACHING_LANG_ENGLISH
            evidence = strip_scraped_boilerplate(m_inst.group(1))[:450]
    if label in (Course.TEACHING_LANG_UNKNOWN, ''):
        return None
    return {
        'policy_scope': UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
        'policy_type': UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
        'degree_level': UniversityAdmissionPolicy.DEGREE_ALL,
        'applicant_country': 'International',
        'effective_academic_year': _extract_academic_year(text),
        'teaching_language': label,
        'official_source_url': source_url[:500],
        'supporting_text': (evidence or '')[:500],
    }


def _detect_snippet_currency(snippet, default_currency=''):
    low = (snippet or '').lower()
    if any(k in low for k in ('krw', '₩', 'won', '원')):
        return 'KRW'
    if re.search(r'\b(?:cad|c\$)\b', low):
        return 'CAD'
    if re.search(r'\b(?:usd|us\$)\b', low):
        return 'USD'
    if re.search(r'\b(?:aud|a\$)\b', low):
        return 'AUD'
    if re.search(r'\b(?:nzd|nz\$)\b', low):
        return 'NZD'
    if re.search(r'\b(?:gbp|£)\b', low) or '£' in snippet:
        return 'GBP'
    if re.search(r'\b(?:myr|rm)\b', low):
        return 'MYR'
    if '$' in snippet and default_currency == 'KRW':
        return 'USD'
    return (default_currency or '').strip()[:10]


def extract_tuition_policies_from_text(text, source_url='', default_currency=''):
    """
    Extract official international fee schedule rows separated cleanly into annual,
    semester, per-credit, and total fees without dividing or guessing.
    """
    if not text or not source_url:
        return []
    year = _extract_academic_year(text)
    policies = []
    seen_degrees = set()
    for deg, kw_re in (
        (Course.DEGREE_BACHELORS, r'undergraduate|bachelor|freshman'),
        (Course.DEGREE_MASTERS, r'postgraduate|master(?:\'?s)?|graduate\s+(?:school|taught|tuition|fees)'),
        (UniversityAdmissionPolicy.DEGREE_ALL, r'international\s+(?:student\s+)?tuition|estimated\s+cost|tuition\s+and\s+fees|tuition\s+fee'),
    ):
        for m in re.finditer(rf'(?:{kw_re})[\s\S]{{0,1400}}', text, re.I):
            snippet = m.group(0)
            tuition = (
                AiAssistedExtractor.extract_structured_fields(
                    snippet,
                    source_url=source_url,
                    degree_level='' if deg == UniversityAdmissionPolicy.DEGREE_ALL else deg,
                ).get('tuition')
                or {}
            )
            curr = _detect_snippet_currency(snippet, default_currency=tuition.get('currency') or default_currency)
            ann = tuition.get('annual_fee')
            tot = tuition.get('total_program_fee')
            sem = tuition.get('semester_fee')
            fee_period_label = tuition.get('fee_type') or ''

            # Fallback regex for Korean KRW/won semester or USD/CAD/AUD/NZD/MYR HTML table schedules
            if ann is None and tot is None and sem is None and curr:
                is_per_credit = bool(re.search(r'per\s+credit|credit\s+hour', snippet, re.I)) and not re.search(
                    r'(?:per\s+year|annual|per\s+semester|tuition\s+per\s+semester|krw\s*/\s*per\s*semester)', snippet, re.I
                )
                if curr == 'KRW':
                    m_krw = re.search(
                        r'(?:KRW|₩|won)\s*([0-9]{1,2},[0-9]{3},[0-9]{3})|([0-9]{1,2},[0-9]{3},[0-9]{3})\s*(?:KRW|won|원)',
                        snippet,
                        re.I,
                    )
                    if not m_krw and re.search(r'krw\s*/\s*per\s*semester|krw|₩|won|원', snippet, re.I):
                        m_krw = re.search(r'\b([1-9],[0-9]{3},[0-9]{3})\b', snippet)
                    if m_krw:
                        val = _parse_decimal_safe((m_krw.group(1) or m_krw.group(2)).replace(',', ''), '1000000', '25000000')
                        if val is not None:
                            if re.search(r'per\s+year|annual|2\s*semesters', snippet, re.I):
                                ann = val
                                fee_period_label = 'annual'
                            else:
                                sem = val
                                fee_period_label = 'per semester'
                elif not is_per_credit and curr in ('USD', 'CAD', 'AUD', 'NZD', 'GBP', 'MYR'):
                    m_amt = re.search(
                        r'(?:CAD|C\$|USD|US\$|AUD|A\$|NZD|NZ\$|GBP|£|MYR|RM|\$)\s*([1-9][0-9]{0,2},[0-9]{3}(?:\.[0-9]{2})?|[3-9][0-9]{3,4}(?:\.[0-9]{2})?)',
                        snippet,
                        re.I,
                    )
                    if m_amt:
                        lo = '1500' if curr in ('USD', 'CAD', 'AUD', 'NZD', 'GBP') else '5000'
                        hi = '120000' if curr in ('USD', 'CAD', 'AUD', 'NZD', 'GBP') else '250000'
                        val = _parse_decimal_safe(m_amt.group(1).replace(',', ''), lo, hi)
                        if val is not None:
                            if re.search(r'per\s+semester|tuition\s+per\s+semester|\bsemester\b', snippet, re.I):
                                sem = val
                                fee_period_label = 'per semester'
                            elif re.search(r'total\s+(?:program|programme|course)\s+fee', snippet, re.I):
                                tot = val
                                fee_period_label = 'total program'
                            elif re.search(r'per\s+year|annual|full[- ]time|international\s+tuition|tuition\s+fee', snippet, re.I):
                                ann = val
                                fee_period_label = 'annual'

            if (ann is None and tot is None and sem is None) or not curr:
                continue
            if deg in seen_degrees:
                continue
            if policies and deg == UniversityAdmissionPolicy.DEGREE_ALL:
                continue
            seen_degrees.add(deg)
            policies.append({
                'policy_scope': UniversityAdmissionPolicy.SCOPE_UNIVERSITY if deg == UniversityAdmissionPolicy.DEGREE_ALL else UniversityAdmissionPolicy.SCOPE_DEGREE,
                'policy_type': UniversityAdmissionPolicy.TYPE_TUITION,
                'degree_level': deg,
                'applicant_country': 'International',
                'effective_academic_year': tuition.get('academic_year') or year,
                'tuition_annual_fee': ann,
                'tuition_semester_fee': sem,
                'tuition_total_fee': tot,
                'tuition_currency': curr,
                'fee_period': (fee_period_label or ('per semester' if sem else 'annual'))[:40],
                'official_source_url': source_url[:500],
                'supporting_text': (tuition.get('supporting_text') or re.sub(r'\s+', ' ', snippet[:320]))[:500],
            })
            break
    return policies


def _upsert_admission_policy(university, payload):
    """Create or update a non-locked UniversityAdmissionPolicy cleanly without duplicating rows."""
    lookup = {
        'university': university,
        'policy_scope': payload.get('policy_scope') or UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
        'policy_type': payload['policy_type'],
        'degree_level': payload.get('degree_level') or UniversityAdmissionPolicy.DEGREE_ALL,
        'applicant_country': payload.get('applicant_country') or 'International',
        'faculty_name': (payload.get('faculty_name') or '')[:255],
        'department_name': (payload.get('department_name') or '')[:255],
    }
    existing = UniversityAdmissionPolicy.objects.filter(**lookup).first()
    if existing and existing.is_locked:
        return existing, False

    defaults = {k: v for k, v in payload.items() if k not in lookup and v is not None and v != ''}
    defaults['verification_date'] = defaults.get('verification_date') or date.today()
    defaults['verification_status'] = defaults.get('verification_status') or 'VERIFIED'
    defaults['is_active'] = True

    if existing is None:
        obj = UniversityAdmissionPolicy.objects.create(**lookup, **defaults)
        return obj, True

    changed = False
    for k, v in defaults.items():
        if getattr(existing, k) != v:
            setattr(existing, k, v)
            changed = True
    if changed:
        existing.save()
    return existing, False


FOREIGN_OR_BILINGUAL_TITLE_RE = re.compile(
    r'\b(?:welsh|cymraeg|gaelic|maori|te\s+reo|modern\s+languages|french|german|spanish|italian|japanese|mandarin|chinese|korean|arabic|russian|portuguese|translation|interpreting)\b',
    re.I,
)


def _propagate_university_policies_to_course_records(university, policies):
    """
    Propagate verified university/degree teaching-language or official BD/English policy hub
    signals safely ONLY where fields are unlocked and currently unverified/Unknown.
    Does NOT overwrite course-specific verified values or locked fields.
    Respects applicable_exceptions for foreign-language/bilingual tracks.
    """
    updated_lang = 0
    sync_lang = None
    has_lang_exceptions = False
    for pol in policies:
        if (
            pol.policy_type == UniversityAdmissionPolicy.TYPE_TEACHING_LANG
            and pol.verification_status == 'VERIFIED'
            and pol.teaching_language
            and pol.teaching_language != Course.TEACHING_LANG_UNKNOWN
            and pol.official_source_url
        ):
            sync_lang = pol.teaching_language
            has_lang_exceptions = bool(pol.applicable_exceptions)
            break

    if sync_lang:
        candidates = list(
            university.courses.filter(
                is_active=True,
                is_approved=True,
                is_duplicate_merged=False,
                teaching_language__in=['', Course.TEACHING_LANG_UNKNOWN],
            )
        )
        to_update = []
        for c in candidates:
            if has_lang_exceptions and FOREIGN_OR_BILINGUAL_TITLE_RE.search(c.name or ''):
                continue
            if resolve_field_policy(c, 'teaching_language')[0] == POLICY_LOCKED:
                continue
            c.teaching_language = sync_lang
            to_update.append(c)
        if to_update:
            Course.objects.bulk_update(to_update, ['teaching_language'], batch_size=250)
            updated_lang = len(to_update)
    return updated_lang


def discover_and_sync_university_policies(university, fetcher=None, max_pages=10):
    """
    Discover & parse university admission, Bangladesh qualification, English proficiency,
    teaching language, and tuition fee schedule pages for one University.
    Respects robots.txt and field/policy locks.
    """
    fetcher = fetcher or default_http_fetcher
    base_url = (university.official_website or '').strip()
    if not base_url:
        return {'policies_created': 0, 'policies_updated': 0, 'pages_checked': 0, 'teaching_lang_updated': 0}

    robot_parser = _build_robot_parser(base_url, fetcher)
    visited = set()
    # Priority tuple: (priority_rank, url)
    # 0 = explicit bangladesh / sub-entry page, 1 = country index / international hub, 2 = english/tuition, 3 = main adm/catalog, 4 = rep course
    pq = []
    seen_enqueued = set()

    def _enqueue(raw_u, prio):
        nu = _normalize_url(raw_u)
        if nu and nu not in visited and nu not in seen_enqueued and _same_domain(nu, base_url):
            seen_enqueued.add(nu)
            pq.append((prio, len(pq), nu))

    _enqueue(university.bangladesh_requirements_url, 0)
    _enqueue(university.english_page_url, 2)
    _enqueue(university.tuition_page_url, 2)
    _enqueue(university.international_page_url, 1)
    _enqueue(university.admission_website, 1)
    _enqueue(university.official_website, 3)

    for deg_c in (Course.DEGREE_BACHELORS, Course.DEGREE_MASTERS):
        rep_url = (
            university.courses.filter(
                is_active=True,
                is_approved=True,
                is_duplicate_merged=False,
                degree_level=deg_c,
            )
            .exclude(official_source_url='')
            .values_list('official_source_url', flat=True)
            .first()
        )
        if rep_url:
            _enqueue(rep_url, 4)

    visited_pages_done = True
    pages_checked = 0
    created_count = 0
    updated_count = 0
    synced_policies = []
    uni_updates = []

    country_name = university.country.name if university.country_id else ''
    curr_map = {
        'Australia': 'AUD',
        'United Kingdom': 'GBP',
        'Canada': 'CAD',
        'New Zealand': 'NZD',
        'Malaysia': 'MYR',
        'South Korea': 'KRW',
    }
    currency_hint = curr_map.get(country_name, '')

    while pq and pages_checked < max_pages:
        pq.sort(key=lambda item: (item[0], item[1]))
        _prio, _seq, norm = pq.pop(0)
        if not norm or norm in visited:
            continue
        if robot_parser and not robot_parser.can_fetch('*', norm):
            continue
        visited.add(norm)
        res = fetcher(norm)
        if res.status == 404 and not norm.endswith('/') and '?' not in norm and not re.search(r'\.[a-z0-9]{2,5}$', norm, re.I):
            res_slash = fetcher(norm + '/')
            if res_slash.status == 200:
                res = res_slash
                norm = res_slash.url or (norm + '/')
        if res.status != 200 or _is_blocked_or_captcha(res):
            continue
        pages_checked += 1

        raw_body = res.body or ''
        is_pdf = '[PDF_TEXT_EXTRACTED]' in raw_body
        text = raw_body.replace('[PDF_TEXT_EXTRACTED]', '').strip() if is_pdf else _extract_text_from_html(raw_body)
        if not text or len(text) < 60:
            continue

        # Discover linked BD / country-index / English / tuition pages with strict priority ranking
        if not is_pdf:
            curr_low = norm.lower()
            curr_is_bd = 'bangladesh' in curr_low
            curr_is_country_idx = any(k in curr_low for k in ('country-specific', 'your-country', 'by-country', 'high-school-requirements-country'))
            for lk in _extract_links_from_html(raw_body, res.url or norm):
                lurl = lk['url']
                ltxt = lk['text'].lower()
                low_url = lurl.lower()
                if any(bad in low_url for bad in ('/news/', '/events/', '/blog/', 'sharer.php', 'twitter.com', 'facebook.com', 'linkedin.com')):
                    continue
                if 'bangladesh' in low_url or 'bangladesh' in ltxt:
                    _enqueue(lurl, 0)
                    if 'bangladesh' in low_url and (
                        not university.bangladesh_requirements_url
                        or ('entry' in low_url and 'entry' not in university.bangladesh_requirements_url.lower())
                    ):
                        university.bangladesh_requirements_url = lurl[:500]
                        uni_updates.append('bangladesh_requirements_url')
                elif curr_is_bd and any(k in low_url for k in ('entry', 'requirement', 'qualification', 'postgraduate', 'undergraduate')) and not any(skip in low_url for skip in ('/widening-participation', '/study-experience', '/courses', '/prospectus', '/offer-holders')):
                    _enqueue(lurl, 0)
                elif not curr_is_country_idx and any(k in low_url or k in ltxt for k in ('country-specific', 'country specific', 'your-country', 'by-country', 'international-high-school', 'recognised-qualifications', 'country-requirements')):
                    _enqueue(lurl, 1)
                elif any(k in low_url or k in ltxt for k in ENG_PAGE_KEYWORDS) and not any(
                    bad_eng in low_url for bad_eng in ('/subjects/english', '/program/english', 'english-professor', 'english-literature', 'creative-writing', 'magazine.')
                ):
                    _enqueue(lurl, 2)
                    if not university.english_page_url:
                        university.english_page_url = lurl[:500]
                        uni_updates.append('english_page_url')
                elif any(k in low_url or k in ltxt for k in TUITION_PAGE_KEYWORDS):
                    _enqueue(lurl, 3)
                    if not university.tuition_page_url:
                        university.tuition_page_url = lurl[:500]
                        uni_updates.append('tuition_page_url')
                elif not curr_is_country_idx and any(k in low_url or k in ltxt for k in ('entry-requirements', 'international-entry')):
                    _enqueue(lurl, 2)

        src_doc = f'Official PDF: {urlparse(norm).path.split("/")[-1]}' if is_pdf else 'Official University Webpage'

        # 1. Bangladesh policies
        for bd_pol in extract_bangladesh_policies_from_text(text, source_url=norm):
            bd_pol['source_document'] = src_doc
            obj, created = _upsert_admission_policy(university, bd_pol)
            synced_policies.append(obj)
            if created:
                created_count += 1
            else:
                updated_count += 1

        # 2. English proficiency & exemption policies
        for eng_pol in extract_english_policies_from_text(text, source_url=norm):
            eng_pol['source_document'] = src_doc
            obj, created = _upsert_admission_policy(university, eng_pol)
            synced_policies.append(obj)
            if created:
                created_count += 1
            else:
                updated_count += 1
            if eng_pol.get('moi_policy'):
                MoiPolicy.objects.update_or_create(
                    course=None,
                    university=university,
                    applicant_country='Bangladesh',
                    defaults={
                        'accepted': eng_pol['moi_policy'] in (Course.MOI_ACCEPTED, Course.MOI_CONDITIONAL),
                        'moi_status': (
                            MoiPolicy.STATE_EXPLICITLY_ACCEPTED if eng_pol['moi_policy'] == Course.MOI_ACCEPTED
                            else (MoiPolicy.STATE_ACCEPTED_CONDITIONAL if eng_pol['moi_policy'] == Course.MOI_CONDITIONAL else MoiPolicy.STATE_EXPLICITLY_NOT_ACCEPTED)
                        ),
                        'conditions': (eng_pol.get('english_exemptions') or eng_pol.get('supporting_text') or '')[:400],
                        'official_source_url': norm[:500],
                        'verification_status': 'VERIFIED',
                        'last_verified_at': timezone.now(),
                    },
                )

        # 3. Teaching language policy (only from explicit verified wording on page)
        lang_pol = extract_teaching_language_policy_from_text(text, source_url=norm, country_name=country_name)
        if lang_pol:
            lang_pol['source_document'] = src_doc
            obj, created = _upsert_admission_policy(university, lang_pol)
            synced_policies.append(obj)
            if created:
                created_count += 1
            else:
                updated_count += 1

        # 4. Tuition schedules (degree-scoped HTML/PDF tables)
        is_explicit_tuition = (
            (university.tuition_page_url and _normalize_url(university.tuition_page_url) == norm)
            or any(k in norm.lower() for k in TUITION_PAGE_KEYWORDS)
            or is_pdf
        )
        if is_explicit_tuition:
            for fee_pol in extract_tuition_policies_from_text(text, source_url=norm, default_currency=currency_hint):
                fee_pol['source_document'] = src_doc
                obj, created = _upsert_admission_policy(university, fee_pol)
                synced_policies.append(obj)
                if created:
                    created_count += 1
                else:
                    updated_count += 1

    if uni_updates:
        university.save(update_fields=sorted(set(uni_updates)))

    # 5. Country-level statutory degree charter fallback ONLY for verified AU/UK/NZ institutions with official English gate
    has_explicit_lang_pol = any(
        p.policy_type == UniversityAdmissionPolicy.TYPE_TEACHING_LANG for p in synced_policies
    )
    has_verified_eng_pol = (
        any(p.policy_type == UniversityAdmissionPolicy.TYPE_ENGLISH for p in synced_policies)
        or UniversityAdmissionPolicy.objects.filter(
            university=university, policy_type=UniversityAdmissionPolicy.TYPE_ENGLISH, is_active=True
        ).exists()
        or bool(university.english_page_url)
        or university.courses.filter(
            Q(min_ielts_overall__isnull=False) | Q(min_pte_overall__isnull=False),
            is_active=True,
            is_approved=True,
        ).exists()
    )
    if (
        not has_explicit_lang_pol
        and country_name in ANGLOPHONE_CHARTER_COUNTRIES
        and university.recognition_status == University.RECOGNITION_RECOGNIZED
        and (university.recognition_source_url or university.official_website)
        and has_verified_eng_pol
    ):
        # Strictly record country/recognition inference as INFERRED (never propagated or shown as verified English)
        charter_url = (
            university.english_page_url
            or university.recognition_source_url
            or university.admission_website
            or university.official_website
        )[:500]
        reg_label = university.recognition_source_name or f'{country_name} Higher Education Register'
        charter_pol, ch_created = _upsert_admission_policy(
            university,
            {
                'policy_scope': UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
                'policy_type': UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
                'degree_level': UniversityAdmissionPolicy.DEGREE_ALL,
                'applicant_country': 'International',
                'teaching_language': Course.TEACHING_LANG_ENGLISH,
                'verification_status': 'INFERRED',
                'rule_confidence': 'inferred',
                'source_document': f'{reg_label} + Institutional English Requirement [Inferred]',
                'official_source_url': charter_url,
                'applicable_exceptions': 'Inferred from statutory register and English entry requirement; unverified at course level.',
                'supporting_text': (
                    f'Inferred only (unverified): Recognized {country_name} university ({reg_label}) with English proficiency gate.'
                ),
            },
        )
        synced_policies.append(charter_pol)
        if ch_created:
            created_count += 1

    lang_propagated = _propagate_university_policies_to_course_records(university, synced_policies)
    return {
        'policies_created': created_count,
        'policies_updated': updated_count,
        'pages_checked': pages_checked,
        'teaching_lang_updated': lang_propagated,
    }


def _policy_matches_course(policy, course):
    """Return True only if documented policy scope legitimately applies to this course."""
    if not policy or not policy.is_active or policy.verification_status != 'VERIFIED':
        return False
    deg_ok = policy.degree_level in (UniversityAdmissionPolicy.DEGREE_ALL, '', course.degree_level)
    if not deg_ok:
        return False

    scope = policy.policy_scope
    if policy.policy_type == UniversityAdmissionPolicy.TYPE_TEACHING_LANG and policy.applicable_exceptions:
        if FOREIGN_OR_BILINGUAL_TITLE_RE.search(course.name or ''):
            return False
    if scope in (UniversityAdmissionPolicy.SCOPE_UNIVERSITY, UniversityAdmissionPolicy.SCOPE_DEGREE):
        return True
    if scope == UniversityAdmissionPolicy.SCOPE_CAMPUS:
        course_campus = (course.campus or '').lower()
        pol_campus = (policy.campus.name if policy.campus_id else '').lower()
        return bool(course_campus.strip() and pol_campus.strip() and (pol_campus in course_campus or course_campus in pol_campus))
    if scope in (UniversityAdmissionPolicy.SCOPE_FACULTY, UniversityAdmissionPolicy.SCOPE_DEPARTMENT):
        course_fac = (course.faculty_department or '').lower()
        pol_fac = (policy.faculty_name or policy.department_name or (policy.faculty.faculty_name if policy.faculty_id else '')).lower()
        return bool(pol_fac and course_fac and (pol_fac in course_fac or course_fac in pol_fac))
    return False


def _has_fee_amount(policy):
    return any(x is not None for x in (
        policy.tuition_annual_fee, policy.tuition_semester_fee, policy.tuition_total_fee,
    ))


def tuition_coverage_kind(course, policies):
    """Disjoint course-level counts. A credit rate is reported separately."""
    if any(x is not None for x in (
        course.tuition_fee, course.semester_tuition_fee, course.total_program_fee,
    )):
        return 'direct'
    if any(p.university_id == course.university_id and _has_fee_amount(p)
           and _policy_matches_course(p, course) for p in policies):
        return 'inherited'
    return 'missing'


def resolve_effective_course_policies(course, policies=None, pre_sorted=False):
    """
    Resolve effective inherited requirements for a Course following strict precedence:
      course-specific field > department/faculty policy > campus policy > degree policy > university policy.
    Combines independent verified criteria, never weakens a stricter verified rule,
    and retains exact provenance for every inherited criterion.
    """
    uni = getattr(course, 'university', None)
    if policies is None:
        policies = getattr(uni, 'prefetched_admission_policies', None) if uni else None
        if policies is None and getattr(course, 'university_id', None):
            policies = list(
                UniversityAdmissionPolicy.objects.filter(
                    university_id=course.university_id,
                    is_active=True,
                    verification_status='VERIFIED',
                )
            )
    policies = [p for p in (policies or ()) if _policy_matches_course(p, course)]
    if not pre_sorted:
        policies.sort(key=lambda p: (SCOPE_PRECEDENCE.get(p.policy_scope, 9), 0 if p.applicant_country == 'Bangladesh' else 1, -p.id))

    resolved = {
        'min_ssc_gpa': course.min_ssc_gpa,
        'min_hsc_gpa': course.min_hsc_gpa,
        'min_bachelor_cgpa': course.min_bachelor_cgpa,
        'min_gpa_cgpa': course.min_gpa_cgpa,
        'grading_scale': course.grading_scale or '',
        'bd_three_year_bachelor_policy': 'unspecified',
        'bd_four_year_bachelor_policy': 'unspecified',
        'pathway_option': '',
        'min_ielts_overall': course.min_ielts_overall,
        'min_ielts_listening': course.min_ielts_listening,
        'min_ielts_reading': course.min_ielts_reading,
        'min_ielts_writing': course.min_ielts_writing,
        'min_ielts_speaking': course.min_ielts_speaking,
        'min_pte_overall': course.min_pte_overall,
        'min_pte_band_notes': course.min_pte_band_notes or '',
        'toefl_requirement': getattr(course, 'toefl_requirement', '') or '',
        'duolingo_requirement': getattr(course, 'duolingo_requirement', '') or '',
        'topik_requirement': getattr(course, 'topik_requirement', '') or '',
        'english_exemptions': '',
        'teaching_language': course.teaching_language or Course.TEACHING_LANG_UNKNOWN,
        'teaching_language_status': (
            'direct_verified'
            if (course.teaching_language and course.teaching_language != Course.TEACHING_LANG_UNKNOWN and bool(getattr(course, 'course_overview', '')))
            else ('policy_verified' if (course.teaching_language and course.teaching_language != Course.TEACHING_LANG_UNKNOWN) else 'unknown')
        ),
        'teaching_language_source_url': course.official_source_url or '',
        'tuition_annual_fee': course.tuition_fee,
        'tuition_semester_fee': getattr(course, 'semester_tuition_fee', None),
        'tuition_total_fee': getattr(course, 'total_program_fee', None),
        'tuition_currency': course.currency or '',
        'tuition_source_url': getattr(course, 'tuition_source_url', '') or '',
        'academic_policy_source_scope': 'course' if (course.min_hsc_gpa or course.min_bachelor_cgpa or course.min_ssc_gpa) else '',
        'english_policy_source_scope': 'course' if (course.min_ielts_overall or course.min_pte_overall) else '',
        'provenance_items': [],
    }

    used_policy_ids = set()

    def _record_prov(pol, criterion_label):
        if pol.id not in used_policy_ids:
            used_policy_ids.add(pol.id)
            resolved['provenance_items'].append({
                'criterion': criterion_label,
                'policy_type': pol.policy_type,
                'policy_scope': pol.policy_scope,
                'degree_level': pol.degree_level,
                'applicant_country': pol.applicant_country,
                'effective_academic_year': pol.effective_academic_year,
                'applicable_qualification': pol.accepted_qualification,
                'applicable_exceptions': pol.applicable_exceptions,
                'source_document': pol.source_document,
                'official_source_url': pol.official_source_url,
                'verification_date': pol.verification_date.isoformat() if pol.verification_date else '',
                'supporting_text': pol.supporting_text[:280],
            })

    # Apply sorted policies without weakening stricter course/faculty rules
    for pol in policies:
        if pol.min_ssc_gpa is not None and (resolved['min_ssc_gpa'] is None or (pol.policy_scope in ('faculty', 'department') and pol.min_ssc_gpa > resolved['min_ssc_gpa'])):
            resolved['min_ssc_gpa'] = pol.min_ssc_gpa
            _record_prov(pol, 'SSC GPA')
        if pol.min_hsc_gpa is not None:
            if resolved['min_hsc_gpa'] is None:
                resolved['min_hsc_gpa'] = pol.min_hsc_gpa
                resolved['academic_policy_source_scope'] = resolved['academic_policy_source_scope'] or pol.policy_scope
                _record_prov(pol, 'Bangladesh HSC GPA')
            elif pol.policy_scope in ('faculty', 'department') and pol.min_hsc_gpa > resolved['min_hsc_gpa']:
                resolved['min_hsc_gpa'] = pol.min_hsc_gpa
                _record_prov(pol, 'Stricter Faculty HSC GPA')

        if pol.min_bachelor_cgpa is not None:
            if resolved['min_bachelor_cgpa'] is None:
                resolved['min_bachelor_cgpa'] = pol.min_bachelor_cgpa
                resolved['academic_policy_source_scope'] = resolved['academic_policy_source_scope'] or pol.policy_scope
                _record_prov(pol, "Bangladesh Bachelor's CGPA")
            elif pol.policy_scope in ('faculty', 'department') and pol.min_bachelor_cgpa > resolved['min_bachelor_cgpa']:
                resolved['min_bachelor_cgpa'] = pol.min_bachelor_cgpa
                _record_prov(pol, "Stricter Faculty Bachelor's CGPA")

        if pol.bd_three_year_bachelor_policy and pol.bd_three_year_bachelor_policy != 'unspecified' and resolved['bd_three_year_bachelor_policy'] == 'unspecified':
            resolved['bd_three_year_bachelor_policy'] = pol.bd_three_year_bachelor_policy
            _record_prov(pol, 'BD 3-Year Bachelor Policy')
        if pol.bd_four_year_bachelor_policy and pol.bd_four_year_bachelor_policy != 'unspecified' and resolved['bd_four_year_bachelor_policy'] == 'unspecified':
            resolved['bd_four_year_bachelor_policy'] = pol.bd_four_year_bachelor_policy
        if pol.pathway_option and not resolved['pathway_option']:
            resolved['pathway_option'] = pol.pathway_option
            _record_prov(pol, 'Pathway Option')

        if pol.min_ielts_overall is not None and resolved['min_ielts_overall'] is None:
            resolved['min_ielts_overall'] = pol.min_ielts_overall
            resolved['english_policy_source_scope'] = resolved['english_policy_source_scope'] or pol.policy_scope
            if not any(v is not None for v in (resolved['min_ielts_listening'], resolved['min_ielts_reading'], resolved['min_ielts_writing'], resolved['min_ielts_speaking'])):
                resolved['min_ielts_listening'] = pol.min_ielts_listening
                resolved['min_ielts_reading'] = pol.min_ielts_reading
                resolved['min_ielts_writing'] = pol.min_ielts_writing
                resolved['min_ielts_speaking'] = pol.min_ielts_speaking
            _record_prov(pol, 'IELTS Requirement')

        if pol.min_pte_overall is not None and resolved['min_pte_overall'] is None:
            resolved['min_pte_overall'] = pol.min_pte_overall
            resolved['min_pte_band_notes'] = resolved['min_pte_band_notes'] or pol.min_pte_band_notes
            resolved['english_policy_source_scope'] = resolved['english_policy_source_scope'] or pol.policy_scope
            _record_prov(pol, 'PTE Academic Requirement')

        if pol.english_exemptions and not resolved['english_exemptions']:
            resolved['english_exemptions'] = pol.english_exemptions
            _record_prov(pol, 'English Exemption Policy')

        if pol.teaching_language and pol.teaching_language != Course.TEACHING_LANG_UNKNOWN:
            if resolved['teaching_language'] in ('', Course.TEACHING_LANG_UNKNOWN):
                resolved['teaching_language'] = pol.teaching_language
                resolved['teaching_language_status'] = 'policy_verified'
                resolved['teaching_language_source_url'] = pol.official_source_url or resolved['teaching_language_source_url']
                _record_prov(pol, 'Teaching Language Policy')
            elif resolved['teaching_language_status'] != 'direct_verified':
                resolved['teaching_language_status'] = 'policy_verified'
                resolved['teaching_language_source_url'] = pol.official_source_url or resolved['teaching_language_source_url']
                _record_prov(pol, 'Teaching Language Policy')

        if resolved['tuition_annual_fee'] is None and resolved['tuition_semester_fee'] is None and resolved['tuition_total_fee'] is None:
            if _has_fee_amount(pol):
                resolved['tuition_annual_fee'] = pol.tuition_annual_fee
                resolved['tuition_semester_fee'] = pol.tuition_semester_fee
                resolved['tuition_total_fee'] = pol.tuition_total_fee
                resolved['tuition_currency'] = pol.tuition_currency or resolved['tuition_currency']
                resolved['tuition_source_url'] = pol.official_source_url or resolved['tuition_source_url']
                _record_prov(pol, 'Tuition Fee Schedule')

    if resolved['teaching_language'] in ('', Course.TEACHING_LANG_UNKNOWN):
        uni = getattr(course, 'university', None)
        if getattr(uni, 'has_inferred_lang_policy', False) and not FOREIGN_OR_BILINGUAL_TITLE_RE.search(course.name or ''):
            resolved['teaching_language_status'] = 'inferred_unverified'

    return resolved


def audit_zero_course_universities():
    """
    Classify every active university that currently has 0 approved active courses
    by technical root cause without modifying data.
    """
    zero_unis = (
        University.objects.filter(is_active=True, country__is_active=True)
        .exclude(courses__is_active=True, courses__is_approved=True, courses__is_duplicate_merged=False)
        .select_related('country')
        .distinct()
    )
    tasks_by_uni = {
        t.university_id: t
        for t in CrawlQueueTask.objects.filter(task_type=CrawlQueueTask.TYPE_CATALOGUE)
    }

    categories = {
        'missing_verified_domain': 0,
        'access_restriction_or_blocked': 0,
        'network_or_server_error': 0,
        'js_or_dynamic_search_catalogue': 0,
        'pdf_or_handbook_catalogue': 0,
        'incorrect_or_missing_catalogue_url': 0,
        'classification_or_non_degree_filter': 0,
        'no_eligible_programs_published': 0,
    }
    by_country = {}

    for u in zero_unis:
        c_name = u.country.name
        by_country.setdefault(c_name, {k: 0 for k in categories})
        t = tasks_by_uni.get(u.id)
        cat_url = (u.course_catalogue_url or '').lower()
        err = (t.last_error or '').lower() if t else ''

        if not (u.official_website or '').strip():
            bucket = 'missing_verified_domain'
        elif (t and t.status == CrawlQueueTask.STATUS_BLOCKED) or u.last_sync_status == 'blocked' or any(w in err for w in ('403', 'blocked', 'robots', 'captcha')):
            bucket = 'access_restriction_or_blocked'
        elif (t and t.status == CrawlQueueTask.STATUS_FAILED) or u.last_sync_status == 'failed' or any(w in err for w in ('500', '502', '503', 'timeout', 'ssl', 'dns', 'connection')):
            bucket = 'network_or_server_error'
        elif cat_url.endswith('.pdf'):
            bucket = 'pdf_or_handbook_catalogue'
        elif any(w in cat_url for w in ('search', 'finder', '?studylevel', 'filter', 'ajax', 'api')):
            bucket = 'js_or_dynamic_search_catalogue'
        elif not cat_url:
            bucket = 'incorrect_or_missing_catalogue_url'
        elif u.sync_runs.filter(skipped_count__gt=0, imported_drafts_count=0, auto_applied_count=0).exists():
            bucket = 'classification_or_non_degree_filter'
        else:
            bucket = 'no_eligible_programs_published'

        categories[bucket] += 1
        by_country[c_name][bucket] += 1

    return {
        'total_zero_course_universities': sum(categories.values()),
        'categories': categories,
        'by_country': by_country,
    }


def promote_and_clean_existing_uni_english_reqs():
    """
    Sanitize out-of-range EnglishRequirement records (e.g. IELTS < 4.0 or PTE < 30)
    and promote verified university-level (course=None) EnglishRequirement rows
    into clean UniversityAdmissionPolicy records.
    """
    removed = EnglishRequirement.objects.filter(
        test_type__icontains='IELTS', minimum_overall_score__lt=Decimal('4.0')
    ).delete()[0]
    removed += EnglishRequirement.objects.filter(
        test_type__icontains='PTE', minimum_overall_score__lt=Decimal('30.0')
    ).delete()[0]

    promoted = 0
    for row in EnglishRequirement.objects.filter(course__isnull=True, verification_status='VERIFIED').select_related('university'):
        u_url = (row.official_source_url or '').lower()
        deg = UniversityAdmissionPolicy.DEGREE_ALL
        if any(k in u_url for k in ('postgraduate', '/graduate', 'masters')):
            deg = Course.DEGREE_MASTERS
        elif any(k in u_url for k in ('undergraduate', 'bachelor')):
            deg = Course.DEGREE_BACHELORS
        payload = {
            'policy_scope': UniversityAdmissionPolicy.SCOPE_DEGREE if deg != UniversityAdmissionPolicy.DEGREE_ALL else UniversityAdmissionPolicy.SCOPE_UNIVERSITY,
            'policy_type': UniversityAdmissionPolicy.TYPE_ENGLISH,
            'degree_level': deg,
            'applicant_country': 'International',
            'effective_academic_year': row.academic_year or '',
            'source_document': 'Verified University English Policy',
            'official_source_url': row.official_source_url or getattr(row.university, 'english_page_url', '') or '',
            'supporting_text': row.supporting_text or row.other_requirements or '',
        }
        t_up = (row.test_type or '').upper()
        if 'IELTS' in t_up and row.minimum_overall_score is not None:
            payload['min_ielts_overall'] = row.minimum_overall_score
            payload['min_ielts_listening'] = row.listening_requirement
            payload['min_ielts_reading'] = row.reading_requirement
            payload['min_ielts_writing'] = row.writing_requirement
            payload['min_ielts_speaking'] = row.speaking_requirement
        elif 'PTE' in t_up and row.minimum_overall_score is not None:
            payload['min_pte_overall'] = int(row.minimum_overall_score)
            payload['min_pte_band_notes'] = row.other_requirements or ''
        else:
            continue
        if payload.get('official_source_url'):
            _, created = _upsert_admission_policy(row.university, payload)
            if created:
                promoted += 1
    return {'removed_invalid_english': removed, 'promoted_uni_policies': promoted}


def get_phase5_policy_metrics():
    """
    Aggregate Phase 5/6 policy, inheritance, teaching language, and match metrics.
    Guarantees 100% consistent totals across summary and country-wise queries,
    never counts inferred charter rows as verified, and separates direct vs inherited coverage cleanly.
    """
    from .course_deduplication import deduplicate_courses_in_memory

    active_courses_qs = Course.objects.filter(
        is_active=True, is_approved=True, is_duplicate_merged=False
    ).select_related('university__country')
    active_courses = list(active_courses_qs)
    total_courses = len(active_courses)
    unique_deduped_courses = len(deduplicate_courses_in_memory(active_courses))

    direct_acad_ids = set(
        active_courses_qs.filter(
            Q(min_ssc_gpa__isnull=False) | Q(min_hsc_gpa__isnull=False) | Q(min_bachelor_cgpa__isnull=False)
        ).values_list('id', flat=True)
    )
    direct_eng_ids = set(
        active_courses_qs.filter(
            Q(min_ielts_overall__isnull=False) | Q(min_pte_overall__isnull=False)
        ).values_list('id', flat=True)
    )

    verified_policies = UniversityAdmissionPolicy.objects.filter(is_active=True, verification_status='VERIFIED')
    inferred_lang_unis = set(
        UniversityAdmissionPolicy.objects.filter(
            is_active=True,
            policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG,
            verification_status='INFERRED',
        ).values_list('university_id', flat=True)
    )
    bd_pol_unis = set(
        verified_policies.filter(
            Q(policy_type=UniversityAdmissionPolicy.TYPE_BANGLADESH)
            | Q(applicant_country='Bangladesh')
            | Q(min_hsc_gpa__isnull=False)
            | Q(min_bachelor_cgpa__isnull=False)
        ).values_list('university_id', flat=True)
    )
    eng_pol_unis = set(
        verified_policies.filter(
            Q(min_ielts_overall__isnull=False) | Q(min_pte_overall__isnull=False)
        ).values_list('university_id', flat=True)
    )
    lang_pol_map = {}
    for pol in verified_policies.filter(policy_type=UniversityAdmissionPolicy.TYPE_TEACHING_LANG).exclude(
        teaching_language__in=['', Course.TEACHING_LANG_UNKNOWN]
    ):
        lang_pol_map.setdefault(pol.university_id, []).append(pol)

    fee_by_uni = {}
    for policy in verified_policies.select_related('campus', 'faculty'):
        if _has_fee_amount(policy):
            fee_by_uni.setdefault(policy.university_id, []).append(policy)

    inherited_acad_count = active_courses_qs.filter(university_id__in=bd_pol_unis).exclude(id__in=direct_acad_ids).count()
    inherited_eng_count = active_courses_qs.filter(university_id__in=eng_pol_unis).exclude(id__in=direct_eng_ids).count()

    # Disjoint exact teaching language categorization matching country-wise sums 100%
    lang_direct = 0
    lang_policy = 0
    lang_inferred = 0
    lang_unknown = 0
    lang_by_country = {}
    for c in active_courses:
        cn = c.university.country.name
        cb = lang_by_country.setdefault(
            cn,
            {'total': 0, 'direct_verified': 0, 'policy_verified': 0, 'inferred_unverified': 0, 'unknown': 0},
        )
        cb['total'] += 1
        c_lang = (c.teaching_language or '').strip()
        pols = [p for p in lang_pol_map.get(c.university_id, []) if _policy_matches_course(p, c)]
        if c_lang and c_lang != Course.TEACHING_LANG_UNKNOWN:
            # Verify whether covered by a verified uni policy vs direct course extraction
            if pols and not c.course_overview:
                lang_policy += 1
                cb['policy_verified'] += 1
            else:
                lang_direct += 1
                cb['direct_verified'] += 1
        elif pols:
            lang_policy += 1
            cb['policy_verified'] += 1
        elif c.university_id in inferred_lang_unis and not FOREIGN_OR_BILINGUAL_TITLE_RE.search(c.name or ''):
            lang_inferred += 1
            cb['inferred_unverified'] += 1
        else:
            lang_unknown += 1
            cb['unknown'] += 1

    teaching_lang_verified_total = lang_direct + lang_policy
    fee_kinds = [tuition_coverage_kind(c, fee_by_uni.get(c.university_id, ()))
                 for c in active_courses]
    direct_tuition_cnt = fee_kinds.count('direct')
    inherited_tuition_cnt = fee_kinds.count('inherited')

    course_uni_ids = set(c.university_id for c in active_courses)
    total_active_universities = University.objects.filter(is_active=True, country__is_active=True).count()
    zero_course_audit = audit_zero_course_universities()
    universities_without_courses = zero_course_audit['total_zero_course_universities']
    universities_with_courses = total_active_universities - universities_without_courses
    unis_missing_policies = len(course_uni_ids - (bd_pol_unis | eng_pol_unis))

    conflicting_policies = 0
    seen_sig = {}
    for pol in verified_policies:
        sig = (pol.university_id, pol.policy_scope, pol.policy_type, pol.degree_level, pol.applicant_country, pol.faculty_name)
        val_sig = (pol.min_hsc_gpa, pol.min_bachelor_cgpa, pol.min_ielts_overall, pol.min_pte_overall, pol.teaching_language)
        if sig in seen_sig and seen_sig[sig] != val_sig:
            conflicting_policies += 1
        else:
            seen_sig[sig] = val_sig

    return {
        'total_active_universities': total_active_universities,
        'universities_with_courses': universities_with_courses,
        'universities_without_courses': universities_without_courses,
        'total_courses': total_courses,
        'unique_deduped_courses': unique_deduped_courses,
        'total_policies': verified_policies.count(),
        'inferred_policies_count': len(inferred_lang_unis),
        'direct_academic_requirements': len(direct_acad_ids),
        'inherited_academic_requirements': inherited_acad_count,
        'direct_english_requirements': len(direct_eng_ids),
        'inherited_english_requirements': inherited_eng_count,
        'bangladesh_policy_universities': len(bd_pol_unis),
        'bangladesh_covered_courses': len(direct_acad_ids) + inherited_acad_count,
        'teaching_language_direct_verified': lang_direct,
        'teaching_language_policy_verified': lang_policy,
        'teaching_language_inferred_unverified': lang_inferred,
        'teaching_language_unknown': lang_unknown,
        'teaching_language_covered': teaching_lang_verified_total,
        'teaching_language_by_country': lang_by_country,
        'verified_tuition_covered': direct_tuition_cnt,
        'inherited_tuition_covered': inherited_tuition_cnt,
        'unis_missing_policies': unis_missing_policies,
        'conflicting_policies': conflicting_policies,
        'zero_course_audit': zero_course_audit,
    }
