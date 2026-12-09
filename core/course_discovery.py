from collections import deque
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import (
    Course,
    CourseChangeHistory,
    CourseFieldChange,
    CourseSyncDraft,
    FieldSyncPolicy,
    POLICY_AUTO_UPDATE,
    POLICY_LOCKED,
    POLICY_REQUIRE_APPROVAL,
    SourceCheckLog,
    SourceSyncRun,
    SyncSettings,
)

DEFAULT_USER_AGENT = 'StudyPathBD-SyncBot/1.0 (+http://127.0.0.1)'
MAX_REDIRECT_HOPS = 3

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
    'award titles',
    'graduate certificate',
    'graduate diploma',
    'doctor of philosophy',
    'doctorate',
    'short course',
    'microcredential',
    'major in ',
    'minor in ',
    'unit of study',
    'tuition fees',
    'how to apply',
    'entry requirements',
    'scholarships',
)

SKIP_URL_SUBSTRINGS = (
    '/news/',
    '/events/',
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
    '.pdf',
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
    '/degrees',
    'find-a-course',
    'course-search',
    'study-areas',
)

FACTUAL_COMPARE_FIELDS = (
    'name',
    'program_code',
    'degree_level',
    'tuition_fee',
    'currency',
    'tuition_academic_year',
    'tuition_fee_period',
    'duration',
    'campus',
    'intake',
    'min_ielts_overall',
    'min_ielts_listening',
    'min_ielts_reading',
    'min_ielts_writing',
    'min_ielts_speaking',
    'min_gpa_cgpa',
    'grading_scale',
    'academic_background_requirements',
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


def _same_domain(url_a, url_b):
    host_a = (urlparse(url_a).hostname or '').lower().removeprefix('www.')
    host_b = (urlparse(url_b).hostname or '').lower().removeprefix('www.')
    if not host_a or not host_b:
        return False
    return host_a == host_b or host_a.endswith('.' + host_b)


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


def default_http_fetcher(url, timeout=15, allowed_domain_url=None):
    """Fetch a single public HTTPS page politely with strict SSRF and redirect validation."""
    current_url = (url or '').strip()
    opener = build_opener(_SafeNoRedirectHandler())

    for _hop in range(MAX_REDIRECT_HOPS + 1):
        try:
            validated_url = validate_public_https_url(
                current_url,
                allowed_domain_url=allowed_domain_url,
                resolve_dns=True,
            )
        except ValidationError as exc:
            return FetchResult(url=current_url, status=0, error=f'SSRF blocked: {exc.messages[0]}')

        req = Request(
            validated_url,
            headers={
                'User-Agent': DEFAULT_USER_AGENT,
                'Accept': 'text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8',
            },
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                content_type = resp.headers.get('Content-Type', '')
                raw = resp.read(2 * 1024 * 1024)
                charset = resp.headers.get_content_charset() or 'utf-8'
                text = raw.decode(charset, errors='replace')
                return FetchResult(
                    url=resp.geturl() or validated_url,
                    status=getattr(resp, 'status', 200),
                    body=text,
                    content_type=content_type,
                )
        except HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get('Location', '') if exc.headers else ''
                if not location:
                    return FetchResult(url=validated_url, status=exc.code, error='Redirect without Location')
                current_url = urljoin(validated_url, location)
                continue

            body = ''
            try:
                body = exc.read(65536).decode('utf-8', errors='replace')
            except Exception:
                pass
            return FetchResult(url=validated_url, status=exc.code, body=body, error=str(exc))
        except (URLError, TimeoutError, ValueError) as exc:
            return FetchResult(url=validated_url, status=0, error=str(exc))

    return FetchResult(url=current_url, status=0, error='Too many redirects')


def _normalize_url(url):
    parsed = urlparse((url or '').strip())
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.netloc:
        return ''
    path = parsed.path or '/'
    if path != '/' and path.endswith('/'):
        path = path[:-1]
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, '', parsed.query, ''))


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

        if tag == 'nav':
            self._in_nav = True

        if tag == 'a' and 'href' in attr_map:
            self._current_link = {
                'href': attr_map.get('href', ''),
                'rel': (attr_map.get('rel') or '').lower(),
                'in_nav': self._in_nav,
            }
            self._current_link_text = []

        if self._skip_depth == 0:
            if tag == 'h1':
                self._in_h1 = True
            elif tag == 'title':
                self._in_title = True

    def handle_endtag(self, tag):
        tag = tag.lower()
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
        elif self._skip_depth == 0 and tag in ('p', 'div', 'li', 'tr', 'td', 'th', 'dt', 'dd', 'h2', 'h3', 'h4'):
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
        self.text_chunks.append(data)


