from collections import deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import http.client
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .course_title_rules import non_program_reason, without_icons, clean_program_title
from .models import (
    AcademicRequirement,
    Course,
    CourseChangeHistory,
    CourseFieldChange,
    CourseIntake,
    CourseSyncDraft,
    EnglishRequirement,
    FieldProvenance,
    FieldSyncPolicy,
    MoiPolicy,
    OfficialSource,
    POLICY_AUTO_UPDATE,
    POLICY_LOCKED,
    POLICY_REQUIRE_APPROVAL,
    SourceCheckLog,
    SourceSyncRun,
    SynchronizationJob,
    SyncSettings,
    TuitionFee,
    University,
)
from core.services.ai_extractor import (
    AiAssistedExtractor,
    KOREAN_DEGREE_MARKERS,
    classify_tuition_match_context,
    extract_text_from_pdf_bytes,
    verify_teaching_language_from_text,
)

DEFAULT_USER_AGENT = 'StudyPathBD-SyncBot/1.0 (+http://127.0.0.1)'
MAX_REDIRECT_HOPS = 6

CAPTCHA_OR_AUTH_MARKERS = (
    'cf-challenge',
    'challenge-platform',
    'verify you are human',
    'g-recaptcha',
    'hcaptcha',
    'cf-turnstile',
    'captcha',
)

NON_PROGRAM_TITLE_MARKERS = (
    'study area',
    'study areas',
    'find a course',
    'find a program',
    'award titles',
    'graduate certificate',
    'graduate diploma',
    'doctor of philosophy',
    'doctorate',
    'short course',
    'short courses',
    'microcredential',
    'major in ',
    'minor in ',
    'unit of study',
    'tuition fees',
    'how to apply',
    'entry requirements',
    'scholarships',
    'foundation',
    'summer school',
    'open days',
    'student life',
    'campus life',
    'frequently asked questions',
    'view all courses',
    'explore courses',
    'browse courses',
    'campus master plan',
    'campus master plans',
    'master the unknown',
    'master your future',
    'master plan',
    'master plans',
    'strategic plan',
    'annual report',
    'privacy policy',
    'cookie policy',
    'terms and conditions',
    'terms of use',
    'news and events',
    'staff profile',
    'staff directory',
    'research project',
    'accommodation',
    'campus planning',
    'estate directorate',
    'reasons to study',
    'why study',
    'for entry in 20',
    'study levels explained',
    'quickmenu',
    'skip to content',
    'learn more',
    'apply now',
    'contact us',
    'download ',
    ' brochure',
    'programs for graduates',
    '지원 프로그램',
    '바로가기',
    '사업단',
    '원서접수',
    '재정지원',
    '입학 홈페이지',
    '전체보기',
    '학부 소개',
    '학부소개',
    '연구프로그램',
    '특차전형',
)

NON_PROGRAM_URL_SUBSTRINGS = (
    '/estate-directorate',
    '/campus-planning',
    '/seek-wisdom',
    '/why-study',
    '/accommodation',
    '/research-project',
    '/privacy',
    '/cookie',
    '/policies/',
    '/policy/',
    '/staff-',
    '/faculty-and-staff/',
    '/unilife/',
    '/study-levels-explained',
    '/news/',
    '/news-old/',
    '/events/',
    '/masters-events',
    '/blog/',
    '/start-your-application',
    '/student-stories',
    '/capsule-stories/',
    '/our-people/students-and-alumni',
    '/students/library',
    '/students/counseling',
    '/students/housing',
    '/records/certificate_request',
    '/academics/calendar',
    '/study/apply/honours',
)

GENERIC_HUB_EXACT_TITLES = frozenset({
    'master degrees',
    'master degrees(current)',
    'mba courses',
    'mba programmes',
    'bachelor degrees',
    'learn more',
    'apply now',
    'contact us',
})

COURSE_TITLE_NOISE_RE = re.compile(
    r'(?:'
    r'(?:professional\s+services\s*)?online\s+services'
    r'|professional\s+services'
    r'|student\s+services'
    r'|fees\s+and\s+scholarships'
    r'|apply\s+now'
    r'|contact\s+us'
    r'|learn\s+more'
    r'|read\s+more'
    r'|view\s+(?:course|details|more)'
    r'|skip\s+to\s+(?:main\s+)?content'
    r'|quickmenu'
    r')\s*$',
    re.I,
)


def clean_course_title(raw_title):
    """Strip navigation/button/service badge contamination while keeping real academic titles intact."""
    cleaned = re.sub(r'[\r\n\t]+', ' ', without_icons(raw_title))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' -|:•')
    # Strip trailing UCAS/directory promo cards embedded in course links (e.g. "Accounting (BA Hons) Undergraduate UCAS code: NN41 Study ...")
    cleaned = re.split(
        r'\s+(?:Undergraduate\s+UCAS\s+code\s*:|Postgraduate\s+Taught\s+|Study\s+[A-Z][^|]{0,40}\s+at\s+an\s+award-winning)',
        cleaned,
        maxsplit=1,
        flags=re.I,
    )[0].strip(' -|:•')
    # Iteratively strip trailing UI badges (e.g. Strathclyde "Professional servicesOnline services")
    for _ in range(3):
        updated = COURSE_TITLE_NOISE_RE.sub('', cleaned).strip(' -|:•')
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = re.sub(r'^(?:skip\s+to\s+(?:main\s+)?content|quickmenu)\s*[-|:•]?\s*', '', cleaned, flags=re.I).strip()
    if re.fullmatch(r'\((?:undergraduate|graduate)\s+major\)', cleaned, re.I):
        return ''
    return re.sub(r'\s+', ' ', cleaned).strip(' -|:•')


SCHOLARSHIP_NOISE_RE = re.compile(
    r'\b(?:welcome\s+to|photo\s+gallery|event\s+highlights|vision\s*&\s*mission|'
    r'make\s+a\s+contribution|top\s+\d+%\s+scientist|about\s+us|leadership\s+cha|'
    r'skip\s+to\s+(?:main\s+content|navigation|footer)|cookie\s+(?:policy|settings)|'
    r'privacy\s+policy)\b',
    re.I,
)


def is_clean_scholarship_text(text):
    """Ensure extracted scholarship text reflects real funding evidence, not site chrome."""
    cleaned = strip_scraped_boilerplate(text) if 'strip_scraped_boilerplate' in globals() else re.sub(r'\s+', ' ', (text or '')).strip()
    if len(cleaned) < 20:
        return False
    if SCHOLARSHIP_NOISE_RE.search(cleaned):
        return False
    if not re.search(r'\b(scholarship|bursary|tuition|fee|award|merit|grant|discount|stipend|funding|waiver)\b', cleaned, re.I):
        return False
    return True


def validate_academic_program(title, source_url='', program_code='', overview=''):
    """
    Distinguish genuine academic awards from non-program campus/admin/promo pages.
    Returns (is_valid: bool, reason: str).
    """
    clean_title = clean_course_title(title)
    lower = clean_title.lower()
    url_lower = (source_url or '').lower()

    if not clean_title:
        return False, 'Missing program title'
    reason = non_program_reason(clean_title, source_url=source_url)
    if reason:
        return False, reason
    if lower in GENERIC_LISTING_NAV_LABELS or lower in GENERIC_HUB_EXACT_TITLES:
        return False, f"Generic hub label '{clean_title}'"
    if any(marker in lower for marker in NON_PROGRAM_TITLE_MARKERS):
        return False, f"Non-program title marker in '{clean_title}'"
    if re.search(r'\b(?:master\s+plans?|campus\s+master|reasons\s+to\s+study|for\s+entry\s+in\s+20\d{2})\b', lower):
        return False, f"Non-degree page title '{clean_title}'"
    if any(seg in url_lower for seg in NON_PROGRAM_URL_SUBSTRINGS):
        return False, f"Non-academic URL path in '{source_url}'"
    return True, ''

GENERIC_LISTING_NAV_LABELS = frozenset({
    'bachelor',
    "bachelor's",
    "bachelor's degrees",
    "bachelor's programs",
    "bachelor's programmes",
    "bachelor's courses",
    'bachelor degrees',
    'bachelor programs',
    'bachelor courses',
    'undergraduate courses',
    'undergraduate programs',
    'undergraduate degrees',
    'undergraduate study',
    'master',
    "master's",
    "master's degrees",
    "master's programs",
    "master's programmes",
    "master's courses",
    'masters courses',
    'masters degrees',
    'masters programs',
    'taught masters',
    "taught master's",
    "taught master's courses",
    'taught masters courses',
    'postgraduate courses',
    'postgraduate programs',
    'postgraduate degrees',
    'postgraduate taught',
    'postgraduate study',
    'graduate programs',
    'all courses',
    'all programs',
    'simple a-z list of courses',
    'a-z list of courses',
})

MULTI_LABEL_TLDS = frozenset({
    'ac.uk', 'co.uk', 'gov.uk', 'org.uk', 'ac.nz', 'net.nz', 'org.nz',
    'edu.au', 'com.au', 'org.au', 'net.au', 'gov.au',
    'edu.my', 'gov.my', 'ac.kr', 're.kr', 'or.kr', 'go.kr',
    'edu.sg', 'gc.ca', 'edu.ca',
})

NOISY_CATALOGUE_SUBSTRINGS = (
    '/indigenous',
    '/access-',
    '/notice',
    '/classics.html',
    '/news/',
    '/events/',
    '/stories/',
    '/blog/',
    '/press/',
    '/staff/',
    '/unilife/',
    '/campuslife/',
    '/aid/',
    'saveprogram',
    'overseas-dispatch',
    'open-days',
    'visit-us/',
)

SKIP_URL_SUBSTRINGS = (
    '/news/',
    '/events/',
    '/notice',
    '/stories/',
    '/blog/',
    '/press/',
    '/staff/',
    '/about/',
    '/contact/',
    '/login',
    '/signin',
    '/search',
    '/fees',
    '/scholarships',
    '/how-to-apply',
    '/award-titles',
    '/study-online',
    '/course/research/',
    '/indigenous',
    '/access-',
    '.jpg',
    '.jpeg',
    '.png',
    '.svg',
    '.zip',
    'mailto:',
    'tel:',
    'javascript:',
)

CATALOGUE_LINK_KEYWORDS = (
    'study/courses',
    '/courses',
    '/programs',
    '/programmes',
    '/degrees',
    '/undergraduate',
    '/postgraduate',
    'undergraduate-faculties',
    'pg-faculties',
    'faculty-of-',
    'pg-faculty',
    '/academics/programs',
    '/courses/202',
    'list/basic',
    '/basic',
    'find-a-course',
    'course-finder',
    'course-search',
    'study-options',
    'study-areas',
    'academics/undergraduate',
    'academics/graduate',
    'academic_departments',
    'degreeundergraduate',
    'degreegraduate',
    'schools-department',
    'admission-guide',
    'iadmissions',
    '/academics/',
)

FACTUAL_COMPARE_FIELDS = (
    'name',
    'program_code',
    'degree_level',
    'faculty_department',
    'study_mode',
    'teaching_language',
    'tuition_fee',
    'semester_tuition_fee',
    'currency',
    'tuition_academic_year',
    'tuition_fee_period',
    'total_program_fee',
    'additional_mandatory_fees',
    'initial_deposit',
    'application_fee',
    'duration',
    'campus',
    'intake',
    'application_opening_date',
    'application_deadline',
    'min_ielts_overall',
    'min_ielts_listening',
    'min_ielts_reading',
    'min_ielts_writing',
    'min_ielts_speaking',
    'min_pte_overall',
    'min_pte_band_notes',
    'moi_policy',
    'moi_notes',
    'min_ssc_gpa',
    'min_hsc_gpa',
    'min_bachelor_cgpa',
    'min_gpa_cgpa',
    'grading_scale',
    'academic_background_requirements',
    'subject_prerequisites',
    'additional_requirements',
    'scholarship_details',
    'official_source_url',
)


@dataclass
class FetchResult:
    url: str
    status: int
    body: str = ''
    content_type: str = ''
    error: str = ''
    etag: str = ''
    last_modified: str = ''
    raw_bytes: bytes = b''


def registrable_domain(host_or_url):
    """Return institutional registrable root domain, preserving multi-label academic TLDs (.ac.uk, .edu.au, etc.)."""
    raw = (host_or_url or '').strip().lower()
    if '://' in raw:
        host = (urlparse(raw).hostname or '').lower()
    else:
        host = raw.split('/')[0].split(':')[0].lower()
    host = host.strip('.')
    if not host:
        return ''
    parts = host.split('.')
    if len(parts) <= 2:
        return host
    last_two = '.'.join(parts[-2:])
    if last_two in MULTI_LABEL_TLDS and len(parts) >= 3:
        return '.'.join(parts[-3:])
    return last_two


def _same_domain(url_a, url_b):
    reg_a = registrable_domain(url_a)
    reg_b = registrable_domain(url_b)
    if not reg_a or not reg_b:
        return False
    return reg_a == reg_b