def classify_degree_level(title, source_url=''):
    """
    Recognize individual Bachelor's or Master's award programs.
    Returns ('bachelors' | 'masters' | None, reason_if_skipped).
    """
    clean_title = re.sub(r'\s+', ' ', (title or '')).strip()
    lower = clean_title.lower()
    url_lower = (source_url or '').lower()

    if not clean_title:
        return None, 'No program title found'

    if any(marker in lower for marker in NON_PROGRAM_TITLE_MARKERS):
        return None, f"Skipped non-degree page '{clean_title}'"

    if '/study-areas/' in url_lower and not re.match(r'^(bachelor|master)\b', lower):
        return None, f"Skipped study area page '{clean_title}'"

    if re.match(r'^(phd|doctor of|diploma of|certificate\b|associate degree)', lower):
        return None, f"Skipped non-Bachelor/Master award '{clean_title}'"

    if re.match(r"^(bachelor(?:'s)?\b|bsc\b|b\.?sc\b|ba\b|b\.?a\b|beng\b|b\.?eng\b|bbus\b|bcom\b|llb\b|mbbs\b)", lower):
        return Course.DEGREE_BACHELORS, ''

    if re.match(r"^(master(?:'s)?\b|executive master\b|msc\b|m\.?sc\b|ma\b|m\.?a\b|mba\b|meng\b|ms\b)", lower):
        if 'master of philosophy' in lower or '/course/research/' in url_lower:
            return None, f"Skipped research-only award '{clean_title}'"
        return Course.DEGREE_MASTERS, ''

    return None, f"Title '{clean_title}' is not clearly a Bachelor's or Master's award"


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
        course_name = raw_title
        confidence['name'] = Decimal('0.65')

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

    # Intake
    intake = ''
    m_intake = re.search(
        r'(?:^|\n)\s*(?:Intake|Intakes|Starting period|Start dates?)\s*[:\n]+\s*([^\n]{3,100})',
        full_text,
        re.I,
    )
    if m_intake:
        candidate_intake = m_intake.group(1).strip()
        if candidate_intake.lower() not in (
            'location',
            'study mode',
            'campus',
            'starting period',
            'intakes',
            'intake',
        ):
            intake = candidate_intake
            confidence['intake'] = Decimal('0.88')

    # International tuition fee, currency, academic year, and fee period
    tuition_fee = None
    currency = ''
    tuition_academic_year = ''
    tuition_fee_period = ''

    if ld_course and isinstance(ld_course.get('offers'), dict):
        offers = ld_course['offers']
        if offers.get('price') is not None:
            try:
                tuition_fee = Decimal(str(offers['price']).replace(',', '')).quantize(Decimal('0.01'))
                currency = str(offers.get('priceCurrency') or '').strip().upper()
                confidence['tuition_fee'] = Decimal('0.95')
                if currency:
                    confidence['currency'] = Decimal('0.95')
                if offers.get('priceSpecification') or offers.get('unitText'):
                    tuition_fee_period = str(offers.get('unitText') or 'per year')
                    confidence['tuition_fee_period'] = Decimal('0.90')
            except InvalidOperation:
                tuition_fee = None

    if tuition_fee is None:
        intl_patterns = [
            (
                'first year',
                r'(?:First year fee\s*\(international\))\s*[:\n]*(?:.*?\b(20[2-3][0-9])\b\s*[:\n]*)?\s*(AUD|GBP|CAD|NZD|MYR|KRW|USD|\$|£)?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,7}(?:\.[0-9]{2})?)',
            ),
            (
                'per year',
                r'(?:International tuition(?: fee)?|Annual international fee)\s*[:\n]*(?:.*?\b(20[2-3][0-9])\b\s*[:\n]*)?\s*(AUD|GBP|CAD|NZD|MYR|KRW|USD|\$|£)?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,7}(?:\.[0-9]{2})?)',
            ),
        ]
        for period_label, pat in intl_patterns:
            m_fee = re.search(pat, full_text, re.I | re.S)
            if m_fee:
                yr, cur, amt = m_fee.groups()
                tuition_academic_year = yr or ''
                try:
                    tuition_fee = Decimal(amt.replace(',', '')).quantize(Decimal('0.01'))
                    tuition_fee_period = period_label
                    confidence['tuition_fee'] = Decimal('0.90')
                    confidence['tuition_fee_period'] = Decimal('0.88')
                    if tuition_academic_year:
                        confidence['tuition_academic_year'] = Decimal('0.90')
                    if cur and cur not in ('$', '£'):
                        currency = cur.upper()
                        confidence['currency'] = Decimal('0.92')
                    elif cur == '£':
                        currency = 'GBP'
                        confidence['currency'] = Decimal('0.88')
                    else:
                        currency = _infer_currency_from_url(source_url)
                        if currency:
                            confidence['currency'] = Decimal('0.80')
                except InvalidOperation:
                    tuition_fee = None
                break

    if tuition_fee is not None and not tuition_academic_year:
        m_yr = re.search(r'Course fees[^\n]{0,80}\b(20[2-3][0-9])\b', full_text, re.I)
        if m_yr:
            tuition_academic_year = m_yr.group(1)
            confidence['tuition_academic_year'] = Decimal('0.86')

    # Optional explicit fee period hint if not already captured
    if tuition_fee is not None and not tuition_fee_period:
        m_period = re.search(r'\b(per year|annual|per semester|first year)\b', full_text, re.I)
        if m_period:
            tuition_fee_period = m_period.group(1).lower()
            confidence['tuition_fee_period'] = Decimal('0.70')

    # IELTS requirements
    min_ielts_overall = None
    min_ielts_listening = None
    min_ielts_reading = None
    min_ielts_writing = None
    min_ielts_speaking = None

    m_ielts = re.search(
        r'IELTS(?:\s*\(Academic\))?[^0-9\n]{0,35}(?:overall(?:\s*score)?(?:\s*of)?\s*)?([0-9](?:\.[05])?)',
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
        r'IELTS[^\n]{0,120}(?:no\s*(?:individual\s*)?band\s*(?:less|lower)\s*than|minimum\s*band\s*of)\s*([0-9](?:\.[05])?)',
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

    return {
        'name': course_name[:255],
        'program_code': program_code[:64],
        'degree_level': degree_level,
        'tuition_fee': tuition_fee,
        'currency': currency[:10],
        'tuition_academic_year': tuition_academic_year[:32],
        'tuition_fee_period': tuition_fee_period[:40],
        'duration': duration[:100],
        'campus': campus[:255],
        'intake': intake[:120],
        'min_ielts_overall': min_ielts_overall,
        'min_ielts_listening': min_ielts_listening,
        'min_ielts_reading': min_ielts_reading,
        'min_ielts_writing': min_ielts_writing,
        'min_ielts_speaking': min_ielts_speaking,
        'min_gpa_cgpa': min_gpa_cgpa,
        'grading_scale': grading_scale[:60],
        'academic_background_requirements': academic_background_requirements,
        'scholarship_details': scholarship_details,
        'official_source_url': _normalize_url(source_url),
        '_confidence': confidence,
    }, '', warnings


def resolve_field_policy(course, field_name, sync_settings=None):
    """
    Resolve effective update policy with strict precedence:
    course+field > course default > university+field > university default > global+field > global default.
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
    if re.search(r'/course/(?:undergraduate|postgraduate|honours)/[a-z0-9\-]+$', lower):
        return 'program'
    if re.search(r'/(?:courses|programs|degrees)/[a-z0-9\-]{4,}$', lower) and '/study-areas/' not in lower:
        return 'program'
    if (
        'study-areas' in lower
        or 'find-a-course' in lower
        or 'page=' in lower
        or link_dict.get('rel') == 'next'
        or any(kw in lower for kw in CATALOGUE_LINK_KEYWORDS)
    ):
        return 'catalogue'
    return None


def discover_catalogue_url(university, fetcher, robot_parser):
    """Return university.course_catalogue_url or discover it from official website navigation."""
    if university.course_catalogue_url:
        return _normalize_url(university.course_catalogue_url), None

    site_url = _normalize_url(university.official_website)
    if not site_url:
        return '', 'University has no Official Website or Course Catalogue URL.'

    if robot_parser and not robot_parser.can_fetch(DEFAULT_USER_AGENT, site_url):
        return '', 'Official website root is disallowed by robots.txt.'

    res = fetcher(site_url)
    blocked = _is_blocked_or_captcha(res)
    if blocked:
        return '', f'Blocked while checking official website: {blocked}'
    if res.status != 200 or not res.body:
        return '', f'Could not load official website (HTTP {res.status}: {res.error}).'

    parser = _SimplePageParser()
    parser.feed(res.body)
    parser.close()

    best_score = -1
    best_url = ''
    for link in parser.links:
        abs_url = _normalize_url(urljoin(res.url or site_url, link['href']))
        if not abs_url or not _same_domain(abs_url, site_url):
            continue
        lower = abs_url.lower()
        if any(skip in lower for skip in SKIP_URL_SUBSTRINGS):
            continue
        score = 0
        if 'study/courses' in lower or lower.endswith('/courses') or lower.endswith('/programs'):
            score += 10
        if any(kw in lower for kw in CATALOGUE_LINK_KEYWORDS):
            score += 5
        if link.get('in_nav'):
            score += 3
        if 'course' in (link.get('text') or '').lower() or 'program' in (link.get('text') or '').lower():
            score += 2
        if score > best_score:
            best_score = score
            best_url = abs_url

    if best_url and best_score > 0:
        return best_url, None
    return site_url, None


def _find_matching_course(university, extracted):
    src_url = extracted['official_source_url']
    degree_level = extracted['degree_level']
    code = extracted['program_code']
    name = extracted['name']

    qs = Course.objects.filter(university=university, degree_level=degree_level)
    if src_url:
        by_url = qs.filter(official_source_url__iexact=src_url).first()
        if by_url:
            return by_url
    if code:
        by_code = qs.filter(program_code__iexact=code).first()
        if by_code:
            return by_code
    if not code:
        return qs.filter(program_code='', name__iexact=name).first()
    return None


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


def _create_or_apply_field_changes(
    university,
    sync_run,
    extracted,
    warnings,
    existing_course=None,
    sync_settings=None,
):
    """
    - New discovered course: always creates unapproved draft Course + pending CourseSyncDraft.
    - Existing approved course: checks field-level rules (AUTO_UPDATE / REQUIRE_APPROVAL / LOCKED)
      with confidence threshold; never overwrites LOCKED fields or low-confidence values.
    Returns (outcome, course_obj, auto_applied_fields_count, pending_fields_count).
    """
    if sync_settings is None:
        sync_settings = SyncSettings.get_solo()

    confidence_map = extracted.get('_confidence', {})

    with transaction.atomic():
        if existing_course is None:
            new_course = Course(
                university=university,
                name=extracted['name'],
                program_code=extracted['program_code'],
                degree_level=extracted['degree_level'],
                tuition_fee=extracted['tuition_fee'],
                currency=extracted['currency'],
                tuition_academic_year=extracted['tuition_academic_year'],
                tuition_fee_period=extracted['tuition_fee_period'],
                duration=extracted['duration'],
                campus=extracted['campus'],
                intake=extracted['intake'],
                min_ielts_overall=extracted['min_ielts_overall'],
                min_ielts_listening=extracted['min_ielts_listening'],
                min_ielts_reading=extracted['min_ielts_reading'],
                min_ielts_writing=extracted['min_ielts_writing'],
                min_ielts_speaking=extracted['min_ielts_speaking'],
                min_gpa_cgpa=extracted['min_gpa_cgpa'],
                grading_scale=extracted['grading_scale'],
                academic_background_requirements=extracted['academic_background_requirements'],
                scholarship_details=extracted['scholarship_details'],
                official_source_url=extracted['official_source_url'],
                is_approved=False,
                is_active=False,
                is_demo=False,
                last_checked_at=timezone.now(),
            )
            new_course.full_clean()
            new_course.save()

            CourseSyncDraft.objects.create(
                university=university,
                sync_run=sync_run,
                target_course=new_course,
                draft_type=CourseSyncDraft.TYPE_NEW_PROGRAM,
                status=CourseSyncDraft.STATUS_PENDING,
                extraction_warnings='\n'.join(warnings),
                **{k: extracted[k] for k in FACTUAL_COMPARE_FIELDS},
            )
            return SourceCheckLog.OUTCOME_DRAFT_CREATED, new_course, 0, 0

        # Existing course found
        now = timezone.now()
        existing_course.last_checked_at = now
        existing_course.source_check_missing = False

        if not existing_course.is_approved:
            existing_course.save(update_fields=['last_checked_at', 'source_check_missing'])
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
                    setattr(pending_draft, f, extracted[f])
                pending_draft.sync_run = sync_run
                pending_draft.diff_summary = diff_text
                pending_draft.extraction_warnings = '\n'.join(warnings)
                pending_draft.save()
                return SourceCheckLog.OUTCOME_UPDATE_PROPOSED, existing_course, 0, len(diffs)
            CourseSyncDraft.objects.create(
                university=university,
                sync_run=sync_run,
                target_course=existing_course,
                draft_type=CourseSyncDraft.TYPE_NEW_PROGRAM,
                status=CourseSyncDraft.STATUS_PENDING,
                diff_summary=diff_text,
                extraction_warnings='\n'.join(warnings),
                **{k: extracted[k] for k in FACTUAL_COMPARE_FIELDS},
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
                    setattr(pending_draft, f, extracted[f])
                pending_draft.save()
            else:
                CourseSyncDraft.objects.create(
                    university=university,
                    sync_run=sync_run,
                    target_course=existing_course,
                    draft_type=CourseSyncDraft.TYPE_PROPOSED_UPDATE,
                    status=CourseSyncDraft.STATUS_PENDING,
                    diff_summary=diff_text,
                    extraction_warnings='\n'.join(warnings),
                    **{k: extracted[k] for k in FACTUAL_COMPARE_FIELDS},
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


def run_university_discovery_sync(
    university,
    trigger_type=SourceSyncRun.TRIGGER_MANUAL,
    started_by=None,
    fetcher=None,
    max_pages=None,
    request_delay=None,
    check_existing_approved=True,
):
    """
    Discover Bachelor's & Master's programs from an official university website/catalogue,
    check approved course URLs for updates using field/course/university/global policies,
    preserve locked fields & old verified info, and log complete check history.
    """
    sync_settings = SyncSettings.get_solo()
    if max_pages is None:
        max_pages = sync_settings.default_max_pages_per_run
    if request_delay is None:
        request_delay = sync_settings.request_delay_ms / 1000.0

    seed_base = _normalize_url(university.course_catalogue_url or university.official_website)
    if fetcher is None:
        def _scoped_fetcher(target_url):
            try:
                validate_public_https_url(
                    target_url,
                    allowed_domain_url=seed_base or target_url,
                    resolve_dns=False,
                )
            except ValidationError as exc:
                return FetchResult(url=target_url, status=0, error=f'SSRF blocked: {exc.messages[0]}')
            res = default_http_fetcher(target_url)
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
    if not university.course_catalogue_url and catalogue_url != _normalize_url(university.official_website):
        university.course_catalogue_url = catalogue_url
        university.save(update_fields=['course_catalogue_url'])

    visited = set()
    approved_queue = deque()
    program_queue = deque()
    area_queue = deque()

    if check_existing_approved:
        approved_urls = (
            Course.objects.filter(university=university, is_approved=True)
            .exclude(official_source_url='')
            .values_list('pk', 'official_source_url')
        )
        for course_pk, course_url in approved_urls:
            norm = _normalize_url(course_url)
            if norm and norm not in visited:
                approved_queue.append((norm, 'approved_course', course_pk))

    area_queue.append((catalogue_url, 'catalogue', None))

    saw_blocked = False
    while (approved_queue or program_queue or area_queue) and sync_run.pages_checked < max_pages:
        if approved_queue:
            url, kind, approved_course_pk = approved_queue.popleft()
        elif program_queue:
            url, kind, approved_course_pk = program_queue.popleft()
        else:
            url, kind, approved_course_pk = area_queue.popleft()

        if url in visited:
            continue
        visited.add(url)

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

        res = fetcher(url)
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

        extracted, skip_reason, warnings = extract_course_from_html(res.body, res.url or url)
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
            )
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
            parser = _SimplePageParser()
            parser.feed(res.body)
            parser.close()
            for link in parser.links:
                abs_url = _normalize_url(urljoin(res.url or url, link['href']))
                if not abs_url or abs_url in visited or not _same_domain(abs_url, catalogue_url):
                    continue
                link_kind = _classify_link_priority(abs_url, link)
                if link_kind == 'program':
                    program_queue.append((abs_url, 'program', None))
                elif link_kind == 'catalogue':
                    if '/study-areas/' in abs_url.lower():
                        area_queue.appendleft((abs_url, 'area', None))
                    else:
                        area_queue.append((abs_url, 'area', None))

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
    university.save(update_fields=['last_sync_at', 'last_sync_status'])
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
        for change in changes_queryset.select_for_update().select_related('course', 'university'):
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
        for entry in history_queryset.select_for_update().select_related('course', 'university'):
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
        for draft in drafts_queryset.select_for_update().select_related('target_course', 'university'):
            if draft.status != CourseSyncDraft.STATUS_PENDING:
                continue

            course = draft.target_course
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
                val = getattr(draft, field)
                if val is not None and val != '':
                    setattr(course, field, val)

            course.is_approved = True
            course.is_active = True
            course.is_demo = False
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