def _is_public_ip_address(ip_str):
    ip_obj = ipaddress.ip_address(ip_str)
    return (
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_public_https_url(url, allowed_domain_url=None, resolve_dns=True):
    """
    SSRF protection:
    - Restrict live downloads to public HTTPS URLs without embedded credentials.
    - Reject localhost, private LAN, link-local (169.254.169.254), and non-global IPs.
    - Restrict target host to the university's official domain when provided.
    """
    parsed = urlparse((url or '').strip())
    if parsed.scheme.lower() != 'https':
        raise ValidationError('Blocked unsafe URL scheme: only public HTTPS URLs are permitted.')
    if not parsed.netloc or not parsed.hostname:
        raise ValidationError('Invalid official URL: missing hostname.')
    if parsed.username or parsed.password:
        raise ValidationError('Blocked unsafe URL containing embedded credentials.')

    hostname = parsed.hostname.lower()
    if hostname in ('localhost', 'localhost.localdomain') or hostname.endswith('.local'):
        raise ValidationError('Blocked local/internal hostname.')

    if allowed_domain_url and not _same_domain(url, allowed_domain_url):
        raise ValidationError('Blocked off-domain URL outside the official university domain.')

    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if not _is_public_ip_address(str(ip_literal)):
            raise ValidationError('Blocked non-public IP address.')
    elif resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(hostname, None)
        except socket.gaierror as exc:
            raise ValidationError(f'Could not resolve official domain hostname: {exc}') from exc

        resolved_ips = {info[4][0] for info in addr_infos if info[4]}
        if not resolved_ips:
            raise ValidationError('Official hostname resolved to zero IP addresses.')
        for ip_str in resolved_ips:
            if not _is_public_ip_address(ip_str):
                raise ValidationError(f'Blocked non-public resolved IP address ({ip_str}).')

    return _normalize_url(url)


class _SafeNoRedirectHandler(HTTPRedirectHandler):
    """Disable automatic urllib redirects so every hop is SSRF-validated manually."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _find_headless_browser_bin():
    for candidate in (
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        shutil.which('google-chrome'),
        shutil.which('chromium'),
        shutil.which('msedge'),
    ):
        if candidate:
            try:
                import os
                if os.path.exists(candidate):
                    return candidate
            except OSError:
                continue
    return None


def render_js_dom_with_chrome(url, timeout_sec=14, allowed_domain_url=None):
    """
    Bounded headless browser DOM dump for static-shell JS course finders (HTTP 200 non-CAPTCHA only).
    Tries Playwright (with local Chrome/Edge binary) when installed, then Chrome/Edge --dump-dom.
    Never used to bypass CAPTCHAs, Turnstile, logins, or 403/429 blocks.
    """
    browser_bin = _find_headless_browser_bin()
    if not browser_bin:
        return ''
    try:
        validated = validate_public_https_url(
            url,
            allowed_domain_url=allowed_domain_url,
            resolve_dns=True,
        )
    except ValidationError:
        return ''

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=browser_bin,
                headless=True,
                args=['--no-sandbox', '--disable-gpu', '--disable-extensions'],
            )
            try:
                page = browser.new_page(user_agent=DEFAULT_USER_AGENT)
                page.goto(validated, wait_until='domcontentloaded', timeout=timeout_sec * 1000)
                page.wait_for_timeout(1800)
                html_out = page.content() or ''
                if len(html_out) > 200:
                    return html_out
            finally:
                browser.close()
    except Exception:
        pass

    cmd = [
        browser_bin,
        '--headless=new',
        '--disable-gpu',
        '--no-sandbox',
        '--disable-extensions',
        '--virtual-time-budget=4500',
        '--dump-dom',
        validated,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout_sec,
        )
        if proc.returncode == 0 and proc.stdout and len(proc.stdout) > 200:
            return proc.stdout
    except (subprocess.SubprocessError, OSError):
        pass
    return ''


def default_http_fetcher(
    url,
    timeout=12,
    allowed_domain_url=None,
    _tried_www_fallback=False,
    etag='',
    last_modified='',
):
    """Fetch a single public HTTPS page politely with strict SSRF, conditional HTTP 304, and redirect validation."""
    current_url = (url or '').strip()
    opener = build_opener(_SafeNoRedirectHandler(), HTTPCookieProcessor())
    seen_hops = set()

    for _hop in range(MAX_REDIRECT_HOPS + 1):
        try:
            validated_url = validate_public_https_url(
                current_url,
                allowed_domain_url=allowed_domain_url,
                resolve_dns=True,
            )
        except ValidationError as exc:
            return FetchResult(url=current_url, status=0, error=f'SSRF blocked: {exc.messages[0]}')

        parsed_curr = urlparse(current_url)
        fetch_url = validated_url
        if parsed_curr.path.endswith('/') and parsed_curr.path != '/' and not fetch_url.endswith('/'):
            parsed_val = urlparse(validated_url)
            fetch_url = urlunparse(parsed_val._replace(path=parsed_val.path + '/'))

        if fetch_url in seen_hops:
            return FetchResult(url=fetch_url, status=301, error='Redirect loop detected')
        seen_hops.add(fetch_url)

        req_headers = {
            'User-Agent': DEFAULT_USER_AGENT,
            'Accept': 'text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8',
        }
        if etag and _hop == 0:
            req_headers['If-None-Match'] = etag
        if last_modified and _hop == 0:
            req_headers['If-Modified-Since'] = last_modified
        req = Request(fetch_url, headers=req_headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                content_type = resp.headers.get('Content-Type', '')
                resp_etag = resp.headers.get('ETag', '') or ''
                resp_last_mod = resp.headers.get('Last-Modified', '') or ''
                raw = resp.read(5 * 1024 * 1024 if ('application/pdf' in content_type.lower() or fetch_url.lower().endswith('.pdf')) else 2 * 1024 * 1024)
                if 'application/pdf' in content_type.lower() or fetch_url.lower().endswith('.pdf'):
                    text = extract_text_from_pdf_bytes(raw)
                else:
                    charset = resp.headers.get_content_charset() or ''
                    if not charset:
                        head_sniff = raw[:2048].decode('ascii', errors='ignore').lower()
                        if 'euc-kr' in head_sniff or 'ks_c_5601' in head_sniff:
                            charset = 'cp949'
                        else:
                            charset = 'utf-8'
                    text = raw.decode(charset, errors='replace')
                    # Follow HTML <meta refresh> or thin intro JS redirects within safe domain scope
                    final_page_url = resp.geturl() or fetch_url
                    if len(text) < 6000 and '<html' in text.lower():
                        m_meta = re.search(
                            r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url\s*=\s*([^"\';>\s]+)',
                            text,
                            re.I,
                        )
                        m_js = None if m_meta else re.search(
                            r'(?:window\.location(?:\.href)?\s*=\s*|location\.replace\s*\(\s*)["\']([^"\']+)["\']',
                            text,
                            re.I,
                        )
                        redir_target = (m_meta.group(1) if m_meta else (m_js.group(1) if m_js else '')).strip()
                        if redir_target and not redir_target.lower().startswith(('javascript:', '#', 'mailto:')):
                            next_u = urljoin(final_page_url, redir_target)
                            if _same_domain(next_u, fetch_url) and next_u not in seen_hops:
                                if next_u.lower().startswith('http://'):
                                    next_u = 'https://' + next_u[7:]
                                current_url = next_u
                                continue
                return FetchResult(
                    url=resp.geturl() or fetch_url,
                    status=getattr(resp, 'status', 200),
                    body=text,
                    content_type=content_type,
                    etag=resp_etag[:160],
                    last_modified=resp_last_mod[:120],
                    raw_bytes=raw if 'pdf' in content_type.lower() else b'',
                )
        except HTTPError as exc:
            if exc.code == 304:
                return FetchResult(
                    url=fetch_url,
                    status=304,
                    etag=etag[:160],
                    last_modified=last_modified[:120],
                )
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get('Location', '') if exc.headers else ''
                if not location:
                    return FetchResult(url=fetch_url, status=exc.code, error='Redirect without Location')
                next_url = urljoin(fetch_url, location)
                if next_url.lower().startswith('http://') and _same_domain(next_url, fetch_url):
                    next_url = 'https://' + next_url[7:]
                current_url = next_url
                continue

            body = ''
            try:
                body = exc.read(65536).decode('utf-8', errors='replace')
            except Exception:
                pass
            return FetchResult(url=validated_url, status=exc.code, body=body, error=str(exc))
        except (URLError, TimeoutError, ValueError, http.client.HTTPException) as exc:
            err_str = str(exc)
            parsed_v = urlparse(validated_url)
            if (
                not _tried_www_fallback
                and parsed_v.hostname
                and not parsed_v.hostname.lower().startswith('www.')
                and any(tok in err_str.lower() for tok in ('ssl', 'certificate', 'cert', 'subject alternative', 'handshake', 'getaddrinfo'))
            ):
                www_url = urlunparse(parsed_v._replace(netloc=f'www.{parsed_v.netloc}'))
                fallback_res = default_http_fetcher(
                    www_url,
                    timeout=timeout,
                    allowed_domain_url=allowed_domain_url,
                    _tried_www_fallback=True,
                )
                if fallback_res.status == 200:
                    return fallback_res
            return FetchResult(url=validated_url, status=0, error=err_str)

    return FetchResult(url=current_url, status=0, error='Too many redirects')


def _normalize_url(url):
    cleaned = (url or '').strip().replace(' ', '%20')
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        return ''
    path = parsed.path or '/'
    if path != '/' and path.endswith('/'):
        path = path[:-1]
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, '', parsed.query, ''))


def _clamp_source_url(url, max_len=200):
    norm = _normalize_url(url)
    if len(norm) <= max_len:
        return norm
    base = norm.split('?', 1)[0]
    if len(base) <= max_len:
        return base
    return ''


def _infer_currency_from_url(url):
    host = (urlparse(url).hostname or '').lower()
    if host.endswith('.au'):
        return 'AUD'
    if host.endswith('.uk'):
        return 'GBP'
    if host.endswith('.ca'):
        return 'CAD'
    if host.endswith('.nz'):
        return 'NZD'
    if host.endswith('.my'):
        return 'MYR'
    if host.endswith('.kr'):
        return 'KRW'
    return ''


def _is_blocked_or_captcha(fetch_result):
    if fetch_result.status in (401, 403, 429):
        return f'HTTP {fetch_result.status} access restriction'
    if (fetch_result.error or '').startswith('SSRF blocked:'):
        return fetch_result.error
    lowered = (fetch_result.body or '').lower()
    if any(marker in lowered for marker in CAPTCHA_OR_AUTH_MARKERS):
        return 'CAPTCHA or bot-protection challenge detected'
    if 'type="password"' in lowered and ('sign in' in lowered or 'log in' in lowered):
        if len(lowered) < 15000 or re.search(r'<title[^>]*>[^<]{0,80}(?:sign in|log\s*in|login)', lowered):
            return 'Authentication login wall detected'
    return ''


class _SimplePageParser(HTMLParser):
    """Lightweight HTML parser extracting links, headings, JSON-LD scripts, and clean text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.h1_parts = []
        self.title_parts = []
        self.json_ld_blocks = []
        self.meta_description = ''
        self.text_chunks = []

        self._skip_depth = 0
        self._chrome_depth = 0
        self._faq_depth = 0
        self._tag_faq_stack = []
        self._in_h1 = False
        self._in_title = False
        self._in_ld_json = False
        self._in_nav = False
        self._current_link = None
        self._current_link_text = []
        self._ld_buffer = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        tag = tag.lower()
        itemtype = (attr_map.get('itemtype') or '').lower()
        class_id_blob = f"{attr_map.get('class') or ''} {attr_map.get('id') or ''}".lower()
        is_faq_el = (
            'faqpage' in itemtype
            or 'schema.org/question' in itemtype
            or bool(re.search(r'\bfaqs?\b|frequently[-_]asked', class_id_blob))
        )
        if tag not in ('meta', 'link', 'br', 'hr', 'img', 'input', 'source'):
            self._tag_faq_stack.append(is_faq_el)
            if is_faq_el:
                self._faq_depth += 1

        if tag == 'meta' and (attr_map.get('name') or '').lower() == 'description':
            if not self.meta_description:
                self.meta_description = (attr_map.get('content') or '').strip()

        if tag == 'script':
            script_type = (attr_map.get('type') or '').lower()
            if 'ld+json' in script_type:
                self._in_ld_json = True
                self._ld_buffer = []
            else:
                self._skip_depth += 1
            return

        if tag in ('style', 'noscript', 'svg', 'button'):
            self._skip_depth += 1
            return

        if tag in ('nav', 'header', 'footer', 'aside'):
            self._chrome_depth += 1
        if tag == 'nav':
            self._in_nav = True

        if tag == 'a' and 'href' in attr_map:
            self._current_link = {
                'href': attr_map.get('href', ''),
                'rel': (attr_map.get('rel') or '').lower(),
                'in_nav': self._in_nav,
                'in_faq': self._faq_depth > 0,
                'is_control': (
                    (attr_map.get('role') or '').lower() == 'button'
                    or 'aria-expanded' in attr_map
                    or 'aria-controls' in attr_map
                    or (attr_map.get('data-bs-toggle') or attr_map.get('data-toggle') or '').lower() == 'collapse'
                ),
            }
            self._current_link_text = []

        if self._skip_depth == 0:
            if tag == 'h1':
                self._in_h1 = True
            elif tag == 'title':
                self._in_title = True

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self._tag_faq_stack and tag not in ('meta', 'link', 'br', 'hr', 'img', 'input', 'source'):
            if self._tag_faq_stack.pop() and self._faq_depth > 0:
                self._faq_depth -= 1
        if tag == 'script':
            if self._in_ld_json:
                self._in_ld_json = False
                self.json_ld_blocks.append(''.join(self._ld_buffer).strip())
                self._ld_buffer = []
            elif self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if tag in ('style', 'noscript', 'svg', 'button'):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if tag in ('nav', 'header', 'footer', 'aside'):
            if self._chrome_depth > 0:
                self._chrome_depth -= 1
        if tag == 'nav':
            self._in_nav = False

        if tag == 'a' and self._current_link is not None:
            link_text = re.sub(r'\s+', ' ', ''.join(self._current_link_text)).strip()
            self._current_link['text'] = link_text
            self.links.append(self._current_link)
            self._current_link = None
            self._current_link_text = []

        if tag == 'h1':
            self._in_h1 = False
        elif tag == 'title':
            self._in_title = False
        elif self._skip_depth == 0 and self._chrome_depth == 0 and tag in ('p', 'div', 'li', 'tr', 'td', 'th', 'dt', 'dd', 'h2', 'h3', 'h4'):
            self.text_chunks.append('\n')

    def handle_data(self, data):
        if self._in_ld_json:
            self._ld_buffer.append(data)
            return
        if self._current_link is not None:
            self._current_link_text.append(data)
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth > 0:
            return
        if self._in_h1:
            self.h1_parts.append(data)
        if self._chrome_depth == 0:
            self.text_chunks.append(data)


def classify_degree_level(title, source_url=''):
    """
    Recognize individual Bachelor's or Master's award programs (both prefix and suffix award markers).
    Returns ('bachelors' | 'masters' | None, reason_if_skipped).
    """
    clean_title = re.sub(r'\s+', ' ', (title or '')).strip()
    lower = clean_title.lower()
    url_lower = (source_url or '').lower()

    if not clean_title:
        return None, 'No program title found'

    is_valid, invalid_reason = validate_academic_program(clean_title, source_url=source_url)
    if not is_valid:
        return None, f'Skipped invalid non-degree page: {invalid_reason}'

    if re.search(r'\blab\b', lower):
        return None, f"Skipped non-degree page '{clean_title}'"

    if '/study-areas/' in url_lower and not re.search(r'\b(bachelor|master|bsc|msc|ba|ma|beng|meng|mba|mscac)\b', lower):
        return None, f"Skipped study area page '{clean_title}'"

    if re.match(r'^(phd|ph\.?d|doctor of|dphil|edd|dba|diploma of|graduate certificate|gradcert|graduate diploma|graddip|certificate\b|associate degree)', lower):
        return None, f"Skipped non-Bachelor/Master award '{clean_title}'"
    if re.search(r'\b(?:ph\.?d|doctorate|d\.?phil|master of philosophy|mphil|gradcert|graddip)\b', lower):
        return None, f"Skipped research/non-Bachelor/Master award '{clean_title}'"

    # Bachelor's prefixes (including Honours Bachelor of ...)
    if re.match(
        r"^(?:honours\s+|joint\s+honours\s+|single\s+honours\s+)?(bachelor(?:'s)?\b|bsc\b|b\.?sc\b|ba\b|b\.?a\b|beng\b|b\.?eng\b|bbus\b|bcom\b|b\.?com\b|bed\b|bfa\b|bdes\b|bit\b|bmed\b|bnurs\b|bpharm\b|llb\b|mbbs\b|sarjana muda\b)",
        lower,
    ):
        return Course.DEGREE_BACHELORS, ''

    # Master's prefixes
    if re.match(
        r"^(?:executive\s+|taught\s+|professional\s+)?(master(?:'s)?\b|msc\b|m\.?sc\b|mscac\b|ma\b|m\.?a\b|mba\b|meng\b|ms\b|mcom\b|mfin\b|march\b|mdes\b|mph\b|mpa\b|llm\b|mres\b|mmed\b|msw\b|minfotech\b|sarjana\b)",
        lower,
    ):
        if 'master of philosophy' in lower or '/course/research/' in url_lower:
            return None, f"Skipped research-only award '{clean_title}'"
        return Course.DEGREE_MASTERS, ''

    # Korean markers
    for kr_word, kr_level in KOREAN_DEGREE_MARKERS.items():
        if kr_word in clean_title:
            if kr_level in (Course.DEGREE_BACHELORS, Course.DEGREE_MASTERS):
                return kr_level, ''
            return None, f"Skipped non-Bachelor/Master Korean award '{clean_title}'"

    # UK / Canadian / Australian suffix or embedded award patterns:
    # e.g. "Computer Science BSc (Hons)", "Applied Computing (MScAC)", "Data Science MSc"
    if re.search(
        r'(?:^|[\s,(/\-])(bachelor(?:\s+of\b)?|b\.?sc\.?|b\.?a\.?|b\.?eng\.?|b\.?com\.?|b\.?bus\.?|b\.?tech\.?|b\.?ed\.?|b\.?des\.?|b\.?i\.?t\.?|b\.?b\.?a\.?|ll\.?b\.?|m\.?b\.?b\.?s\.?)(?:\s*\(?(?:hons|honours|honors)\)?)?(?:$|[\s),/\-])',
        lower,
    ):
        return Course.DEGREE_BACHELORS, ''

    if re.search(
        r'(?:^|[\s,(/\-])(master(?:\s+of\b)?|m\.?sc(?:ac)?\.?|m\.?a\.?|m\.?b\.?a\.?|m\.?eng\.?|m\.?com\.?|m\.?fin\.?|m\.?arch\.?|m\.?des\.?|m\.?p\.?h\.?|m\.?p\.?a\.?|ll\.?m\.?|m\.?res\.?|m\.?i\.?t\.?|m\.?s\.?w\.?|m\.?datasc)(?:\s*\(?(?:taught|coursework|full-time|part-time)\)?)?(?:$|[\s),/\-])',
        lower,
    ):
        if '/course/research/' in url_lower:
            return None, f"Skipped research-only award '{clean_title}'"
        return Course.DEGREE_MASTERS, ''

    # URL-slug award markers (e.g. Sheffield /postgraduate/taught/courses/2027/advanced-computer-science-msc)
    url_path = (urlparse(url_lower).path or '').rstrip('/')
    if url_path and not re.search(r'-(phd|dphil|mphil|pgdip|pgcert|diploma|certificate|foundation)$', url_path):
        if re.search(r'-(bsc|ba|beng|bcom|bbus|llb|mbbs|bdes|bed|bit|bmus)(?:-hons|-honours)?$', url_path):
            return Course.DEGREE_BACHELORS, ''
        if re.search(r'-(msc|ma|meng|mba|mcom|mfin|march|mdes|mph|mpa|llm|mres|mmedsc|mscac)$', url_path):
            return Course.DEGREE_MASTERS, ''

    return None, f"Title '{clean_title}' is not clearly a Bachelor's or Master's award"


def _extract_courses_from_listing_page(html_body, page_url, university_url='', limit=600):
    """
    Extract multiple real course rows/anchors from A-Z directories, faculty listings, or department program pages
    (e.g. UToronto, Sheffield, Manchester, UQ, SNU) without fabricating missing fees or scores.
    """
    if not html_body:
        return []
    parser = _SimplePageParser()
    try:
        parser.feed(html_body)
        parser.close()
    except Exception:
        return []

    currency = _infer_currency_from_url(page_url or university_url)
    seen_keys = set()
    candidates = []

    def _add_candidate(norm_name, deg_level, source_url, campus=''):
        if len(candidates) >= limit or not norm_name or not deg_level:
            return
        clean_nm = clean_course_title(norm_name)
        if len(clean_nm) < 8 or len(clean_nm) > 155 or clean_nm.lower() in GENERIC_LISTING_NAV_LABELS:
            return
        is_valid_cand, _cand_reason = validate_academic_program(clean_nm, source_url=source_url)
        if not is_valid_cand:
            return
        dedup_key = (clean_nm.lower(), deg_level)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        code_match = re.search(r'\b([A-Z]{2,6}[\-]?\d{3,6})\b', clean_nm)
        prog_code = code_match.group(1) if code_match else ''
        candidates.append({
            'name': clean_nm[:255],
            'program_code': prog_code[:64],
            'degree_level': deg_level,
            'faculty_department': '',
            'study_mode': '',
            'teaching_language': Course.TEACHING_LANG_UNKNOWN,
            'tuition_fee': None,
            'semester_tuition_fee': None,
            'currency': currency[:10] if currency else '',
            'tuition_academic_year': '',
            'tuition_fee_period': '',
            'total_program_fee': None,
            'additional_mandatory_fees': '',
            'initial_deposit': '',
            'application_fee': '',
            'duration': '',
            'campus': (campus or '')[:255],
            'intake': '',
            'application_opening_date': '',
            'application_deadline': '',
            'min_ielts_overall': None,
            'min_ielts_listening': None,
            'min_ielts_reading': None,
            'min_ielts_writing': None,
            'min_ielts_speaking': None,
            'min_pte_overall': None,
            'min_pte_band_notes': '',
            'moi_policy': Course.MOI_UNAVAILABLE,
            'moi_notes': '',
            'min_ssc_gpa': None,
            'min_hsc_gpa': None,
            'min_bachelor_cgpa': None,
            'min_gpa_cgpa': None,
            'grading_scale': '',
            'academic_background_requirements': '',
            'subject_prerequisites': '',
            'additional_requirements': '',
            'scholarship_details': '',
            'official_source_url': _clamp_source_url(source_url),
            '_confidence': {'name': Decimal('0.84'), 'degree_level': Decimal('0.86')},
            '_structured': {},
            '_raw_text_excerpt': clean_nm,
            '_from_listing': True,
        })

    # Pass 1: Extract structured program cards / accordion items (e.g., UToronto Drupal views)
    card_blocks = re.findall(
        r'<div[^>]+class=["\'][^"\']*card-header[^"\']*["\'][^>]*>([\s\S]{10,1200}?)</div>\s*(?:<div[^>]+class=["\'][^"\']*card-body[^"\']*["\'][^>]*>([\s\S]{0,1000}?)</div>)?',
        html_body,
        re.I,
    )
    generic_deg_creds = frozenset({
        'bachelor of arts', 'honours bachelor of arts', 'bachelor of science', 'honours bachelor of science',
        'bachelor of commerce', 'bachelor of applied science', 'bachelor of music', 'bachelor of kinesiology',
        'master of science', 'master of arts', 'master of applied science', 'master of engineering',
    })
    for hdr_html, body_html in card_blocks:
        if len(candidates) >= limit:
            break
        title_m = re.search(r'<a[^>]*>([\s\S]{2,140}?)</a>', hdr_html, re.I)
        cred_m = re.search(r'<(?:b|strong|h[2-4])[^>]*>([\s\S]{4,140}?)</(?:b|strong|h[2-4])>', hdr_html, re.I)
        title_txt = re.sub(r'<[^>]+>', ' ', unescape(title_m.group(1))) if title_m else ''
        cred_txt = re.sub(r'<[^>]+>', ' ', unescape(cred_m.group(1))) if cred_m else ''
        title_txt = re.sub(r'\s+', ' ', title_txt).strip()
        cred_txt = re.sub(r'\s+', ' ', cred_txt).strip()
        if not cred_txt:
            continue
        deg_level, _ = classify_degree_level(cred_txt, page_url)
        if not deg_level:
            continue
        final_name = cred_txt
        if title_txt and (cred_txt.lower() in generic_deg_creds or title_txt.lower() not in cred_txt.lower()):
            if len(title_txt) >= 3 and title_txt.lower() not in ('view program details', 'learn more'):
                final_name = f'{cred_txt} — {title_txt}' if len(cred_txt) < 60 else cred_txt
        campus_m = re.search(r'<span[^>]+class=["\'][^"\']*campus[^"\']*["\'][^>]*>([^<]{3,60})</span>', hdr_html, re.I)
        campus_txt = re.sub(r'\s+', ' ', unescape(campus_m.group(1))).strip() if campus_m else ''
        det_url = _normalize_url(page_url)
        if body_html:
            hm = re.search(r'<a[^>]+href=["\']([^"\']+)["\']', body_html, re.I)
            if hm:
                cand_u = _normalize_url(urljoin(page_url, hm.group(1).strip()))
                if cand_u and (not university_url or _same_domain(cand_u, university_url)):
                    det_url = cand_u
        _add_candidate(final_name, deg_level, det_url, campus=campus_txt)

    # Pass 2: Extract degree anchors across directory / A-Z listing pages (including long Strathclyde/UK course cards)
    page_low = (page_url or '').lower()
    is_kr_dept_dir = (
        '.ac.kr' in page_low
        and any(k in page_low for k in ('/academics/', 'academic_departments', 'degreeundergraduate', 'degreegraduate', 'major.do', 'undergraduate', 'graduate'))
    )
    kr_dir_level = None
    if is_kr_dept_dir:
        if 'graduate' in page_low and 'undergraduate' not in page_low:
            kr_dir_level = Course.DEGREE_MASTERS
        elif 'undergraduate' in page_low:
            kr_dir_level = Course.DEGREE_BACHELORS

    for link in parser.links:
        if len(candidates) >= limit:
            break
        if link.get('in_faq'):
            continue
        if link.get('is_control') and (link.get('href') or '').strip().startswith(('#', 'javascript:')):
            continue
        raw_text = without_icons(link.get('text'))
        if non_program_reason(raw_text):
            continue
        if len(raw_text) < 6 or len(raw_text) > 260:
            continue
        href = link.get('href') or ''
        abs_url = _normalize_url(urljoin(page_url, href))
        if not abs_url or non_program_reason(raw_text, source_url=abs_url):
            continue
        if university_url and not _same_domain(abs_url, university_url):
            continue
        low_url = abs_url.lower()
        if any(skip in low_url for skip in SKIP_URL_SUBSTRINGS) or _is_noisy_catalogue_url(low_url):
            continue

        # Trim trailing UK/AU directory card badges (e.g. "Accounting (BA Hons) Undergraduate UCAS code: N400 Full-time ...")
        clean_anchor = re.split(
            r'\s+(?:Undergraduate|Postgraduate\s+Taught|UCAS\s+code\s*:|Full[- ]time\s*\||Part[- ]time\s*\||Learn\s+more)',
            raw_text,
            maxsplit=1,
            flags=re.I,
        )[0]
        cand_title = clean_course_title(clean_anchor or raw_text) or clean_course_title(raw_text)

        deg_level, _reason = classify_degree_level(cand_title, abs_url)
        if not deg_level and is_kr_dept_dir and kr_dir_level and len(cand_title) <= 95:
            is_valid_kr, _ = validate_academic_program(cand_title, source_url=abs_url)
            bad_kr_nav = (
                'overview', 'academic', 'message from', 'research news', 'history', 'about',
                'faculty', 'admission', 'scholarship', 'tuition', 'exchange', 'visiting',
                'korean language', 'curriculum', 'calendar', 'notice', 'download', 'sitemap',
            )
            if is_valid_kr and not any(b in cand_title.lower() for b in bad_kr_nav):
                if any(k in low_url for k in ('major.do', '/academics/', 'department', 'school_of', 'degree')) and not low_url.endswith(('overview.do', 'index.do')):
                    deg_level = kr_dir_level
                    suffix = " (Undergraduate Major)" if kr_dir_level == Course.DEGREE_BACHELORS else " (Graduate Major)"
                    cand_title = f'{cand_title}{suffix}'
        if not deg_level:
            continue
        _add_candidate(cand_title, deg_level, abs_url)

    return candidates


def _extract_json_ld_course(json_ld_blocks):
    for raw in json_ld_blocks:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else data.get('@graph', [data]) if isinstance(data, dict) else []
        for item in candidates:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get('@type', '')).lower()
            if any(bad in item_type for bad in ('faqpage', 'question', 'answer', 'newsarticle', 'blogposting')):
                continue
            if 'course' in item_type or 'educationaloccupationalprogram' in item_type:
                return item
    return None


def _extract_js_helpers(raw_html):
    helpers = {}
    for fn_name, _, raw_val in re.findall(
        r"function\s+(get\w+)\s*\(\s*\)\s*\{\s*return\s+(['\"])(.*?)\2\s*;\s*\}",
        raw_html,
    ):
        helpers[fn_name] = unescape(raw_val).strip()
    return helpers


def _clean_lines(text_chunks):
    joined = ''.join(text_chunks)
    lines = [re.sub(r'\s+', ' ', ln).strip() for ln in joined.splitlines()]
    return [ln for ln in lines if ln]


BOILERPLATE_CLEAN_RE = re.compile(
    r'\b(?:skip\s+to\s+(?:main\s+content|navigation|footer|content)|accept\s+(?:all\s+)?cookies?|'
    r'cookie\s+(?:policy|preferences|settings)|privacy\s+policy|terms\s+(?:of\s+use|and\s+conditions)|'
    r'back\s+to\s+top|toggle\s+navigation|all\s+rights\s+reserved)\b',
    re.I,
)


def strip_scraped_boilerplate(text):
    """Remove navigation/cookie/footer chrome while preserving factual admission or scholarship prose."""
    raw = (text or '').strip()
    if not raw:
        return ''
    cleaned = BOILERPLATE_CLEAN_RE.sub(' ', raw)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' -|:•')
    # Reject lines that look purely like breadcrumb menus ("Home > Study > Scholarships > ...")
    if cleaned.count('>') >= 3 and len(cleaned) < 220:
        return ''
    return cleaned


def extract_course_from_html(html, source_url):
    """
    Extract factual course fields and per-field confidence scores from program HTML.
    Never invents missing values. Returns (extracted_dict | None, skip_reason, warnings_list).
    """
    parser = _SimplePageParser()
    parser.feed(html)
    parser.close()

    warnings = []
    confidence = {}
    js_helpers = _extract_js_helpers(html)
    ld_course = _extract_json_ld_course(parser.json_ld_blocks)
    lines = _clean_lines(parser.text_chunks)
    full_text = '\n'.join(lines)

    raw_h1 = re.sub(r'\s+', ' ', ''.join(parser.h1_parts)).strip()
    raw_title = re.sub(r'\s+', ' ', ''.join(parser.title_parts)).strip()
    raw_title = re.split(r'\s*[\|\-–]\s*', raw_title)[0].strip() if raw_title else ''

    if ld_course and ld_course.get('name'):
        course_name = str(ld_course['name']).strip()
        confidence['name'] = Decimal('0.95')
    elif js_helpers.get('getTitle'):
        course_name = js_helpers['getTitle'].strip()
        confidence['name'] = Decimal('0.92')
    elif raw_h1:
        course_name = raw_h1
        confidence['name'] = Decimal('0.90')
    else:
        course_name = raw_title.split('|')[0].strip() if '|' in raw_title else raw_title
        confidence['name'] = Decimal('0.82') if classify_degree_level(course_name, source_url=source_url)[0] else Decimal('0.65')

    course_name = clean_course_title(course_name)
    valid_prog, invalid_prog_reason = validate_academic_program(course_name, source_url=source_url)
    if not valid_prog:
        return None, invalid_prog_reason, warnings
    degree_level, skip_reason = classify_degree_level(course_name, source_url=source_url)
    if not degree_level:
        return None, skip_reason, warnings
    confidence['degree_level'] = Decimal('0.92')
    confidence['official_source_url'] = Decimal('0.95')

    # Program code
    program_code = ''
    if ld_course and ld_course.get('courseCode'):
        program_code = str(ld_course['courseCode']).strip()
        confidence['program_code'] = Decimal('0.95')
    elif js_helpers.get('getCourseCode'):
        program_code = js_helpers['getCourseCode'].strip()
        confidence['program_code'] = Decimal('0.92')
    else:
        m_code = re.search(
            r'(?:Program code|Course code|Murdoch code|UCAS code)\s*[:\n]+\s*([A-Z0-9][A-Z0-9\-]{1,20})',
            full_text,
            re.I,
        )
        if m_code:
            program_code = m_code.group(1).strip()
            confidence['program_code'] = Decimal('0.90')
        elif js_helpers.get('getCricos'):
            program_code = js_helpers['getCricos'].strip()
            confidence['program_code'] = Decimal('0.85')

    # Duration
    duration = ''
    if ld_course and ld_course.get('timeRequired'):
        duration = str(ld_course['timeRequired']).strip()
        confidence['duration'] = Decimal('0.95')
    else:
        m_dur = re.search(
            r'(?:Full[- ]time duration|Duration)\s*[:\n]+\s*([0-9]+(?:\.[0-9]+)?(?:\s*(?:years?|yrs?|months?|semesters?))?)',
            full_text,
            re.I,
        )
        if m_dur:
            val = m_dur.group(1).strip()
            if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', val):
                val = f"{val} year{'s' if val != '1' else ''} full-time"
            duration = val
            confidence['duration'] = Decimal('0.90')

    # Campus
    campus = ''
    m_campus = re.search(
        r'(?:^|\n)\s*(?:Campus|Study location|Location)\s*[:\n]+\s*([A-Za-z][A-Za-z0-9 ,\-/]{2,80})',
        full_text,
    )
    if m_campus:
        candidate_campus = m_campus.group(1).strip()
        if not any(bad in candidate_campus.lower() for bad in ('face to face', 'online', 'about', 'select')):
            campus = candidate_campus
            confidence['campus'] = Decimal('0.88')

    # Intake (strict month/term guard so unrelated sentences are never captured)
    intake = ''
    _MONTH_TERM_RE = r'(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec|Spring|Summer|Autumn|Fall|Winter|Semester\s*[12]|Trimester\s*[123]|모집)'
    m_intake = re.search(
        r'(?:^|\n)\s*(?:Intake|Intakes|Starting period|Start dates?)\s*[:\n]+\s*([^\n]{3,100})',
        full_text,
        re.I,
    )
    if m_intake:
        candidate_intake = m_intake.group(1).strip()
        if re.search(_MONTH_TERM_RE, candidate_intake, re.I) and candidate_intake.lower() not in (
            'location', 'study mode', 'campus', 'starting period', 'intakes', 'intake',
        ):
            intake = candidate_intake
            confidence['intake'] = Decimal('0.88')
    if not intake:
        m_entry_yr = re.search(
            r'(?:academic\s+year\s+beginning|entry\s+in(?:\s+the)?|for\s+entry\s+in)\s+((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+20[2-3][0-9])',
            full_text,
            re.I,
        )
        if m_entry_yr:
            intake = m_entry_yr.group(1).strip()
            confidence['intake'] = Decimal('0.86')

    # International tuition fee, total fee, semester fee, deposit, currency, academic year, and fee period
    tuition_fee = None
    total_program_fee = None
    semester_tuition_fee = None
    initial_deposit = ''
    currency = ''
    tuition_academic_year = ''
    tuition_fee_period = ''

    if ld_course and isinstance(ld_course.get('offers'), dict):
        offers = ld_course['offers']
        if offers.get('price') is not None:
            try:
                cand_ld = Decimal(str(offers['price']).replace(',', '')).quantize(Decimal('0.01'))
                cur_ld = str(offers.get('priceCurrency') or '').strip().upper()
                unit_ld = str(offers.get('unitText') or '').strip()
                if 'total' in unit_ld.lower():
                    total_program_fee = cand_ld
                    tuition_fee_period = 'total program'
                    confidence['total_program_fee'] = Decimal('0.95')
                elif 'semester' in unit_ld.lower():
                    semester_tuition_fee = cand_ld
                    tuition_fee_period = 'per semester'
                    confidence['semester_tuition_fee'] = Decimal('0.95')
                else:
                    tuition_fee = cand_ld
                    confidence['tuition_fee'] = Decimal('0.95')
                    if offers.get('priceSpecification') or offers.get('unitText'):
                        tuition_fee_period = unit_ld or 'per year'
                        confidence['tuition_fee_period'] = Decimal('0.90')
                currency = cur_ld
                if currency:
                    confidence['currency'] = Decimal('0.95')
            except InvalidOperation:
                tuition_fee = None

    if tuition_fee is None and total_program_fee is None and semester_tuition_fee is None:
        intl_patterns = [
            (
                'total',
                'total program',
                r'(?:Total\s+(?:indicative\s+)?(?:course|program(?:me)?|tuition)?\s*fee|Total\s+international\s+fee)\s*[:\n ]*(?:.*?\b(20[2-3][0-9])\b\s*[:\n]*)?\s*(AUD|GBP|CAD|NZD|MYR|KRW|USD|RM|A\$|CA\$|NZ\$|\$|£)?\s*(?!20[2-3][0-9](?!\d))([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,7}(?:\.[0-9]{2})?)',
            ),
            (
                'first_year',
                'first year',
                r'(?:First year fee\s*\(international\))\s*[:\n]*(?:.*?\b(20[2-3][0-9])\b\s*[:\n]*)?\s*(AUD|GBP|CAD|NZD|MYR|KRW|USD|RM|A\$|CA\$|NZ\$|\$|£)?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,7}(?:\.[0-9]{2})?)',
            ),
            (
                'annual',
                'per year',
                r'(?:International(?:,\s*including\s*EU,?)?\s*students?\s*(?:\((?:per\s+annum|per\s+year|full[- ]time|annual)\))?|International(?:\s+student)?\s+tuition(?:\s+fee)?|Annual international fee)\s*[:\n ]*(?:.*?\b(20[2-3][0-9])\b\s*[:\n]*)?\s*(AUD|GBP|CAD|NZD|MYR|KRW|USD|RM|A\$|CA\$|NZ\$|\$|£)?\s*(?!20[2-3][0-9](?!\d))([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,7}(?:\.[0-9]{2})?)',
            ),
        ]
        for period_type, period_label, pat in intl_patterns:
            for m_fee in re.finditer(pat, full_text, re.I | re.S):
                yr, cur, amt = m_fee.groups()
                try:
                    cand_amt = Decimal(amt.replace(',', '')).quantize(Decimal('0.01'))
                except InvalidOperation:
                    continue
                if cand_amt <= 0:
                    continue
                if cur and cur not in ('$', '£', 'RM', 'A$', 'CA$', 'NZ$'):
                    cand_cur = cur.upper()
                elif cur == '£':
                    cand_cur = 'GBP'
                elif cur == 'RM':
                    cand_cur = 'MYR'
                elif cur == 'A$':
                    cand_cur = 'AUD'
                elif cur == 'CA$':
                    cand_cur = 'CAD'
                elif cur == 'NZ$':
                    cand_cur = 'NZD'
                else:
                    cand_cur = _infer_currency_from_url(source_url)

                ctx_check = classify_tuition_match_context(
                    full_text,
                    m_fee.start(),
                    m_fee.end(),
                    cand_amt,
                    cand_cur,
                    candidate_type=period_type,
                    candidate_unit=period_label,
                )
                if ctx_check.get('is_deposit') and not initial_deposit:
                    initial_deposit = f'{cand_cur} {cand_amt}'.strip()[:120]
                if not ctx_check.get('accepted'):
                    continue

                res_type = ctx_check['fee_type']
                res_unit = ctx_check['fee_unit']
                if res_type == 'total':
                    if total_program_fee is None:
                        total_program_fee = cand_amt
                        currency = currency or cand_cur
                        tuition_academic_year = tuition_academic_year or (yr or '')
                        if not tuition_fee_period:
                            tuition_fee_period = 'total program'
                        confidence['total_program_fee'] = Decimal('0.90')
                        if currency:
                            confidence['currency'] = Decimal('0.90')
                    continue
                if res_type == 'per_credit':
                    continue
                if res_type == 'per_semester':
                    semester_tuition_fee = cand_amt
                    currency = cand_cur
                    tuition_fee_period = 'per semester'
                    confidence['semester_tuition_fee'] = Decimal('0.90')
                    confidence['tuition_fee_period'] = Decimal('0.88')
                    if yr:
                        tuition_academic_year = yr
                        confidence['tuition_academic_year'] = Decimal('0.90')
                    break
                if res_type in ('annual', 'first_year'):
                    tuition_fee = cand_amt
                    currency = cand_cur
                    tuition_fee_period = res_unit
                    tuition_academic_year = yr or ''
                    confidence['tuition_fee'] = Decimal('0.90')
                    confidence['tuition_fee_period'] = Decimal('0.88')
                    if tuition_academic_year:
                        confidence['tuition_academic_year'] = Decimal('0.90')
                    if currency:
                        confidence['currency'] = Decimal('0.90')
                    break
            if tuition_fee is not None or semester_tuition_fee is not None:
                break

    if (tuition_fee is not None or total_program_fee is not None) and not tuition_academic_year:
        m_yr = re.search(r'Course fees[^\n]{0,80}\b(20[2-3][0-9])\b', full_text, re.I)
        if m_yr:
            tuition_academic_year = m_yr.group(1)
            confidence['tuition_academic_year'] = Decimal('0.86')

    # Never invent 'per year' unless an explicit period phrase immediately precedes/follows
    if tuition_fee is not None and not tuition_fee_period:
        m_period = re.search(r'(?:tuition|fee)[^\n]{0,60}\b(per year|per annum|annual|per semester|first year)\b', full_text, re.I)
        if m_period:
            p_raw = m_period.group(1).lower()
            tuition_fee_period = 'per year' if p_raw in ('per annum', 'annual') else p_raw
            confidence['tuition_fee_period'] = Decimal('0.70')

    # IELTS requirements
    min_ielts_overall = None
    min_ielts_listening = None
    min_ielts_reading = None
    min_ielts_writing = None
    min_ielts_speaking = None

    m_ielts = re.search(
        r'IELTS\s*(?:\(Academic\))?[^0-9\n]{0,40}?(?:at\s+least|overall(?:\s*score)?(?:\s*of)?\s*)?([0-9](?:\.[05])?)',
        full_text,
        re.I,
    )
    if m_ielts:
        try:
            score = Decimal(m_ielts.group(1))
            if Decimal('0.0') <= score <= Decimal('9.0') and (score * 2) % 1 == 0:
                min_ielts_overall = score
                confidence['min_ielts_overall'] = Decimal('0.90')
        except InvalidOperation:
            pass

    m_bands = re.search(
        r'IELTS[^\n]{0,140}?(?:no\s*(?:individual\s*|component\s*)?(?:band|subskill)\s*(?:less\s*than|lower\s*than|below)|minimum\s*band\s*of)\s*([0-9](?:\.[05])?)',
        full_text,
        re.I,
    )
    if m_bands:
        try:
            band = Decimal(m_bands.group(1))
            if Decimal('0.0') <= band <= Decimal('9.0') and (band * 2) % 1 == 0:
                min_ielts_listening = band
                min_ielts_reading = band
                min_ielts_writing = band
                min_ielts_speaking = band
                for b_field in (
                    'min_ielts_listening',
                    'min_ielts_reading',
                    'min_ielts_writing',
                    'min_ielts_speaking',
                ):
                    confidence[b_field] = Decimal('0.88')
        except InvalidOperation:
            pass

    # GPA / CGPA & Academic background
    min_gpa_cgpa = None
    grading_scale = ''
    academic_background_requirements = ''

    m_gpa = re.search(
        r'(?:minimum\s*)?(?:GPA|CGPA)\s*(?:of|:)?\s*([0-5](?:\.[0-9]{1,2})?)(?:\s*(?:out\s*of|/)\s*([0-9](?:\.[0-9]{1,2})?))?',
        full_text,
        re.I,
    )
    if m_gpa:
        try:
            min_gpa_cgpa = Decimal(m_gpa.group(1)).quantize(Decimal('0.01'))
            confidence['min_gpa_cgpa'] = Decimal('0.88')
            if m_gpa.group(2):
                grading_scale = f'out of {m_gpa.group(2)}'
                confidence['grading_scale'] = Decimal('0.88')
        except InvalidOperation:
            min_gpa_cgpa = None

    m_entry = re.search(
        r'(?:Minimum academic requirement|Academic entry requirements)\s*[:\n]+\s*(?!Minimum English requirement)([^\n]{20,500})',
        full_text,
        re.I,
    )
    if not m_entry:
        m_entry = re.search(
            r'Entry requirements\s*[:\n]+\s*(?!(?:English proficiency|University preparation|Parents and families))([^\n]{30,500})',
            full_text,
            re.I,
        )
    if m_entry:
        academic_background_requirements = m_entry.group(1).strip()[:500]
        confidence['academic_background_requirements'] = Decimal('0.85')
    elif js_helpers.get('getCricos'):
        academic_background_requirements = f"CRICOS: {js_helpers['getCricos']}"
        confidence['academic_background_requirements'] = Decimal('0.70')

    # Low-confidence heuristic check: if page says "indicative" or "estimated" near fee
    if tuition_fee is not None and re.search(r'indicative|estimated\s+only|subject\s+to\s+change', full_text, re.I):
        if confidence.get('tuition_fee', Decimal('0.90')) < Decimal('0.95'):
            confidence['tuition_fee'] = Decimal('0.70')
            warnings.append('Tuition fee marked indicative/estimated (low confidence).')

    # PTE Academic overall score & MOI policy (extracted only when explicitly published)
    min_pte_overall = None
    min_pte_band_notes = ''
    m_pte = re.search(
        r'PTE(?:\s*Academic)?(?:[^0-9\n]|\n(?!\n)){0,35}(?:at\s+least\s+|overall(?:\s*score)?(?:\s*of)?\s*)?(?<!\d)([3-8][0-9]|90)(?!\d)',
        full_text,
        re.I,
    )
    if m_pte:
        try:
            pte_val = int(m_pte.group(1))
            if 36 <= pte_val <= 90:
                min_pte_overall = pte_val
                confidence['min_pte_overall'] = Decimal('0.88')
        except ValueError:
            pass

    moi_policy = Course.MOI_UNAVAILABLE
    moi_notes = ''
    if re.search(r'\bMOI\b|medium of instruction', full_text, re.I):
        if re.search(r'(?:MOI|medium of instruction)[^\n]{0,60}(?:not accepted|is not accepted)', full_text, re.I):
            moi_policy = Course.MOI_NOT_ACCEPTED
            confidence['moi_policy'] = Decimal('0.86')
        elif re.search(r'(?:MOI|medium of instruction)[^\n]{0,60}(?:conditional|depends on|may be accepted)', full_text, re.I):
            moi_policy = Course.MOI_CONDITIONAL
            confidence['moi_policy'] = Decimal('0.82')
        elif re.search(r'(?:MOI|medium of instruction)[^\n]{0,60}(?:accepted|waiver)', full_text, re.I):
            moi_policy = Course.MOI_ACCEPTED
            confidence['moi_policy'] = Decimal('0.85')

    faculty_department = ''
    m_fac = re.search(r'(?:Faculty|School|Department)\s*[:\n]+\s*([^\n]{3,120})', full_text, re.I)
    if m_fac:
        cand_fac = re.sub(r'\s+', ' ', m_fac.group(1)).strip()[:255]
        if is_valid_faculty_department(cand_fac):
            faculty_department = cand_fac
            confidence['faculty_department'] = Decimal('0.82')

    study_mode = ''
    m_mode = re.search(r'(?:Study mode|Delivery mode)\s*[:\n]+\s*([^\n]{3,80})', full_text, re.I)
    if m_mode:
        study_mode = m_mode.group(1).strip()[:100]
        confidence['study_mode'] = Decimal('0.85')

    application_deadline = ''
    m_dead = re.search(r'(?:Application deadline|Closing date)\s*[:\n]+\s*([^\n]{3,100})', full_text, re.I)
    if m_dead:
        application_deadline = m_dead.group(1).strip()[:120]
        confidence['application_deadline'] = Decimal('0.84')

    # Scholarship details
    scholarship_details = ''
    m_schol = re.search(
        r'(?:International\s+Scholarships?|Course\s+Scholarships?)\s*[:\n]+\s*([^\n]{15,400})',
        full_text,
        re.I,
    )
    if m_schol:
        scholarship_details = m_schol.group(1).strip()[:400]
        confidence['scholarship_details'] = Decimal('0.86')

    if tuition_fee is None:
        warnings.append('International tuition fee not found; left blank.')
    if min_ielts_overall is None:
        warnings.append('IELTS overall requirement not found; left blank.')

    structured = AiAssistedExtractor.extract_structured_fields(
        full_text,
        _normalize_url(source_url),
        degree_level=degree_level,
    )
    teaching_language = structured.get('teaching_language') or verify_teaching_language_from_text(full_text)[0] or Course.TEACHING_LANG_UNKNOWN
    if teaching_language != Course.TEACHING_LANG_UNKNOWN:
        confidence['teaching_language'] = Decimal('0.88')
    if not initial_deposit and structured.get('initial_deposit'):
        initial_deposit = structured['initial_deposit'][:120]

    if structured.get('tuition'):
        t_obj = structured['tuition']
        f_type = t_obj.get('fee_type')
        if f_type in ('annual', 'first_year') and tuition_fee is None and t_obj.get('annual_fee') is not None:
            tuition_fee = t_obj['annual_fee']
            currency = t_obj['currency'] or currency
            tuition_academic_year = t_obj['academic_year'] or tuition_academic_year
            tuition_fee_period = t_obj['fee_unit'] or tuition_fee_period
            confidence['tuition_fee'] = Decimal('0.88')
        elif f_type == 'per_semester' and semester_tuition_fee is None and (t_obj.get('semester_tuition_fee') or t_obj.get('raw_amount')):
            semester_tuition_fee = t_obj.get('semester_tuition_fee') or t_obj.get('raw_amount')
            currency = t_obj['currency'] or currency
            tuition_academic_year = t_obj['academic_year'] or tuition_academic_year
            if not tuition_fee_period:
                tuition_fee_period = 'per semester'
            confidence['semester_tuition_fee'] = Decimal('0.88')
        elif f_type == 'total' and total_program_fee is None and (t_obj.get('total_program_fee') or t_obj.get('raw_amount')):
            total_program_fee = t_obj.get('total_program_fee') or t_obj.get('raw_amount')
            currency = t_obj['currency'] or currency
            tuition_academic_year = t_obj['academic_year'] or tuition_academic_year
            if not tuition_fee_period:
                tuition_fee_period = 'total program'
            confidence['total_program_fee'] = Decimal('0.88')
        if currency:
            confidence['currency'] = Decimal('0.88')
        if tuition_fee_period:
            confidence['tuition_fee_period'] = Decimal('0.86')
    per_credit_fee = ''
    if structured.get('tuition') and structured['tuition'].get('fee_type') == 'per_credit':
        t_obj = structured['tuition']
        if t_obj.get('raw_amount'):
            per_credit_fee = f"{t_obj.get('currency', '')} {t_obj['raw_amount']} per credit".strip()[:120]
    credit_requirements = (structured.get('credit_requirements') or '')[:120]
    toefl_requirement = (structured.get('toefl_requirement') or '')[:80]
    duolingo_requirement = (structured.get('duolingo_requirement') or '')[:80]
    topik_requirement = (structured.get('topik_requirement') or '')[:80]
    application_fee = (structured.get('application_fee') or '')[:120]
    if min_ielts_overall is None:
        for eng in structured.get('english') or []:
            if eng['test_type'] == 'IELTS' and eng.get('minimum_overall_score') is not None:
                min_ielts_overall = eng['minimum_overall_score']
                confidence['min_ielts_overall'] = Decimal('0.88')
                if eng.get('band_min') is not None and min_ielts_listening is None:
                    min_ielts_listening = min_ielts_reading = min_ielts_writing = min_ielts_speaking = eng['band_min']
                break
    if min_pte_overall is None:
        for eng in structured.get('english') or []:
            if eng['test_type'] == 'PTE' and eng.get('minimum_overall_score') is not None:
                min_pte_overall = int(eng['minimum_overall_score'])
                confidence['min_pte_overall'] = Decimal('0.88')
                break
    if moi_policy == Course.MOI_UNAVAILABLE and structured.get('moi'):
        moi_policy = structured['moi']['policy']
        moi_notes = structured['moi'].get('conditions', '')[:300]
        confidence['moi_policy'] = Decimal('0.85')
    if not faculty_department and structured.get('faculty_department'):
        if is_valid_faculty_department(structured['faculty_department']):
            faculty_department = structured['faculty_department']
            confidence['faculty_department'] = Decimal('0.84')
    if structured.get('intake'):
        if not duration and structured['intake'].get('duration'):
            duration = structured['intake']['duration']
            confidence['duration'] = Decimal('0.86')
        if not intake and structured['intake'].get('intake'):
            intake = structured['intake']['intake']
            confidence['intake'] = Decimal('0.85')

    return {
        'name': course_name[:255],
        'program_code': program_code[:64],
        'degree_level': degree_level,
        'faculty_department': faculty_department,
        'study_mode': study_mode,
        'teaching_language': teaching_language,
        'tuition_fee': tuition_fee,
        'semester_tuition_fee': semester_tuition_fee,
        'currency': currency[:10],
        'tuition_academic_year': tuition_academic_year[:32],
        'tuition_fee_period': tuition_fee_period[:40],
        'total_program_fee': total_program_fee,
        'per_credit_fee': per_credit_fee,
        'application_fee': application_fee,
        'initial_deposit': initial_deposit,
        'credit_requirements': credit_requirements,
        'toefl_requirement': toefl_requirement,
        'duolingo_requirement': duolingo_requirement,
        'topik_requirement': topik_requirement,
        'additional_mandatory_fees': '',
        'duration': duration[:100],
        'campus': campus[:255],
        'intake': intake[:120],
        'application_opening_date': '',
        'application_deadline': application_deadline,
        'min_ielts_overall': min_ielts_overall,
        'min_ielts_listening': min_ielts_listening,
        'min_ielts_reading': min_ielts_reading,
        'min_ielts_writing': min_ielts_writing,
        'min_ielts_speaking': min_ielts_speaking,
        'min_pte_overall': min_pte_overall,
        'min_pte_band_notes': min_pte_band_notes,
        'moi_policy': moi_policy,
        'moi_notes': moi_notes,
        'min_ssc_gpa': None,
        'min_hsc_gpa': None,
        'min_bachelor_cgpa': None,
        'min_gpa_cgpa': min_gpa_cgpa,
        'grading_scale': grading_scale[:60],
        'academic_background_requirements': strip_scraped_boilerplate(academic_background_requirements),
        'subject_prerequisites': '',
        'additional_requirements': '',
        'scholarship_details': strip_scraped_boilerplate(scholarship_details),
        'official_source_url': _clamp_source_url(source_url),
        '_confidence': confidence,
        '_structured': structured,
        '_raw_text_excerpt': full_text[:1500],
    }, '', warnings


def resolve_field_policy(course, field_name, sync_settings=None):
    """
    Resolve effective update policy with strict precedence:
    course+field > course default > university+field > university default > country default > global+field > global default.
    """
    if sync_settings is None:
        sync_settings = SyncSettings.get_solo()

    course_field_rule = FieldSyncPolicy.objects.filter(
        course=course,
        field_name=field_name,
    ).first()
    if course_field_rule:
        return course_field_rule.policy, 'Course-level field policy'

    if course.sync_update_policy:
        return course.sync_update_policy, 'Course-level default policy'

    uni_field_rule = FieldSyncPolicy.objects.filter(
        university=course.university,
        course__isnull=True,
        field_name=field_name,
    ).first()
    if uni_field_rule:
        return uni_field_rule.policy, 'University-level field policy'

    if course.university.sync_update_policy:
        return course.university.sync_update_policy, 'University-level default policy'

    if getattr(course.university, 'country_id', None) and getattr(course.university.country, 'sync_update_policy', ''):
        return course.university.country.sync_update_policy, 'Country-level default policy'

    global_field_rule = FieldSyncPolicy.objects.filter(
        university__isnull=True,
        course__isnull=True,
        field_name=field_name,
    ).first()
    if global_field_rule:
        return global_field_rule.policy, 'Global field policy'

    return sync_settings.default_update_policy, 'Global default policy'


def _classify_link_priority(url, link_dict):
    lower = url.lower()
    if any(skip in lower for skip in SKIP_URL_SUBSTRINGS):
        return None
    link_txt = (link_dict.get('text') or '').strip()
    link_low = link_txt.lower()
    # Check catalogue / directory / A-Z index indicators BEFORE generic program URL heuristic
    lower_no_slash = lower.rstrip('/')
    if (
        'study-areas' in lower
        or 'find-a-course' in lower
        or 'course-finder' in lower
        or 'list/basic' in lower_no_slash
        or lower_no_slash.endswith('/basic')
        or lower_no_slash.endswith('/list')
        or re.search(r'/(?:courses|programs|programmes)/20[2-3][0-9]$', lower_no_slash)
        or 'simple a-z' in link_low
        or 'page=' in lower
        or link_dict.get('rel') == 'next'
    ):
        return 'catalogue'
    if re.search(r'/course/(?:undergraduate|postgraduate|honours)/[a-z0-9\-]+$', lower):
        return 'program'
    if re.search(r'/(?:courses|programs|programmes|degrees)/[a-z0-9\-/]{4,}$', lower):
        return 'program'
    if any(k in link_low for k in ('bachelor of ', 'master of ', 'msc ', 'bsc ', 'mba ', 'mscac')) and len(link_low) < 130:
        return 'program'
    if 8 <= len(link_txt) <= 130:
        deg, _ = classify_degree_level(link_txt, url)
        if deg in (Course.DEGREE_BACHELORS, Course.DEGREE_MASTERS):
            return 'program'
    if '.ac.kr' in lower and any(w in link_low for w in ('schools &', 'department', 'academics', 'undergraduate', 'postgraduate', 'graduate', 'admission guide', 'curriculum', 'majors')):
        if not any(b in lower for b in ('overseas-dispatch', 'exchange', 'outbound')):
            return 'catalogue'
    if any(kw in lower for kw in CATALOGUE_LINK_KEYWORDS):
        return 'catalogue'
    return None


def _seed_urls_from_sitemap(seed_url, fetcher, robot_parser, limit=30):
    """Extract course/program candidate URLs from robots.txt Sitemap directives and XML sitemaps."""
    parsed = urlparse(seed_url)
    base_origin = f'{parsed.scheme}://{parsed.netloc}'
    sitemap_candidates = []
    robots_res = fetcher(f'{base_origin}/robots.txt')
    if robots_res and robots_res.status == 200 and robots_res.body:
        for sm_line in re.findall(r'^Sitemap:\s*(https?://\S+)', robots_res.body, re.I | re.M):
            sm_clean = sm_line.strip()
            if _same_domain(sm_clean, seed_url) and sm_clean not in sitemap_candidates:
                sitemap_candidates.append(sm_clean)
    for fallback_sm in (f'{base_origin}/sitemap.xml', f'{base_origin}/sitemap_index.xml'):
        if fallback_sm not in sitemap_candidates:
            sitemap_candidates.append(fallback_sm)
    out = []
    seen = set()

    def _collect_from_xml(xml_url, allow_nested=True):
        if len(out) >= limit:
            return
        if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, xml_url):
            return
        res = fetcher(xml_url)
        if res.status != 200 or not res.body or '<loc>' not in res.body.lower():
            return
        locs = re.findall(r'<loc>\s*(https?://[^<\s]+)\s*</loc>', res.body, re.I)
        if allow_nested and '<sitemapindex' in res.body.lower():
            child_maps = [
                loc for loc in locs
                if any(k in loc.lower() for k in ('course', 'program', 'study', 'degree', 'postgraduate', 'undergraduate'))
            ][:3]
            if not child_maps:
                child_maps = locs[:2]
            for cm in child_maps:
                _collect_from_xml(cm, allow_nested=False)
            return

        for loc in locs:
            norm = _normalize_url(loc)
            if not norm or norm in seen or not _same_domain(norm, seed_url):
                continue
            low = norm.lower()
            if any(skip in low for skip in SKIP_URL_SUBSTRINGS):
                continue
            if any(
                k in low
                for k in (
                    '/course/',
                    '/courses/',
                    '/program/',
                    '/programs/',
                    '/programmes/',
                    '/degrees/',
                    'bachelor',
                    'master',
                )
            ):
                seen.add(norm)
                out.append(norm)
                if len(out) >= limit:
                    break

    for sm_url in sitemap_candidates:
        _collect_from_xml(sm_url, allow_nested=True)
        if out:
            break
    return out


def _is_noisy_catalogue_url(url):
    lower = (url or '').lower()
    return any(tok in lower for tok in NOISY_CATALOGUE_SUBSTRINGS)


def discover_catalogue_url(university, fetcher, robot_parser):
    """
    Return university.course_catalogue_url (unless stale/noisy) or discover it from
    official website navigation, also populating undergrad_catalogue_url / postgrad_catalogue_url.
    """
    if (
        university.course_catalogue_url
        and not _is_noisy_catalogue_url(university.course_catalogue_url)
        and _normalize_url(university.course_catalogue_url) != _normalize_url(university.official_website)
    ):
        return _normalize_url(university.course_catalogue_url), None

    site_url = _normalize_url(university.official_website)
    if not site_url:
        return '', 'University has no Official Website or Course Catalogue URL.'

    if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, site_url):
        return '', 'Official website root is disallowed by robots.txt.'

    res = fetcher(site_url)
    blocked = _is_blocked_or_captcha(res)
    is_kr = (getattr(getattr(university, 'country', None), 'name', '') == 'South Korea') or site_url.endswith('.kr') or '.ac.kr/' in site_url
    if (blocked or res.status != 200 or not res.body) and is_kr:
        # Try permitted English/International official subdomains on the same registrable domain
        reg_dom = registrable_domain(site_url)
        for prefix in ('oia', 'en', 'eng', 'admission', 'admissions', 'international'):
            alt_u = f'https://{prefix}.{reg_dom}/'
            if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, alt_u):
                continue
            alt_res = fetcher(alt_u)
            if alt_res.status == 200 and alt_res.body and not _is_blocked_or_captcha(alt_res):
                res = alt_res
                blocked = ''
                site_url = _normalize_url(alt_res.url or alt_u)
                break
    if blocked:
        return '', f'Blocked while checking official website: {blocked}'
    if res.status != 200 or not res.body:
        return '', f'Could not load official website (HTTP {res.status}: {res.error}).'

    parser = _SimplePageParser()
    parser.feed(res.body)
    parser.close()

    # If Korean homepage is a tiny JS shell or has very few English academic links, also inspect on-domain English/OIA portal
    if is_kr and (len(res.body) < 8000 or not any(
        k in ' '.join((lk.get('text') or '') for lk in parser.links).lower()
        for k in ('admission', 'undergraduate', 'graduate', 'academics', 'tuition', 'program')
    )):
        reg_dom = registrable_domain(site_url)
        for sub_cand in (
            f'https://oia.{reg_dom}/',
            f'https://admission.{reg_dom}/',
            f'https://admissions.{reg_dom}/',
            f'https://graduate.{reg_dom}/',
            f'https://en.{reg_dom}/',
            f'https://eng.{reg_dom}/',
            f"{site_url.rstrip('/')}/en/",
            f"{site_url.rstrip('/')}/eng/",
            f"{site_url.rstrip('/')}/english/",
            f"{site_url.rstrip('/')}/global/",
        ):
            sub_res = fetcher(sub_cand)
            if sub_res.status == 200 and '<a ' in (sub_res.body or '').lower() and not _is_blocked_or_captcha(sub_res):
                sub_p = _SimplePageParser()
                try:
                    sub_p.feed(sub_res.body)
                    sub_p.close()
                    parser.links.extend(sub_p.links)
                    res = sub_res
                    site_url = _normalize_url(sub_res.url or sub_cand)
                    break
                except Exception:
                    pass

    best_score = -1
    best_url = ''
    best_ug_score = 0
    best_ug_url = ''
    best_pg_score = 0
    best_pg_url = ''

    for link in parser.links:
        abs_url = _normalize_url(urljoin(res.url or site_url, link['href']))
        if not abs_url or not _same_domain(abs_url, site_url):
            continue
        lower = abs_url.lower()
        if any(skip in lower for skip in SKIP_URL_SUBSTRINGS) or _is_noisy_catalogue_url(lower):
            continue
        if any(trap in lower for trap in ('overseas-dispatch', 'outbound', 'exchange-program', 'incoming-exchange', 'visiting-student')):
            continue
        txt_low = (link.get('text') or '').lower()

        score = 0
        sub_host = (urlparse(abs_url).hostname or '').lower()
        if sub_host.startswith(('study.', 'courses.', 'future.', 'program', 'admissions.', 'admission.', 'oia.', 'en.', 'eng.')):
            score += 12
        if any(p in lower for p in ('/study/courses', '/course-finder', '/find-a-course', '/study-options/programs', '/academics/undergraduate-programs', '/academics/graduate-programs', '/study/masters/courses/list', '/study/undergraduate/courses', '/en/', '/eng/', '/english/')):
            score += 14
        elif lower.endswith('/courses') or lower.endswith('/programs') or lower.endswith('/programmes') or lower.endswith('/degrees'):
            score += 12
        if any(kw in lower for kw in CATALOGUE_LINK_KEYWORDS):
            score += 5
        if link.get('in_nav'):
            score += 4
        if any(w in txt_low for w in ('courses', 'programs', 'programmes', 'degrees', 'find a course', 'course search', 'study options', 'academics', 'departments', 'english', 'international admission')):
            score += 4
        elif 'course' in txt_low or 'program' in txt_low:
            score += 2
        if len(lower) > 110:
            score -= 4

        if ('undergraduate' in lower or 'bachelor' in lower or 'undergraduate' in txt_low) and any(k in lower or k in txt_low for k in ('course', 'program', 'degree', 'study')):
            if score > best_ug_score:
                best_ug_score = score
                best_ug_url = abs_url
        if any(k in lower or k in txt_low for k in ('postgraduate', 'masters', 'master', 'graduate-programs', 'sgs')) and any(k in lower or k in txt_low for k in ('course', 'program', 'degree', 'taught', 'study')):
            if score > best_pg_score:
                best_pg_score = score
                best_pg_url = abs_url

        if score > best_score:
            best_score = score
            best_url = abs_url

    cat_updates = []
    if best_ug_url and not university.undergrad_catalogue_url:
        university.undergrad_catalogue_url = best_ug_url[:500]
        cat_updates.append('undergrad_catalogue_url')
    if best_pg_url and not university.postgrad_catalogue_url:
        university.postgrad_catalogue_url = best_pg_url[:500]
        cat_updates.append('postgrad_catalogue_url')
    if cat_updates:
        university.save(update_fields=cat_updates)

    if best_url and best_score > 0:
        return best_url, None
    return site_url, None


def _enrich_university_linked_policies(university, fetcher, robot_parser, visited):
    """Fetch verified university-level English/Bangladesh/Tuition/Scholarship pages & PDFs once to store institutional policy evidence."""
    from .models import Scholarship
    from .services.policy_engine import discover_and_sync_university_policies

    discover_and_sync_university_policies(university, fetcher=fetcher, max_pages=8)

    candidates = [
        ('english', getattr(university, 'english_page_url', '')),
        ('bangladesh', getattr(university, 'bangladesh_requirements_url', '')),
        ('tuition', getattr(university, 'tuition_page_url', '')),
        ('scholarship', getattr(university, 'scholarship_page_url', '')),
        ('admission', getattr(university, 'admission_website', '')),
        ('international', getattr(university, 'international_page_url', '')),
    ]
    now = timezone.now()
    for kind, raw_url in candidates:
        norm = _normalize_url(raw_url)
        if not norm or norm in visited or not _same_domain(norm, university.official_website or norm):
            continue
        if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, norm):
            continue
        visited.add(norm)
        res = fetch_with_retry(fetcher, norm, max_retries=1, backoff_seconds=0.0)
        if res.status != 200 or not res.body or _is_blocked_or_captcha(res):
            continue

        is_pdf = 'application/pdf' in (res.content_type or '').lower() or norm.lower().endswith('.pdf')
        pdf_links = []
        if is_pdf:
            text = re.sub(r'\s+', ' ', res.body or '').strip()
            text_lines = [ln.strip() for ln in (res.body or '').splitlines() if ln.strip()]
        else:
            parser = _SimplePageParser()
            try:
                parser.feed(res.body)
                parser.close()
            except Exception:
                continue
            text_lines = parser.text_chunks
            text = '\n'.join(_clean_lines(parser.text_chunks))
            for lk in parser.links:
                href = (lk.get('href') or '').strip()
                if '.pdf' in href.lower():
                    pdf_u = _normalize_url(urljoin(res.url or norm, href))
                    if pdf_u and pdf_u not in visited and _same_domain(pdf_u, norm):
                        if any(k in (pdf_u + ' ' + (lk.get('text') or '')).lower() for k in (
                            'tuition', 'fee', 'bangladesh', 'entry', 'requirement', 'ielts',
                            'handbook', 'prospectus', 'admission', 'guide', 'guideline', '_attach',
                            'english', 'international', '모집요강', '입학',
                        )):
                            pdf_links.append((kind, pdf_u))

        for extra_kind, extra_pdf in pdf_links[:2]:
            if extra_pdf not in visited and (not robot_parser or robot_parser.can_fetch(DEFAULT_USER_AGENT, extra_pdf)):
                visited.add(extra_pdf)
                pdf_res = fetch_with_retry(fetcher, extra_pdf, max_retries=1, backoff_seconds=0.0)
                if pdf_res.status == 200 and pdf_res.body:
                    text = f"{text}\n{pdf_res.body.strip()}".strip()

        if not text:
            continue
        structured = AiAssistedExtractor.extract_structured_fields(text[:24000], norm)
        if kind in ('english', 'bangladesh', 'admission', 'international'):
            for eng in structured.get('english') or []:
                if eng.get('minimum_overall_score') is not None:
                    EnglishRequirement.objects.update_or_create(
                        course=None,
                        university=university,
                        test_type=eng['test_type'],
                        defaults={
                            'test_variant': 'IELTS Academic' if eng['test_type'] == 'IELTS' else 'PTE Academic',
                            'minimum_overall_score': eng['minimum_overall_score'],
                            'official_source_url': norm[:500],
                            'verification_status': 'VERIFIED',
                            'last_verified_at': now,
                        },
                    )
            if structured.get('moi'):
                moi = structured['moi']
                MoiPolicy.objects.update_or_create(
                    course=None,
                    university=university,
                    applicant_country='Bangladesh',
                    defaults={
                        'accepted': moi['policy'] in (Course.MOI_ACCEPTED, Course.MOI_CONDITIONAL),
                        'moi_status': (
                            MoiPolicy.STATE_EXPLICITLY_ACCEPTED if moi['policy'] == Course.MOI_ACCEPTED
                            else (MoiPolicy.STATE_ACCEPTED_CONDITIONAL if moi['policy'] == Course.MOI_CONDITIONAL else MoiPolicy.STATE_EXPLICITLY_NOT_ACCEPTED)
                        ),
                        'conditions': moi.get('conditions', '')[:400],
                        'official_source_url': norm[:500],
                        'verification_status': 'VERIFIED',
                        'last_verified_at': now,
                    },
                )
            acad = structured.get('academic') or {}
            m_hsc = re.search(r'(?:HSC|Higher Secondary Certificate)[^\n.]{0,120}?([0-5](?:\.[0-9]{1,2})?)', text, re.I)
            m_b_yr = re.search(r'(?:four[\s-]year|4[\s-]year|three[\s-]year|3[\s-]year)\s+Bachelor[^\n.]{0,140}', text, re.I)
            bd_text_evidence = (acad.get('supporting_text') or '').strip()
            has_genuine_bd = bool(
                m_hsc
                or m_b_yr
                or (
                    re.search(r'\b(bangladesh|hsc|ssc|higher\s+secondary\s+certificate)\b', bd_text_evidence, re.I)
                    and re.search(r'\b(gpa|cgpa|division|%|honours|bachelor|equivalent|year|grade)\b', bd_text_evidence, re.I)
                    and not re.search(r'discontinue\s+programmes|sat/act', bd_text_evidence, re.I)
                )
            )
            if kind == 'bangladesh' and has_genuine_bd:
                bd_courses = list(university.courses.filter(is_active=True, is_approved=True).order_by('id')[:25])
                for c_obj in bd_courses:
                    q_gpa = acad.get('minimum_gpa')
                    q_scale = acad.get('maximum_gpa_scale')
                    q_text = bd_text_evidence or text[:400]
                    if c_obj.degree_level == Course.DEGREE_BACHELORS and m_hsc:
                        try:
                            q_gpa = Decimal(m_hsc.group(1)).quantize(Decimal('0.01'))
                            q_scale = Decimal('5.00')
                            q_text = m_hsc.group(0).strip()
                        except InvalidOperation:
                            pass
                    elif c_obj.degree_level == Course.DEGREE_MASTERS and m_b_yr:
                        q_text = m_b_yr.group(0).strip()
                    AcademicRequirement.objects.update_or_create(
                        course=c_obj,
                        applicant_country='Bangladesh',
                        defaults={
                            'qualification_level': c_obj.degree_level,
                            'minimum_gpa': q_gpa,
                            'maximum_gpa_scale': q_scale,
                            'supporting_text': q_text[:500],
                            'official_source_url': norm[:500],
                            'verification_status': 'VERIFIED',
                            'last_verified_at': now,
                        },
                    )
        elif kind in ('tuition', 'admission') and structured.get('tuition') and structured['tuition'].get('fee_type') in ('annual', 'first_year', 'total', 'per_semester'):
            t_info = structured['tuition']
            for c_obj in university.courses.filter(is_active=True, is_approved=True, tuition_fee__isnull=True, total_program_fee__isnull=True)[:15]:
                if resolve_field_policy(c_obj, 'tuition_fee')[0] == POLICY_LOCKED:
                    continue
                if t_info.get('currency'):
                    TuitionFee.objects.update_or_create(
                        course=c_obj,
                        applicant_category='International',
                        fee_type=t_info.get('fee_type') or 'unspecified',
                        defaults={
                            'currency': t_info['currency'],
                            'annual_fee': t_info.get('annual_fee'),
                            'total_program_fee': t_info.get('total_program_fee'),
                            'fee_unit': t_info.get('fee_unit') or '',
                            'academic_year': t_info.get('academic_year') or '',
                            'official_source_url': norm[:500],
                            'supporting_text': t_info.get('supporting_text', '')[:500],
                            'verification_status': 'VERIFIED',
                            'last_verified_at': now,
                        },
                    )
        elif kind == 'scholarship' and re.search(r'scholarship|bursary|tuition fee discount|merit award', text, re.I):
            clean_schol_lines = [
                strip_scraped_boilerplate(ln) for ln in text_lines
                if len(ln.strip()) > 35 and is_clean_scholarship_text(ln)
            ]
            focused = next((ln for ln in clean_schol_lines if ln), '')
            if focused:
                Scholarship.objects.update_or_create(
                    university=university,
                    course=None,
                    name=f'{university.name} International Scholarships'[:255],
                    defaults={
                        'eligibility_criteria': focused[:500],
                        'official_website': norm[:500],
                        'verification_status': 'VERIFIED',
                        'verification_date': date.today(),
                    },
                )


def quarantine_invalid_courses(apply=True):
    """
    Detect non-degree/administrative/promo records inside active Courses and move them
    to Admin Review Queue (is_approved=False + pending CourseSyncDraft) without deleting data.
    """
    flagged = []
    for c in Course.objects.filter(is_active=True, is_approved=True, is_duplicate_merged=False).select_related('university'):
        is_valid, reason = validate_academic_program(
            c.name,
            source_url=c.official_source_url,
            program_code=c.program_code,
            overview=c.course_overview,
        )
        if not is_valid:
            flagged.append((c, reason))

    if apply and flagged:
        with transaction.atomic():
            for c, reason in flagged:
                if any(resolve_field_policy(c, f)[0] == POLICY_LOCKED for f in ('name', 'is_approved')):
                    continue
                c.is_approved = False
                c.save(update_fields=['is_approved', 'updated_at'])
                CourseSyncDraft.objects.get_or_create(
                    university=c.university,
                    target_course=c,
                    status=CourseSyncDraft.STATUS_PENDING,
                    defaults={
                        'draft_type': CourseSyncDraft.TYPE_PROPOSED_UPDATE,
                        'name': c.name,
                        'program_code': c.program_code,
                        'degree_level': c.degree_level,
                        'official_source_url': c.official_source_url,
                        'diff_summary': f'Flagged for admin review (non-academic / suspicious program): {reason}'[:500],
                    },
                )
    return {
        'flagged_count': len(flagged),
        'examples': [
            {'id': c.pk, 'university': c.university.name, 'name': c.name, 'reason': reason}
            for c, reason in flagged[:20]
        ],
    }


def cleanup_noisy_scholarships(apply=True):
    """Deactivate Scholarship entries polluted with website navigation/footer chrome without deleting rows."""
    from .models import Scholarship

    noisy_schols = []
    for s in Scholarship.objects.filter(is_active=True).select_related('university'):
        combined = ' '.join(filter(None, [s.eligibility_criteria, s.benefits]))
        if SCHOLARSHIP_NOISE_RE.search(combined) or (combined and not is_clean_scholarship_text(combined) and len(combined) > 80):
            noisy_schols.append(s)

    noisy_courses = []
    for c in Course.objects.filter(is_active=True, is_duplicate_merged=False).exclude(scholarship_details='').only('id', 'scholarship_details'):
        if SCHOLARSHIP_NOISE_RE.search(c.scholarship_details or ''):
            noisy_courses.append(c)

    if apply:
        with transaction.atomic():
            if noisy_schols:
                Scholarship.objects.filter(pk__in=[s.pk for s in noisy_schols]).update(
                    is_active=False,
                    verification_status='NEEDS_REVIEW',
                )
            for c in noisy_courses:
                c.scholarship_details = ''
                c.save(update_fields=['scholarship_details', 'updated_at'])

    return {
        'deactivated_scholarships': len(noisy_schols),
        'cleaned_course_scholarship_details': len(noisy_courses),
    }


FACULTY_NOISE_RE = re.compile(
    r'\b(?:fees?\s+and\s+scholarships?|scholarships?|tuition|skip\s+to|toggle\s+navigation|'
    r'about\s+us|contact\s+us|our\s+donors|prizes|cookie|privacy\s+policy|login|portal|'
    r'you\s+can\'?t\s+apply|you\s+may\s+need|you\'?ll\s+also|this\s+module|would\s+usually|'
    r'how\s+to\s+apply|click\s+here|read\s+more|find\s+out\s+more|intensive\s+school|'
    r'undergraduate|postgraduate|international\s+students?|course\s+overview|entry\s+requirements?)\b',
    re.I,
)


def is_valid_faculty_department(value):
    """Reject navigation links, fee/scholarship headings, and narrative sentences stored as department."""
    text = re.sub(r'\s+', ' ', (value or '')).strip()
    if len(text) < 3 or len(text) > 110:
        return False
    if FACULTY_NOISE_RE.search(text):
        return False
    if re.search(r'[.!?].{10,}', text):
        return False
    return bool(re.search(r'[A-Za-z]{3,}', text))


def cleanup_noisy_faculty_departments(apply=True):
    """Clear polluted non-department strings from Course.faculty_department without deleting rows."""
    flagged = []
    for c in (
        Course.objects.filter(is_active=True, is_duplicate_merged=False)
        .exclude(faculty_department='')
        .only('id', 'university_id', 'name', 'faculty_department')
    ):
        if not is_valid_faculty_department(c.faculty_department):
            flagged.append(c)

    if apply and flagged:
        with transaction.atomic():
            for c in flagged:
                c.faculty_department = ''
                c.save(update_fields=['faculty_department', 'updated_at'])

    return {
        'cleaned_faculty_departments': len(flagged),
        'examples': [{'id': c.pk, 'name': c.name, 'old_faculty': c.faculty_department} for c in flagged[:15]],
    }


def _find_matching_course(university, extracted):
    src_url = extracted['official_source_url']
    degree_level = extracted['degree_level']
    code = extracted['program_code']
    name = extracted['name']
    from_listing = bool(extracted.get('_from_listing'))

    qs = Course.objects.filter(university=university, degree_level=degree_level)
    if code:
        by_code = qs.filter(program_code__iexact=code).first()
        if by_code:
            return by_code
    if name:
        by_name = qs.filter(name__iexact=name).first()
        if by_name:
            return by_name
    if src_url and not from_listing:
        by_url = qs.filter(official_source_url__iexact=src_url).first()
        if by_url and (not name or by_url.name.lower() == name.lower() or qs.filter(official_source_url__iexact=src_url).count() == 1):
            return by_url
    from core.services.course_deduplication import find_existing_course_duplicate
    return find_existing_course_duplicate(
        university,
        degree_level,
        name,
        program_code=code,
        source_url='' if from_listing else src_url,
    )


COUNTRY_EXPECTED_CURRENCIES = {
    'Australia': ('AUD', 'USD'),
    'United Kingdom': ('GBP', 'USD'),
    'Canada': ('CAD', 'USD'),
    'New Zealand': ('NZD', 'USD'),
    'Malaysia': ('MYR', 'USD'),
    'South Korea': ('KRW', 'USD'),
}


def validate_and_classify_course_data(university, extracted):
    """
    Validate extracted course data (currency, fee period, year/deadline currency, title, source URL)
    and classify into the 6 verification statuses without auto-publishing conflicts.
    Returns (verification_status, conflicts_list, extra_warnings).
    """
    conflicts = []
    extra_warnings = []
    country_name = getattr(getattr(university, 'country', None), 'name', '')
    cur = (extracted.get('currency') or '').strip().upper()
    fee = extracted.get('tuition_fee')
    fee_period = (extracted.get('tuition_fee_period') or '').strip()
    yr = (extracted.get('tuition_academic_year') or '').strip()
    src_url = (extracted.get('official_source_url') or '').strip()
    uni_site = (getattr(university, 'official_website', '') or '').strip()

    expected_curs = COUNTRY_EXPECTED_CURRENCIES.get(country_name)
    if cur and expected_curs and cur not in expected_curs:
        conflicts.append(f"Currency '{cur}' does not match expected currencies {expected_curs} for {country_name}.")
    if fee is not None and not fee_period:
        extra_warnings.append('Tuition fee period is unspecified; left blank without assuming per year.')

    current_year = date.today().year
    is_outdated = False
    if yr:
        yrs = [int(y) for y in re.findall(r'20\d{2}', yr)]
        if yrs and max(yrs) < current_year - 1:
            is_outdated = True
            extra_warnings.append(f'Academic year {yr} appears outdated (< {current_year - 1}).')

    if uni_site and src_url and not _same_domain(src_url, uni_site):
        conflicts.append(f"Source URL '{src_url}' differs from university official domain '{uni_site}'.")

    valid_title, title_reason = validate_academic_program(
        extracted.get('name', ''),
        source_url=src_url,
        program_code=extracted.get('program_code', ''),
    )
    if not valid_title:
        conflicts.append(title_reason)

    if conflicts:
        return Course.VERIF_CONFLICTING, conflicts, extra_warnings
    if is_outdated:
        return Course.VERIF_OUTDATED, conflicts, extra_warnings

    has_tuition = fee is not None or extracted.get('total_program_fee') is not None
    has_eng = extracted.get('min_ielts_overall') is not None or extracted.get('min_pte_overall') is not None
    has_acad = bool(
        extracted.get('min_hsc_gpa') is not None
        or extracted.get('min_bachelor_cgpa') is not None
        or extracted.get('min_gpa_cgpa') is not None
        or extracted.get('academic_background_requirements')
    )
    has_intake_dur = bool(extracted.get('intake') or extracted.get('duration'))
    factual_groups = sum([has_tuition, has_eng, has_acad, has_intake_dur])

    if not src_url:
        return Course.VERIF_PENDING, conflicts, extra_warnings
    if factual_groups >= 2:
        return Course.VERIF_VERIFIED, conflicts, extra_warnings
    if factual_groups == 1:
        return Course.VERIF_PARTIAL, conflicts, extra_warnings
    return Course.VERIF_MISSING, conflicts, extra_warnings


def _to_str(val):
    return '' if val is None else str(val)


def _compute_diff_summary(existing_course, extracted):
    diffs = []
    for field in FACTUAL_COMPARE_FIELDS:
        new_val = extracted.get(field)
        if new_val is None or new_val == '':
            continue
        old_val = getattr(existing_course, field)
        if old_val != new_val:
            diffs.append(f"{field}: {old_val if old_val not in (None, '') else '(blank)'} -> {new_val}")
    return diffs


def _sync_normalized_course_records(university, course, extracted, res=None, changed_field_names=None):
    """Persist normalized source, hash/ETag, tuition, English, MOI, academic, and intake records."""
    now = timezone.now()
    src_url = extracted.get('official_source_url') or ''
    structured = extracted.get('_structured') or {}
    body_text = (res.body if res else '') or extracted.get('_raw_text_excerpt', '')
    curr_hash = hashlib.sha256(body_text.encode('utf-8', 'ignore')).hexdigest() if body_text else ''

    if src_url:
        prev_src = OfficialSource.objects.filter(university=university, source_url=src_url[:500]).first()
        prev_hash = prev_src.content_hash if prev_src else ''
        src_obj, _ = OfficialSource.objects.update_or_create(
            university=university,
            source_url=src_url[:500],
            defaults={
                'course': course,
                'source_type': 'course_page',
                'canonical_url': src_url[:500],
                'extracted_text_reference': extracted.get('_raw_text_excerpt', '')[:1000],
                'content_hash': curr_hash,
                'http_status': res.status if res else 200,
                'source_last_modified': (res.last_modified if res else '')[:120],
                'etag': (res.etag if res else '')[:160],
                'last_checked_at': now,
                'last_successful_fetch_at': now,
                'verification_status': 'VERIFIED',
                'error_message': '',
            },
        )
        SynchronizationJob.objects.create(
            university=university,
            source=src_obj,
            synchronization_type='automated_extraction',
            previous_content_hash=prev_hash,
            current_content_hash=curr_hash,
            change_detected=bool(prev_hash and curr_hash and prev_hash != curr_hash) or bool(changed_field_names),
            changed_fields=', '.join(changed_field_names or []),
            processing_status='completed',
            completed_at=now,
        )

    if course is None or not course.is_approved:
        return

    if course.tuition_fee is not None or course.total_program_fee is not None or course.semester_tuition_fee is not None or structured.get('tuition'):
        t_info = structured.get('tuition') or {}
        inferred_fee_type = t_info.get('fee_type') or (
            'total' if (course.total_program_fee is not None and course.tuition_fee is None)
            else ('per_semester' if (course.semester_tuition_fee is not None and course.tuition_fee is None)
            else ('first_year' if course.tuition_fee_period == 'first year'
            else ('annual' if course.tuition_fee is not None else 'unspecified')))
        )
        TuitionFee.objects.update_or_create(
            course=course,
            applicant_category='International',
            fee_type=inferred_fee_type,
            defaults={
                'currency': course.currency or t_info.get('currency', ''),
                'annual_fee': course.tuition_fee if course.tuition_fee is not None else t_info.get('annual_fee'),
                'total_program_fee': course.total_program_fee if course.total_program_fee is not None else t_info.get('total_program_fee'),
                'additional_fees': course.additional_mandatory_fees,
                'fee_unit': course.tuition_fee_period or t_info.get('fee_unit') or '',
                'academic_year': course.tuition_academic_year or t_info.get('academic_year', ''),
                'official_source_url': course.tuition_source_url or src_url[:500],
                'supporting_text': t_info.get('supporting_text', '')[:500],
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )

    if course.min_ielts_overall is not None:
        EnglishRequirement.objects.update_or_create(
            course=course,
            university=university,
            test_type='IELTS',
            defaults={
                'test_variant': course.ielts_test_type or 'IELTS Academic',
                'minimum_overall_score': course.min_ielts_overall,
                'listening_requirement': course.min_ielts_listening,
                'reading_requirement': course.min_ielts_reading,
                'writing_requirement': course.min_ielts_writing,
                'speaking_requirement': course.min_ielts_speaking,
                'official_source_url': course.english_requirements_source_url or src_url[:500],
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )

    if course.min_pte_overall is not None:
        EnglishRequirement.objects.update_or_create(
            course=course,
            university=university,
            test_type='PTE',
            defaults={
                'test_variant': 'PTE Academic',
                'minimum_overall_score': Decimal(str(course.min_pte_overall)),
                'other_requirements': course.min_pte_band_notes[:255],
                'official_source_url': course.english_requirements_source_url or src_url[:500],
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )

    if course.moi_policy and course.moi_policy != Course.MOI_UNAVAILABLE:
        moi_status_val = (
            MoiPolicy.STATE_EXPLICITLY_ACCEPTED if course.moi_policy == Course.MOI_ACCEPTED
            else (MoiPolicy.STATE_ACCEPTED_CONDITIONAL if course.moi_policy == Course.MOI_CONDITIONAL else MoiPolicy.STATE_EXPLICITLY_NOT_ACCEPTED)
        )
        MoiPolicy.objects.update_or_create(
            course=course,
            university=university,
            applicant_country='Bangladesh',
            defaults={
                'accepted': course.moi_policy in (Course.MOI_ACCEPTED, Course.MOI_CONDITIONAL),
                'moi_status': moi_status_val,
                'conditions': course.moi_notes,
                'official_source_url': course.moi_source_url or src_url[:500],
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )

    acad = structured.get('academic') or {}
    if (
        course.min_gpa_cgpa is not None
        or course.min_hsc_gpa is not None
        or course.min_bachelor_cgpa is not None
        or acad.get('supporting_text')
        or acad.get('accepted_disciplines')
        or acad.get('any_discipline')
        or acad.get('conversion_course')
        or course.academic_background_requirements
    ):
        AcademicRequirement.objects.update_or_create(
            course=course,
            applicant_country=acad.get('applicant_country') or 'International',
            defaults={
                'qualification_level': course.degree_level,
                'accepted_subjects': ', '.join(acad.get('accepted_disciplines') or [])[:500],
                'accepted_disciplines': list(acad.get('accepted_disciplines') or []),
                'related_disciplines': list(acad.get('related_disciplines') or []),
                'any_discipline': bool(acad.get('any_discipline')),
                'conversion_course': bool(acad.get('conversion_course')),
                'case_by_case': bool(acad.get('case_by_case')),
                'minimum_gpa': course.min_bachelor_cgpa or course.min_hsc_gpa or course.min_gpa_cgpa or acad.get('minimum_gpa'),
                'maximum_gpa_scale': acad.get('maximum_gpa_scale'),
                'prerequisite_requirements': course.subject_prerequisites or course.academic_background_requirements,
                'work_experience_requirement': (acad.get('work_experience') or '')[:255],
                'portfolio_requirement': (acad.get('portfolio_requirement') or '')[:255],
                'additional_requirements': course.additional_requirements,
                'official_source_url': course.entry_requirements_source_url or src_url[:500],
                'supporting_text': (acad.get('supporting_text') or course.academic_background_requirements or '')[:500],
                'rule_confidence': 'verified' if acad.get('supporting_text') else 'inferred_title',
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )

    provenance_fields = []
    if course.tuition_fee is not None:
        provenance_fields.append(('tuition_fee', f'{course.currency} {course.tuition_fee}', Decimal('0.90')))
    if course.min_ielts_overall is not None:
        provenance_fields.append(('min_ielts_overall', f'IELTS {course.min_ielts_overall}', Decimal('0.90')))
    if course.min_pte_overall is not None:
        provenance_fields.append(('min_pte_overall', f'PTE {course.min_pte_overall}', Decimal('0.90')))
    if acad.get('supporting_text') or course.academic_background_requirements:
        provenance_fields.append((
            'academic_requirements',
            (acad.get('supporting_text') or course.academic_background_requirements)[:350],
            Decimal('0.85'),
        ))
    if course.intake or course.duration:
        provenance_fields.append(('intake_duration', f'{course.intake} | {course.duration}', Decimal('0.85')))
    for p_field, p_excerpt, p_conf in provenance_fields:
        FieldProvenance.objects.update_or_create(
            course=course,
            university=university,
            field_name=p_field,
            defaults={
                'source_url': src_url[:500],
                'source_institution': university.name[:255],
                'source_document': src_url.rsplit('/', 1)[-1][:255] if '.pdf' in src_url.lower() else 'Official Webpage',
                'pdf_page_number': structured.get('pdf_page_number'),
                'applicable_year': (course.tuition_academic_year or course.academic_year or '')[:32],
                'applicable_intake': (course.intake or '')[:80],
                'source_section': 'Official Course Page',
                'extraction_method': (
                    'pdf_extractor' if '.pdf' in src_url.lower()
                    else ('json_ld_parser' if extracted.get('_confidence', {}).get('name') == Decimal('0.95') else 'structured_html_parser')
                ),
                'confidence_score': p_conf,
                'evidence_excerpt': str(p_excerpt)[:500],
                'verification_status': course.verification_status or 'VERIFIED',
                'last_verified_at': now,
            },
        )

    if course.intake or course.duration:
        CourseIntake.objects.update_or_create(
            course=course,
            intake_name=(course.intake or 'Standard Intake')[:120],
            defaults={
                'application_open_date': course.application_opening_date[:120],
                'application_deadline': course.application_deadline[:120],
                'duration_value': course.duration[:64],
                'study_mode': course.study_mode[:100],
                'official_source_url': src_url[:500],
                'verification_status': 'VERIFIED',
                'last_verified_at': now,
            },
        )


def _create_or_apply_field_changes(
    university,
    sync_run,
    extracted,
    warnings,
    existing_course=None,
    sync_settings=None,
    auto_publish=False,
    res=None,
):
    """
    - New discovered course: creates unapproved draft Course + pending CourseSyncDraft by default,
      or auto-publishes high-confidence official courses when auto_publish=True.
    - Existing approved course: checks field-level rules (AUTO_UPDATE / REQUIRE_APPROVAL / LOCKED)
      with confidence threshold; never overwrites LOCKED fields or low-confidence values.
    Returns (outcome, course_obj, auto_applied_fields_count, pending_fields_count).
    """
    if sync_settings is None:
        sync_settings = SyncSettings.get_solo()

    confidence_map = extracted.get('_confidence', {})
    is_valid_prog, invalid_prog_reason = validate_academic_program(
        extracted.get('name', ''),
        source_url=extracted.get('official_source_url', ''),
    )
    if not is_valid_prog:
        return SourceCheckLog.OUTCOME_SKIPPED, existing_course, 0, 0
    verif_status, conflicts, extra_warnings = validate_and_classify_course_data(university, extracted)
    all_warnings = list(warnings or []) + extra_warnings + conflicts

    with transaction.atomic():
        if existing_course is None:
            new_course_kwargs = {
                field_name: extracted[field_name]
                for field_name in FACTUAL_COMPARE_FIELDS
                if field_name in extracted
            }
            for extra_k in (
                'per_credit_fee',
                'application_fee',
                'credit_requirements',
                'toefl_requirement',
                'duolingo_requirement',
                'topik_requirement',
            ):
                if extracted.get(extra_k):
                    new_course_kwargs[extra_k] = extracted[extra_k]
            should_publish = bool(
                auto_publish
                and not conflicts
                and verif_status != Course.VERIF_OUTDATED
                and confidence_map.get('name', Decimal('0.00')) >= Decimal('0.80')
                and bool((extracted.get('official_source_url') or '').strip())
            )
            final_verif = verif_status if should_publish else (
                Course.VERIF_CONFLICTING if conflicts else Course.VERIF_PENDING
            )
            new_course = Course(
                university=university,
                official_course_name=extracted['name'][:255],
                is_approved=should_publish,
                is_active=should_publish,
                is_verified=should_publish,
                verification_status=final_verif,
                verification_date=date.today() if should_publish else None,
                is_demo=False,
                last_checked_at=timezone.now(),
                **new_course_kwargs,
            )
            new_course.full_clean()
            new_course.save()

            draft_kwargs = {
                k: extracted[k]
                for k in FACTUAL_COMPARE_FIELDS
                if k in extracted and hasattr(CourseSyncDraft, k)
            }
            CourseSyncDraft.objects.create(
                university=university,
                sync_run=sync_run,
                target_course=new_course,
                draft_type=CourseSyncDraft.TYPE_NEW_PROGRAM,
                status=CourseSyncDraft.STATUS_APPROVED if should_publish else CourseSyncDraft.STATUS_PENDING,
                extraction_warnings='\n'.join(all_warnings),
                **draft_kwargs,
            )
            _sync_normalized_course_records(university, new_course, extracted, res=res)
            return SourceCheckLog.OUTCOME_DRAFT_CREATED, new_course, 0, 0

        # Existing course found
        now = timezone.now()
        existing_course.last_checked_at = now
        existing_course.source_check_missing = False

        if not existing_course.is_approved:
            existing_course.save(update_fields=['last_checked_at', 'source_check_missing'])
            # Quarantined records must not be re-proposed unless fixed cleanly and unlocked
            was_quarantined = CourseChangeHistory.objects.filter(
                course=existing_course,
                field_name='is_approved',
                new_value='False',
            ).exists()
            if was_quarantined or non_program_reason(existing_course.name, existing_course.official_source_url):
                return SourceCheckLog.OUTCOME_SKIPPED, existing_course, 0, 0
            diffs = _compute_diff_summary(existing_course, extracted)
            if not diffs:
                return SourceCheckLog.OUTCOME_UNCHANGED, existing_course, 0, 0
            pending_draft = CourseSyncDraft.objects.filter(
                university=university,
                target_course=existing_course,
                status=CourseSyncDraft.STATUS_PENDING,
            ).first()
            diff_text = '\n'.join(diffs)
            if pending_draft:
                if pending_draft.diff_summary == diff_text:
                    return SourceCheckLog.OUTCOME_DUPLICATE, existing_course, 0, 0
                for f in FACTUAL_COMPARE_FIELDS:
                    if hasattr(pending_draft, f) and f in extracted:
                        setattr(pending_draft, f, extracted[f])
                pending_draft.sync_run = sync_run
                pending_draft.diff_summary = diff_text
                pending_draft.extraction_warnings = '\n'.join(warnings)
                pending_draft.save()
                return SourceCheckLog.OUTCOME_UPDATE_PROPOSED, existing_course, 0, len(diffs)
            draft_kwargs = {
                k: extracted[k]
                for k in FACTUAL_COMPARE_FIELDS
                if k in extracted and hasattr(CourseSyncDraft, k)
            }
            CourseSyncDraft.objects.create(
                university=university,
                sync_run=sync_run,
                target_course=existing_course,
                draft_type=CourseSyncDraft.TYPE_NEW_PROGRAM,
                status=CourseSyncDraft.STATUS_PENDING,
                diff_summary=diff_text,
                extraction_warnings='\n'.join(warnings),
                **draft_kwargs,
            )
            return SourceCheckLog.OUTCOME_UPDATE_PROPOSED, existing_course, 0, len(diffs)

        # Approved existing course: apply per-field update policies!
        auto_applied = 0
        pending_proposals = 0
        duplicate_proposals = 0
        pending_diff_lines = []
        threshold = sync_settings.high_confidence_threshold

        for field_name in FACTUAL_COMPARE_FIELDS:
            new_val = extracted.get(field_name)
            if new_val is None or new_val == '':
                continue
            if field_name == 'moi_policy' and new_val == Course.MOI_UNAVAILABLE:
                continue
            if field_name == 'teaching_language' and new_val == Course.TEACHING_LANG_UNKNOWN:
                continue
            old_val = getattr(existing_course, field_name)
            if old_val == new_val:
                continue

            policy, policy_reason = resolve_field_policy(existing_course, field_name, sync_settings=sync_settings)
            conf = confidence_map.get(field_name, Decimal('0.80'))

            if policy == POLICY_LOCKED:
                continue

            if policy == POLICY_AUTO_UPDATE and conf >= threshold:
                setattr(existing_course, field_name, new_val)
                CourseChangeHistory.objects.create(
                    university=university,
                    course=existing_course,
                    field_name=field_name,
                    old_value=_to_str(old_val),
                    new_value=_to_str(new_val),
                    change_source=CourseChangeHistory.SOURCE_AUTO_UPDATE,
                    source_url=extracted['official_source_url'],
                    confidence=conf,
                    reason=f'{policy_reason}: high-confidence official update ({conf} >= {threshold})',
                )
                CourseFieldChange.objects.create(
                    university=university,
                    course=existing_course,
                    sync_run=sync_run,
                    field_name=field_name,
                    old_value=_to_str(old_val),
                    proposed_value=_to_str(new_val),
                    source_url=extracted['official_source_url'],
                    confidence=conf,
                    reason=f'Auto-applied ({policy_reason})',
                    status=CourseFieldChange.STATUS_APPROVED,
                    applied_automatically=True,
                    reviewed_at=now,
                )
                auto_applied += 1
            else:
                reason_msg = (
                    f'Low extraction confidence ({conf} < {threshold}); requires review'
                    if policy == POLICY_AUTO_UPDATE
                    else f'{policy_reason}: requires admin approval'
                )
                existing_pending = CourseFieldChange.objects.filter(
                    course=existing_course,
                    field_name=field_name,
                    status=CourseFieldChange.STATUS_PENDING,
                ).first()
                if existing_pending:
                    if existing_pending.proposed_value == _to_str(new_val):
                        duplicate_proposals += 1
                    else:
                        existing_pending.proposed_value = _to_str(new_val)
                        existing_pending.old_value = _to_str(old_val)
                        existing_pending.source_url = extracted['official_source_url']
                        existing_pending.confidence = conf
                        existing_pending.reason = reason_msg
                        existing_pending.sync_run = sync_run
                        existing_pending.save()
                        pending_proposals += 1
                else:
                    CourseFieldChange.objects.create(
                        university=university,
                        course=existing_course,
                        sync_run=sync_run,
                        field_name=field_name,
                        old_value=_to_str(old_val),
                        proposed_value=_to_str(new_val),
                        source_url=extracted['official_source_url'],
                        confidence=conf,
                        reason=reason_msg,
                        status=CourseFieldChange.STATUS_PENDING,
                    )
                    pending_proposals += 1
                pending_diff_lines.append(f'{field_name}: {_to_str(old_val) or "(blank)"} -> {_to_str(new_val)}')

        if auto_applied > 0:
            existing_course.verification_date = date.today()
            existing_course.full_clean()
        existing_course.save()

        # Maintain backwards-compatible CourseSyncDraft summary for pending updates
        if pending_diff_lines:
            diff_text = '\n'.join(pending_diff_lines)
            pending_draft = CourseSyncDraft.objects.filter(
                university=university,
                target_course=existing_course,
                draft_type=CourseSyncDraft.TYPE_PROPOSED_UPDATE,
                status=CourseSyncDraft.STATUS_PENDING,
            ).first()
            if pending_draft:
                pending_draft.sync_run = sync_run
                pending_draft.diff_summary = diff_text
                pending_draft.extraction_warnings = '\n'.join(warnings)
                for f in FACTUAL_COMPARE_FIELDS:
                    if hasattr(pending_draft, f) and f in extracted:
                        setattr(pending_draft, f, extracted[f])
                pending_draft.save()
            else:
                draft_kwargs = {
                    k: extracted[k]
                    for k in FACTUAL_COMPARE_FIELDS
                    if k in extracted and hasattr(CourseSyncDraft, k)
                }
                CourseSyncDraft.objects.create(
                    university=university,
                    sync_run=sync_run,
                    target_course=existing_course,
                    draft_type=CourseSyncDraft.TYPE_PROPOSED_UPDATE,
                    status=CourseSyncDraft.STATUS_PENDING,
                    diff_summary=diff_text,
                    extraction_warnings='\n'.join(warnings),
                    **draft_kwargs,
                )

        if pending_proposals > 0:
            return SourceCheckLog.OUTCOME_UPDATE_PROPOSED, existing_course, auto_applied, pending_proposals
        if auto_applied > 0:
            return SourceCheckLog.OUTCOME_AUTO_UPDATED, existing_course, auto_applied, 0
        if duplicate_proposals > 0:
            return SourceCheckLog.OUTCOME_DUPLICATE, existing_course, 0, 0
        return SourceCheckLog.OUTCOME_UNCHANGED, existing_course, 0, 0


def _build_robot_parser(base_url, fetcher):
    parsed = urlparse(base_url)
    robots_url = f'{parsed.scheme}://{parsed.netloc}/robots.txt'
    rp = RobotFileParser()
    rp.set_url(robots_url)
    res = fetcher(robots_url)
    if res.status == 200 and res.body:
        rp.parse(res.body.splitlines())
        return rp
    return None


def fetch_with_retry(fetcher, url, max_retries=2, backoff_seconds=0.0):
    """Retry transient network/5xx failures politely; never retry SSRF blocks, 304, or 401/403/404/429."""
    last_res = None
    for attempt in range(max_retries + 1):
        res = fetcher(url)
        last_res = res
        if (res.error or '').startswith('SSRF blocked:'):
            return res
        if res.status in (200, 304, 401, 403, 404, 410, 429):
            return res
        if attempt < max_retries and (res.status == 0 or res.status >= 500):
            if backoff_seconds > 0:
                time.sleep(backoff_seconds * (attempt + 1))
            continue
        return res
    return last_res


def run_university_discovery_sync(
    university,
    trigger_type=SourceSyncRun.TRIGGER_MANUAL,
    started_by=None,
    fetcher=None,
    max_pages=None,
    request_delay=None,
    check_existing_approved=True,
    auto_publish=False,
):
    """
    Discover Bachelor's & Master's programs from an official university website/catalogue,
    check approved course URLs for updates using field/course/university/global policies,
    preserve locked fields & old verified info, and log complete check history.
    """
    from .source_adapters import extract_university_metadata_from_html, get_source_adapter

    adapter = get_source_adapter(getattr(university, 'adapter_key', 'generic_official'))
    if adapter.adapter_key == 'generic_official' and getattr(university, 'country_id', None):
        c_slug = (getattr(university.country, 'slug', '') or '').lower()
        if c_slug == 'south-korea':
            adapter = get_source_adapter('kr_university')
        elif c_slug == 'australia':
            adapter = get_source_adapter('au_cricos_style')
        elif c_slug == 'united-kingdom':
            adapter = get_source_adapter('uk_ucas_style')
    sync_settings = SyncSettings.get_solo()
    if max_pages is None:
        max_pages = sync_settings.default_max_pages_per_run
    if request_delay is None:
        request_delay = sync_settings.request_delay_ms / 1000.0

    clean_cat = '' if _is_noisy_catalogue_url(university.course_catalogue_url) else university.course_catalogue_url
    seed_base = _normalize_url(clean_cat or university.official_website)
    using_default_fetcher = fetcher is None
    if fetcher is None:
        source_cache_headers = {
            row['source_url']: (row['etag'], row['source_last_modified'])
            for row in OfficialSource.objects.filter(university=university).values(
                'source_url', 'etag', 'source_last_modified'
            )
            if row['etag'] or row['source_last_modified']
        }

        def _scoped_fetcher(target_url):
            req_url = (target_url or '').strip()
            if req_url.lower().startswith('http://') and seed_base and _same_domain(req_url, seed_base):
                req_url = 'https://' + req_url[7:]
            try:
                validate_public_https_url(
                    req_url,
                    allowed_domain_url=seed_base or req_url,
                    resolve_dns=False,
                )
            except ValidationError as exc:
                return FetchResult(url=req_url, status=0, error=f'SSRF blocked: {exc.messages[0]}')
            cached_etag, cached_lm = source_cache_headers.get(_normalize_url(req_url), ('', ''))
            if cached_etag or cached_lm:
                res = default_http_fetcher(req_url, etag=cached_etag, last_modified=cached_lm)
            else:
                res = default_http_fetcher(req_url)
            if res.status == 200 and res.url and seed_base:
                try:
                    validate_public_https_url(
                        res.url,
                        allowed_domain_url=seed_base,
                        resolve_dns=False,
                    )
                except ValidationError as exc:
                    return FetchResult(url=res.url, status=0, error=f'SSRF blocked: {exc.messages[0]}')
            return res
        fetcher = _scoped_fetcher

    sync_run = SourceSyncRun.objects.create(
        university=university,
        trigger_type=trigger_type,
        started_by=started_by,
        status=SourceSyncRun.STATUS_SUCCESS,
    )

    if not seed_base:
        sync_run.status = SourceSyncRun.STATUS_FAILED
        sync_run.report_notes = (
            'Missing Official Website / Course Catalogue URL. Add an official website or use Bulk CSV Import.'
        )
        sync_run.finished_at = timezone.now()
        sync_run.save()
        university.last_sync_at = sync_run.finished_at
        university.last_sync_status = sync_run.status
        university.save(update_fields=['last_sync_at', 'last_sync_status'])
        return sync_run

    robot_parser = _build_robot_parser(seed_base, fetcher)
    catalogue_url, discover_error = discover_catalogue_url(university, fetcher, robot_parser)
    if discover_error:
        is_blocked = (
            'robots.txt' in discover_error.lower()
            or 'blocked' in discover_error.lower()
            or 'ssrf' in discover_error.lower()
        )
        sync_run.status = SourceSyncRun.STATUS_BLOCKED if is_blocked else SourceSyncRun.STATUS_FAILED
        sync_run.report_notes = (
            f'{discover_error} Use the Bulk CSV Import fallback in Django Admin if the site restricts automated checks.'
        )
        sync_run.finished_at = timezone.now()
        sync_run.save()
        SourceCheckLog.objects.create(
            sync_run=sync_run,
            university=university,
            source_url=seed_base,
            outcome=SourceCheckLog.OUTCOME_BLOCKED if is_blocked else SourceCheckLog.OUTCOME_FAILED,
            message=discover_error,
        )
        university.last_sync_at = sync_run.finished_at
        university.last_sync_status = sync_run.status
        university.save(update_fields=['last_sync_at', 'last_sync_status'])
        return sync_run

    sync_run.catalogue_url_used = catalogue_url
    if (not university.course_catalogue_url or _is_noisy_catalogue_url(university.course_catalogue_url)) and catalogue_url != _normalize_url(university.official_website):
        university.course_catalogue_url = catalogue_url
        university.save(update_fields=['course_catalogue_url'])

    visited = set()
    visited_keys = set()
    visited_catalogues = set()
    approved_queue = deque()
    catalogue_queue = deque()
    program_queue = deque()
    area_queue = deque()
    deferred_listing_candidates = []
    seen_listing_keys = set()

    catalogue_seed_urls = {catalogue_url}
    for extra_cat in (
        university.postgrad_catalogue_url,
        university.undergrad_catalogue_url,
    ):
        norm_extra = _normalize_url(extra_cat)
        if norm_extra and norm_extra != catalogue_url and _same_domain(norm_extra, catalogue_url):
            catalogue_seed_urls.add(norm_extra)
            catalogue_queue.append((norm_extra, 'catalogue', None))
    catalogue_queue.appendleft((catalogue_url, 'catalogue', None))

    if check_existing_approved:
        approved_urls = (
            Course.objects.filter(university=university, is_approved=True)
            .exclude(official_source_url='')
            .values_list('pk', 'official_source_url')
        )
        seen_approved_urls = set()
        for course_pk, course_url in approved_urls:
            norm = _normalize_url(course_url)
            if not norm or norm in seen_approved_urls or norm in catalogue_seed_urls:
                continue
            seen_approved_urls.add(norm)
            approved_queue.append((norm, 'approved_course', course_pk))

    if max_pages >= 8:
        for sm_url in _seed_urls_from_sitemap(catalogue_url, fetcher, robot_parser, limit=max_pages):
            if sm_url not in visited:
                program_queue.append((sm_url, 'program', None))

    saw_blocked = False
    while (approved_queue or catalogue_queue or program_queue or area_queue) and sync_run.pages_checked < max_pages:
        if approved_queue:
            url, kind, approved_course_pk = approved_queue.popleft()
        elif catalogue_queue:
            url, kind, approved_course_pk = catalogue_queue.popleft()
        elif program_queue:
            url, kind, approved_course_pk = program_queue.popleft()
        else:
            url, kind, approved_course_pk = area_queue.popleft()

        visit_key = (url, kind in ('catalogue', 'area'))
        if visit_key in visited_keys or (kind not in ('catalogue', 'area') and url in visited_catalogues):
            continue
        visited_keys.add(visit_key)
        visited.add(url)
        if kind in ('catalogue', 'area'):
            visited_catalogues.add(url)

        if not _same_domain(url, catalogue_url):
            continue

        if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, url):
            sync_run.failed_count += 1
            saw_blocked = True
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=url,
                outcome=SourceCheckLog.OUTCOME_BLOCKED,
                message='Disallowed by robots.txt',
            )
            continue

        if request_delay > 0 and sync_run.pages_checked > 0:
            time.sleep(request_delay)

        res = fetch_with_retry(
            fetcher,
            url,
            max_retries=2,
            backoff_seconds=min(request_delay, 0.25) if request_delay > 0 else 0.0,
        )
        sync_run.pages_checked += 1

        blocked_reason = _is_blocked_or_captcha(res)
        if blocked_reason:
            sync_run.failed_count += 1
            saw_blocked = True
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=url,
                http_status=res.status or None,
                outcome=SourceCheckLog.OUTCOME_BLOCKED,
                message=blocked_reason,
            )
            continue

        if res.status == 304:
            if approved_course_pk:
                Course.objects.filter(pk=approved_course_pk).update(
                    source_check_missing=False,
                    last_checked_at=timezone.now(),
                )
            OfficialSource.objects.filter(university=university, source_url=_normalize_url(url)[:500]).update(
                http_status=304,
                last_checked_at=timezone.now(),
                verification_status='VERIFIED',
                consecutive_failures=0,
            )
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=url,
                http_status=304,
                outcome=SourceCheckLog.OUTCOME_UNCHANGED,
                message='HTTP 304 Not Modified (ETag/Last-Modified unchanged).',
            )
            continue

        if res.status in (404, 410):
            if approved_course_pk:
                Course.objects.filter(pk=approved_course_pk).update(
                    source_check_missing=True,
                    last_checked_at=timezone.now(),
                )
                sync_run.missing_count += 1
                SourceCheckLog.objects.create(
                    sync_run=sync_run,
                    university=university,
                    course_id=approved_course_pk,
                    source_url=url,
                    http_status=res.status,
                    outcome=SourceCheckLog.OUTCOME_MISSING,
                    message='Approved course source URL returned HTTP 404/410; existing record preserved.',
                )
            else:
                sync_run.failed_count += 1
                SourceCheckLog.objects.create(
                    sync_run=sync_run,
                    university=university,
                    source_url=url,
                    http_status=res.status,
                    outcome=SourceCheckLog.OUTCOME_FAILED,
                    message=f'Page returned HTTP {res.status}',
                )
            continue

        if res.status != 200 or not res.body:
            sync_run.failed_count += 1
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=url,
                http_status=res.status or None,
                outcome=SourceCheckLog.OUTCOME_FAILED,
                message=res.error or f'Unexpected HTTP status {res.status}',
            )
            continue

        if kind in ('catalogue', 'area') and url == catalogue_url:
            uni_meta = extract_university_metadata_from_html(res.body, res.url or url)
            meta_updates = []
            if uni_meta.get('admission_website') and not university.admission_website:
                university.admission_website = uni_meta['admission_website']
                meta_updates.append('admission_website')
            if uni_meta.get('logo_url') and not university.logo_url:
                university.logo_url = uni_meta['logo_url']
                meta_updates.append('logo_url')
            if meta_updates:
                university.save(update_fields=meta_updates)

        if approved_course_pk and re.search(
            r'\b(?:course\s+(?:is\s+)?discontinued|program(?:me)?\s+(?:is\s+)?discontinued|no\s+longer\s+offered\s+to\s+new\s+students)\b',
            res.body or '',
            re.I,
        ):
            Course.objects.filter(pk=approved_course_pk).update(
                is_active=False,
                course_status=Course.COURSE_STATUS_DISCONTINUED,
                last_checked_at=timezone.now(),
            )
            CourseChangeHistory.objects.create(
                university=university,
                course_id=approved_course_pk,
                field_name='course_status',
                old_value='active',
                new_value='discontinued',
                change_source=CourseChangeHistory.SOURCE_AUTO_UPDATE,
                source_url=res.url or url,
                reason='Official page states program is discontinued / no longer offered.',
            )
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=res.url or url,
                http_status=res.status,
                outcome=SourceCheckLog.OUTCOME_MISSING,
                message='Course marked inactive/discontinued cleanly with historical record preserved.',
            )
            continue

        extracted, skip_reason, warnings = adapter.parse_program_response(res)
        if extracted is not None:
            sync_run.discovered_count += 1
            existing = (
                Course.objects.filter(pk=approved_course_pk).first()
                if approved_course_pk
                else _find_matching_course(university, extracted)
            )
            outcome, course_obj, auto_cnt, pending_cnt = _create_or_apply_field_changes(
                university=university,
                sync_run=sync_run,
                extracted=extracted,
                warnings=warnings,
                existing_course=existing,
                sync_settings=sync_settings,
                auto_publish=auto_publish,
                res=res,
            )
            if outcome != SourceCheckLog.OUTCOME_DRAFT_CREATED:
                _sync_normalized_course_records(university, course_obj, extracted, res=res)
            if outcome == SourceCheckLog.OUTCOME_DRAFT_CREATED:
                sync_run.imported_drafts_count += 1
            elif outcome == SourceCheckLog.OUTCOME_UPDATE_PROPOSED:
                sync_run.proposed_updates_count += 1
            elif outcome == SourceCheckLog.OUTCOME_DUPLICATE:
                sync_run.duplicate_count += 1
            sync_run.auto_applied_count += auto_cnt

            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course=course_obj,
                source_url=res.url or url,
                http_status=res.status,
                outcome=outcome,
                message='; '.join(warnings) if warnings else '',
            )
        elif kind in ('program', 'approved_course'):
            # If a queued page turns out to be a multi-course directory (e.g. A-Z list), extract its listings!
            fallback_cands = _extract_courses_from_listing_page(
                res.body,
                res.url or url,
                university.official_website or catalogue_url,
                limit=600,
            )
            if len(fallback_cands) >= 5:
                for cand in fallback_cands:
                    lkey = (cand['name'].lower(), cand['degree_level'])
                    if lkey not in seen_listing_keys:
                        seen_listing_keys.add(lkey)
                        deferred_listing_candidates.append(cand)
                continue
            sync_run.skipped_count += 1
            SourceCheckLog.objects.create(
                sync_run=sync_run,
                university=university,
                course_id=approved_course_pk,
                source_url=res.url or url,
                http_status=res.status,
                outcome=SourceCheckLog.OUTCOME_SKIPPED,
                message=skip_reason,
            )

        if kind in ('catalogue', 'area'):
            uni_meta = extract_university_metadata_from_html(res.body, res.url or url)
            meta_field_map = {
                'admission_website': 'admission_website',
                'logo_url': 'logo_url',
                'international_page_url': 'international_page_url',
                'english_page_url': 'english_page_url',
                'tuition_page_url': 'tuition_page_url',
                'scholarship_page_url': 'scholarship_page_url',
                'bangladesh_requirements_url': 'bangladesh_requirements_url',
                'academic_calendar_url': 'academic_calendar_url',
                'application_portal_url': 'application_portal_url',
                'undergrad_catalogue_url': 'undergrad_catalogue_url',
                'postgrad_catalogue_url': 'postgrad_catalogue_url',
            }
            meta_updates = []
            for src_key, model_field in meta_field_map.items():
                if hasattr(university, model_field) and uni_meta.get(src_key) and not getattr(university, model_field):
                    setattr(university, model_field, uni_meta[src_key][:500])
                    meta_updates.append(model_field)
            if meta_updates:
                university.save(update_fields=meta_updates)

            parser = _SimplePageParser()
            parser.feed(res.body)
            parser.close()

            candidate_body = res.body
            relevant_links_count = sum(
                1 for lk in parser.links
                if _classify_link_priority(_normalize_url(urljoin(res.url or url, lk['href'])), lk) is not None
            )
            if using_default_fetcher and relevant_links_count < 2 and res.status == 200 and not _is_blocked_or_captcha(res):
                rendered_html = render_js_dom_with_chrome(res.url or url, allowed_domain_url=seed_base)
                if rendered_html:
                    temp_res = FetchResult(url=res.url or url, status=200, body=rendered_html)
                    if not _is_blocked_or_captcha(temp_res):
                        candidate_body = rendered_html
                        parser = _SimplePageParser()
                        parser.feed(rendered_html)
                        parser.close()

            for link in parser.links:
                abs_url = _normalize_url(urljoin(res.url or url, link['href']))
                if not abs_url or abs_url in visited or not _same_domain(abs_url, catalogue_url):
                    continue
                link_kind = _classify_link_priority(abs_url, link)
                if link_kind == 'program':
                    program_queue.append((abs_url, 'program', None))
                elif link_kind == 'catalogue':
                    if '/list/basic' in abs_url.lower() or abs_url.lower().endswith('/basic'):
                        catalogue_queue.appendleft((abs_url, 'catalogue', None))
                    elif '/study-areas/' in abs_url.lower():
                        area_queue.appendleft((abs_url, 'area', None))
                    else:
                        area_queue.append((abs_url, 'area', None))

            for cand in _extract_courses_from_listing_page(candidate_body, res.url or url, university.official_website or catalogue_url, limit=600):
                lkey = (cand['name'].lower(), cand['degree_level'])
                if lkey not in seen_listing_keys:
                    seen_listing_keys.add(lkey)
                    deferred_listing_candidates.append(cand)

    # Ingest real multi-program directory entries (A-Z / department lists) that were not individually deep-crawled
    if len(deferred_listing_candidates) >= 2:
        for cand in deferred_listing_candidates:
            cand_url = _normalize_url(cand['official_source_url'])
            # If the individual page was already visited in the BFS loop above, prefer its deeper extraction
            if cand_url and cand_url in visited and cand_url != _normalize_url(catalogue_url):
                if Course.objects.filter(
                    university=university,
                    degree_level=cand['degree_level'],
                    name__iexact=cand['name'],
                ).exists():
                    continue
            existing = _find_matching_course(university, cand)
            sync_run.discovered_count += 1
            outcome, course_obj, auto_cnt, pending_cnt = _create_or_apply_field_changes(
                university=university,
                sync_run=sync_run,
                extracted=cand,
                warnings=[],
                existing_course=existing,
                sync_settings=sync_settings,
                auto_publish=auto_publish,
                res=None,
            )
            if outcome != SourceCheckLog.OUTCOME_DRAFT_CREATED:
                _sync_normalized_course_records(university, course_obj, cand, res=None)
            if outcome == SourceCheckLog.OUTCOME_DRAFT_CREATED:
                sync_run.imported_drafts_count += 1
            elif outcome == SourceCheckLog.OUTCOME_UPDATE_PROPOSED:
                sync_run.proposed_updates_count += 1
            elif outcome == SourceCheckLog.OUTCOME_DUPLICATE:
                sync_run.duplicate_count += 1
            sync_run.auto_applied_count += auto_cnt

    if using_default_fetcher:
        _enrich_university_linked_policies(university, fetcher, robot_parser, visited)

    if saw_blocked and sync_run.discovered_count == 0:
        sync_run.status = SourceSyncRun.STATUS_BLOCKED
    elif sync_run.failed_count > 0 or saw_blocked:
        sync_run.status = SourceSyncRun.STATUS_PARTIAL
    else:
        sync_run.status = SourceSyncRun.STATUS_SUCCESS

    notes = [
        f'Checked {sync_run.pages_checked} page(s) starting from {catalogue_url}.',
        f'Discovered: {sync_run.discovered_count}, New drafts: {sync_run.imported_drafts_count}, '
        f'Auto-applied fields: {sync_run.auto_applied_count}, Proposed updates: {sync_run.proposed_updates_count}, '
        f'Skipped: {sync_run.skipped_count}, Duplicates: {sync_run.duplicate_count}, '
        f'Missing: {sync_run.missing_count}, Failed: {sync_run.failed_count}.',
    ]
    if saw_blocked:
        notes.append(
            'Some URLs were blocked by site restrictions or robots.txt. Use Bulk CSV Import as fallback where needed.'
        )

    sync_run.report_notes = ' '.join(notes)
    sync_run.finished_at = timezone.now()
    sync_run.save()

    university.last_sync_at = sync_run.finished_at
    university.last_sync_status = sync_run.status
    university.last_successful_sync_at = (
        sync_run.finished_at if sync_run.status == SourceSyncRun.STATUS_SUCCESS else university.last_successful_sync_at
    )
    if Course.objects.filter(university=university, is_active=True, is_approved=True, is_demo=False).exists():
        university.verification_status = University.VERIF_VERIFIED
    elif sync_run.status == SourceSyncRun.STATUS_BLOCKED:
        university.verification_status = University.VERIF_RESTRICTED
    elif university.official_domain:
        university.verification_status = University.VERIF_DOMAIN_VERIFIED
    university.save(update_fields=['last_sync_at', 'last_sync_status', 'last_successful_sync_at', 'verification_status'])
    return sync_run


def _coerce_field_value(course, field_name, raw_text):
    field_obj = Course._meta.get_field(field_name)
    if raw_text == '':
        return None if field_obj.null else ''
    return field_obj.to_python(raw_text)


def approve_field_changes(changes_queryset, reviewer):
    """
    Atomically approve selected CourseFieldChange records, apply them to Course,
    and write immutable CourseChangeHistory entries.
    """
    approved_count = 0
    today = date.today()
    now = timezone.now()

    with transaction.atomic():
        for change in changes_queryset.select_for_update(of=('self',)).select_related('course', 'university'):
            if change.status != CourseFieldChange.STATUS_PENDING:
                continue

            course = Course.objects.select_for_update().get(pk=change.course_id)
            old_val = getattr(course, change.field_name)
            new_val = _coerce_field_value(course, change.field_name, change.proposed_value)

            setattr(course, change.field_name, new_val)
            course.verification_date = today
            course.source_check_missing = False
            course.last_checked_at = now
            course.full_clean()
            course.save()

            CourseChangeHistory.objects.create(
                university=change.university,
                course=course,
                field_name=change.field_name,
                old_value=_to_str(old_val),
                new_value=_to_str(new_val),
                change_source=CourseChangeHistory.SOURCE_APPROVAL,
                source_url=change.source_url,
                confidence=change.confidence,
                reason=change.reason or 'Approved in Admin Change Review',
                changed_by=reviewer,
            )

            change.status = CourseFieldChange.STATUS_APPROVED
            change.reviewed_by = reviewer
            change.reviewed_at = now
            change.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'updated_at'])
            approved_count += 1

    return approved_count


def reject_field_changes(changes_queryset, reviewer):
    """Reject selected pending CourseFieldChange records without altering Course."""
    return changes_queryset.filter(status=CourseFieldChange.STATUS_PENDING).update(
        status=CourseFieldChange.STATUS_REJECTED,
        reviewed_by=reviewer,
        reviewed_at=timezone.now(),
    )


def rollback_change_history(history_queryset, actor):
    """
    Atomically restore old_value on Course for selected CourseChangeHistory entries
    and append a rollback audit log entry.
    """
    rolled_back = 0
    now = timezone.now()

    with transaction.atomic():
        for entry in history_queryset.select_for_update(of=('self',)).select_related('course', 'university'):
            if entry.is_rolled_back or entry.change_source == CourseChangeHistory.SOURCE_ROLLBACK:
                continue

            course = Course.objects.select_for_update().get(pk=entry.course_id)
            current_val = getattr(course, entry.field_name)
            restored_val = _coerce_field_value(course, entry.field_name, entry.old_value)

            setattr(course, entry.field_name, restored_val)
            course.full_clean()
            course.save()

            entry.is_rolled_back = True
            entry.rolled_back_at = now
            entry.rolled_back_by = actor
            entry.save(update_fields=['is_rolled_back', 'rolled_back_at', 'rolled_back_by'])

            CourseChangeHistory.objects.create(
                university=entry.university,
                course=course,
                field_name=entry.field_name,
                old_value=_to_str(current_val),
                new_value=_to_str(restored_val),
                change_source=CourseChangeHistory.SOURCE_ROLLBACK,
                source_url=entry.source_url,
                reason=f'Rolled back change #{entry.pk}',
                changed_by=actor,
            )
            rolled_back += 1

    return rolled_back


def approve_sync_drafts(drafts_queryset, reviewer):
    """
    Atomically approve pending CourseSyncDraft records and publish/update their Course records,
    recording field-level history and resolving matching pending CourseFieldChange items.
    """
    approved_count = 0
    today = date.today()
    now = timezone.now()

    with transaction.atomic():
        for draft in drafts_queryset.select_for_update(of=('self',)).select_related('target_course', 'university'):
            if draft.status != CourseSyncDraft.STATUS_PENDING:
                continue

            course = (
                Course.objects.select_for_update().get(pk=draft.target_course_id)
                if draft.target_course_id
                else None
            )
            if course is None:
                course = Course(
                    university=draft.university,
                    name=draft.name,
                    program_code=draft.program_code,
                    degree_level=draft.degree_level,
                    is_demo=False,
                )

            old_snapshot = {f: getattr(course, f) for f in FACTUAL_COMPARE_FIELDS} if course.pk else {}

            for field in FACTUAL_COMPARE_FIELDS:
                if not hasattr(draft, field):
                    continue
                val = getattr(draft, field)
                if val is not None and val != '':
                    setattr(course, field, val)

            if non_program_reason(course.name, course.official_source_url):
                continue
            if course.pk and not course.is_approved and CourseChangeHistory.objects.filter(
                course=course,
                field_name='is_approved',
                new_value='False',
                reason__icontains='FAQ audit',
            ).exists():
                continue
            course.name = without_icons(course.name)
            course.is_approved = True
            course.is_active = True
            course.is_demo = False
            course.is_verified = True
            course.source_check_missing = False
            course.verification_date = today
            course.last_checked_at = now
            course.full_clean()
            course.save()

            if old_snapshot:
                for field, old_val in old_snapshot.items():
                    new_val = getattr(course, field)
                    if old_val != new_val:
                        CourseChangeHistory.objects.create(
                            university=draft.university,
                            course=course,
                            field_name=field,
                            old_value=_to_str(old_val),
                            new_value=_to_str(new_val),
                            change_source=CourseChangeHistory.SOURCE_APPROVAL,
                            source_url=draft.official_source_url,
                            reason=f'Approved draft #{draft.pk}',
                            changed_by=reviewer,
                        )
                        CourseFieldChange.objects.filter(
                            course=course,
                            field_name=field,
                            status=CourseFieldChange.STATUS_PENDING,
                        ).update(
                            status=CourseFieldChange.STATUS_APPROVED,
                            reviewed_by=reviewer,
                            reviewed_at=now,
                        )
            else:
                CourseChangeHistory.objects.create(
                    university=draft.university,
                    course=course,
                    field_name='name',
                    old_value='',
                    new_value=course.name,
                    change_source=CourseChangeHistory.SOURCE_APPROVAL,
                    source_url=draft.official_source_url,
                    reason=f'Approved newly discovered program #{draft.pk}',
                    changed_by=reviewer,
                )

            draft.target_course = course
            draft.status = CourseSyncDraft.STATUS_APPROVED
            draft.reviewed_by = reviewer
            draft.reviewed_at = now
            draft.save(update_fields=['target_course', 'status', 'reviewed_by', 'reviewed_at', 'updated_at'])
            approved_count += 1

    return approved_count


def enrich_university_course_details(
    university,
    max_courses=40,
    request_delay=0.05,
    fetcher=None,
    only_incomplete=True,
    degree_level=None,
):
    """
    Visit individual official course pages for an institution's active courses to enrich
    factual details (tuition fee, IELTS, PTE, duration, intake, subject entry criteria) without overwriting LOCKED fields.
    Returns a measured Extraction Audit summary dict.
    """
    from .source_adapters import get_source_adapter

    adapter = get_source_adapter(getattr(university, 'adapter_key', 'generic_official'))
    if adapter.adapter_key == 'generic_official' and getattr(university, 'country_id', None):
        c_slug = (getattr(university.country, 'slug', '') or '').lower()
        if c_slug == 'south-korea':
            adapter = get_source_adapter('kr_university')
        elif c_slug == 'australia':
            adapter = get_source_adapter('au_cricos_style')
        elif c_slug == 'united-kingdom':
            adapter = get_source_adapter('uk_ucas_style')
    seed_base = _normalize_url(university.official_website or university.course_catalogue_url)
    if fetcher is None:
        def _scoped_fetcher(target_url):
            req_url = (target_url or '').strip()
            if req_url.lower().startswith('http://') and seed_base and _same_domain(req_url, seed_base):
                req_url = 'https://' + req_url[7:]
            try:
                validate_public_https_url(req_url, allowed_domain_url=seed_base or req_url, resolve_dns=False)
            except ValidationError as exc:
                return FetchResult(url=req_url, status=0, error=f'SSRF blocked: {exc.messages[0]}')
            return default_http_fetcher(req_url)
        fetcher = _scoped_fetcher

    qs = Course.objects.filter(university=university, is_active=True, is_approved=True).exclude(official_source_url='')
    if degree_level:
        qs = qs.filter(degree_level=degree_level)
    if only_incomplete:
        from django.db.models import Q
        qs = qs.filter(
            Q(tuition_fee__isnull=True)
            | Q(min_ielts_overall__isnull=True)
            | Q(duration='')
            | Q(academic_background_requirements='')
        )
    # Exclude shared A-Z hub URLs already equal to catalogue URLs unless distinct detail path
    hub_urls = {
        _normalize_url(u)
        for u in (university.course_catalogue_url, university.undergrad_catalogue_url, university.postgrad_catalogue_url)
        if u
    }
    candidates = [
        c for c in qs.order_by('degree_level', 'id')
        if _normalize_url(c.official_source_url) not in hub_urls
    ][:max_courses]

    robot_parser = _build_robot_parser(seed_base, fetcher) if seed_base else None
    visited = 0
    extracted_ok = 0
    updated_courses = 0
    failed = 0
    today = date.today()
    now = timezone.now()

    for course in candidates:
        url = course.official_source_url
        if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, url):
            failed += 1
            continue
        if request_delay > 0 and visited > 0:
            time.sleep(request_delay)
        res = fetch_with_retry(fetcher, url, max_retries=1, backoff_seconds=0.1)
        visited += 1
        if res.status != 200 or not res.body or _is_blocked_or_captcha(res):
            failed += 1
            continue
        extracted, _skip, _warnings = adapter.parse_program_response(res)
        if not extracted:
            failed += 1
            continue
        if visited == 1 and not (
            university.english_page_url and university.bangladesh_requirements_url and university.tuition_page_url
        ):
            from .source_adapters import extract_university_metadata_from_html
            u_meta = extract_university_metadata_from_html(res.body, res.url or url)
            u_upd = []
            for mf in ('english_page_url', 'bangladesh_requirements_url', 'tuition_page_url', 'scholarship_page_url', 'admission_website'):
                if u_meta.get(mf) and not getattr(university, mf):
                    setattr(university, mf, u_meta[mf][:500])
                    u_upd.append(mf)
            if u_upd:
                university.save(update_fields=u_upd)
        from core.services.ai_extractor import AiAssistedExtractor

        ai_structured = extracted.get('_structured') or {}
        if not (ai_structured.get('academic') or {}).get('accepted_disciplines'):
            parser = _SimplePageParser()
            try:
                parser.feed(res.body or '')
            except Exception:
                pass
            clean_text = '\n'.join(_clean_lines(parser.text_chunks))
            ai_structured = AiAssistedExtractor.extract_structured_fields(
                clean_text,
                res.url,
                degree_level=course.degree_level,
            )
            extracted['_structured'] = ai_structured
        acad_struct = ai_structured.get('academic') or {}
        if acad_struct.get('academic_background_requirements') and not extracted.get('academic_background_requirements'):
            extracted['academic_background_requirements'] = acad_struct['academic_background_requirements']
        extracted_ok += 1

        if getattr(course, 'sync_update_policy', '') == POLICY_LOCKED:
            continue
        changed = []
        for field_name in (
            'tuition_fee', 'currency', 'tuition_academic_year', 'tuition_fee_period',
            'min_ielts_overall', 'min_ielts_listening', 'min_ielts_reading', 'min_ielts_writing', 'min_ielts_speaking',
            'min_pte_overall', 'duration', 'intake', 'faculty_department', 'campus', 'study_mode', 'teaching_language',
            'academic_background_requirements', 'subject_prerequisites', 'additional_requirements',
        ):
            eff_policy, _ = resolve_field_policy(course, field_name)
            if eff_policy == POLICY_LOCKED:
                continue
            new_val = extracted.get(field_name)
            if new_val is None or new_val == '':
                continue
            old_val = getattr(course, field_name)
            if old_val in (None, '') or (field_name in ('tuition_fee', 'min_ielts_overall', 'min_pte_overall', 'intake') and old_val != new_val):
                setattr(course, field_name, new_val)
                changed.append(field_name)
                if old_val not in (None, ''):
                    CourseChangeHistory.objects.create(
                        university=university,
                        course=course,
                        field_name=field_name,
                        old_value=_to_str(old_val),
                        new_value=_to_str(new_val),
                        change_source=CourseChangeHistory.SOURCE_AUTO_UPDATE,
                        source_url=res.url or url,
                        reason='Verified course detail enrichment update',
                    )
        has_acad_rule = bool(
            acad_struct.get('accepted_disciplines')
            or acad_struct.get('any_discipline')
            or acad_struct.get('conversion_course')
            or acad_struct.get('supporting_text')
        )
        if changed or has_acad_rule:
            course.verification_date = today
            course.last_checked_at = now
            course.is_verified = True
            if changed:
                course.save()
            _sync_normalized_course_records(university, course, extracted, res=res, changed_field_names=changed)
            updated_courses += 1

    # Also process linked university-wide tuition/English/Bangladesh/admission PDFs & subpages safely
    if fetcher is not None:
        try:
            _enrich_university_linked_policies(university, fetcher, robot_parser, set())
        except Exception:
            pass

    total_active = Course.objects.filter(university=university, is_active=True, is_approved=True).count()
    return {
        'university': university.name,
        'listing_url': university.course_catalogue_url or university.official_website,
        'unique_course_urls_discovered': len(candidates),
        'course_pages_visited': visited,
        'courses_extracted': extracted_ok,
        'courses_saved_or_updated': updated_courses,
        'failed_urls': failed,
        'total_active_courses': total_active,
        'completion_percentage': round((extracted_ok / len(candidates)) * 100.0, 1) if candidates else 100.0,
    }
