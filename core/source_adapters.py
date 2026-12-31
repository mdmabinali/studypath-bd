from datetime import date
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.parse import urljoin, urlparse

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Country, CountryDiscoveryCoverage, Course, University


class BaseSourceAdapter:
    """Base interface for university/official-portal source adapters."""

    adapter_key = 'generic_official'
    label = 'Official Website HTML & JSON-LD Adapter'

    def parse_program_response(self, fetch_result):
        """Return (extracted_dict | None, skip_reason, warnings) from a FetchResult."""
        from .course_discovery import extract_course_from_html

        if (fetch_result.content_type or '').lower().startswith('application/json'):
            return self.parse_json_program(fetch_result.body, fetch_result.url)
        return extract_course_from_html(fetch_result.body, fetch_result.url)

    def parse_json_program(self, raw_json, source_url):
        """Optional structured JSON course adapter fallback."""
        from .course_discovery import classify_degree_level, _normalize_url

        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            return None, 'Invalid JSON course payload', []
        if not isinstance(payload, dict):
            return None, 'JSON payload is not a course object', []

        name = str(payload.get('name') or payload.get('title') or '').strip()
        degree_level, skip_reason = classify_degree_level(name, source_url=source_url)
        if not degree_level:
            return None, skip_reason, []

        def _dec(val, q='0.01'):
            if val in (None, ''):
                return None
            try:
                return Decimal(str(val).replace(',', '')).quantize(Decimal(q))
            except InvalidOperation:
                return None

        def _int_pte(val):
            if val in (None, ''):
                return None
            try:
                num = int(val)
                return num if 10 <= num <= 90 else None
            except (TypeError, ValueError):
                return None

        confidence = {
            'name': Decimal('0.95'),
            'degree_level': Decimal('0.95'),
            'official_source_url': Decimal('0.95'),
        }
        tuition_fee = _dec(payload.get('tuition_fee'))
        if tuition_fee is not None:
            confidence['tuition_fee'] = Decimal('0.95')

        min_ielts = _dec(payload.get('min_ielts_overall'), q='0.1')
        if min_ielts is not None:
            confidence['min_ielts_overall'] = Decimal('0.95')

        min_pte = _int_pte(payload.get('min_pte_overall'))
        if min_pte is not None:
            confidence['min_pte_overall'] = Decimal('0.95')

        return {
            'name': name[:255],
            'program_code': str(payload.get('program_code') or payload.get('code') or '')[:64],
            'degree_level': degree_level,
            'faculty_department': str(payload.get('faculty_department') or '')[:255],
            'study_mode': str(payload.get('study_mode') or '')[:100],
            'tuition_fee': tuition_fee,
            'currency': str(payload.get('currency') or '').strip().upper()[:10],
            'tuition_academic_year': str(payload.get('tuition_academic_year') or '')[:32],
            'tuition_fee_period': str(payload.get('tuition_fee_period') or '')[:40],
            'total_program_fee': _dec(payload.get('total_program_fee')),
            'additional_mandatory_fees': str(payload.get('additional_mandatory_fees') or ''),
            'duration': str(payload.get('duration') or '')[:100],
            'campus': str(payload.get('campus') or '')[:255],
            'intake': str(payload.get('intake') or '')[:120],
            'application_opening_date': str(payload.get('application_opening_date') or '')[:120],
            'application_deadline': str(payload.get('application_deadline') or '')[:120],
            'min_ielts_overall': min_ielts,
            'min_ielts_listening': _dec(payload.get('min_ielts_listening'), q='0.1'),
            'min_ielts_reading': _dec(payload.get('min_ielts_reading'), q='0.1'),
            'min_ielts_writing': _dec(payload.get('min_ielts_writing'), q='0.1'),
            'min_ielts_speaking': _dec(payload.get('min_ielts_speaking'), q='0.1'),
            'min_pte_overall': min_pte,
            'min_pte_band_notes': str(payload.get('min_pte_band_notes') or '')[:255],
            'moi_policy': str(payload.get('moi_policy') or Course.MOI_UNAVAILABLE),
            'moi_notes': str(payload.get('moi_notes') or ''),
            'min_ssc_gpa': _dec(payload.get('min_ssc_gpa')),
            'min_hsc_gpa': _dec(payload.get('min_hsc_gpa')),
            'min_bachelor_cgpa': _dec(payload.get('min_bachelor_cgpa')),
            'min_gpa_cgpa': _dec(payload.get('min_gpa_cgpa')),
            'grading_scale': str(payload.get('grading_scale') or '')[:60],
            'academic_background_requirements': str(payload.get('academic_background_requirements') or ''),
            'subject_prerequisites': str(payload.get('subject_prerequisites') or ''),
            'additional_requirements': str(payload.get('additional_requirements') or ''),
            'scholarship_details': str(payload.get('scholarship_details') or ''),
            'official_source_url': _normalize_url(payload.get('official_source_url') or source_url),
            '_confidence': confidence,
        }, '', []


class StructuredFeedAdapter(BaseSourceAdapter):
    adapter_key = 'structured_feed'
    label = 'Official JSON / Structured Course Feed Adapter'


class AustralianCricosAdapter(BaseSourceAdapter):
    adapter_key = 'au_cricos_style'
    label = 'Australian Official University / CRICOS Page Adapter'


class UkUcasAdapter(BaseSourceAdapter):
    adapter_key = 'uk_ucas_style'
    label = 'UK Official University / UCAS Page Adapter'


class CountryPortalAdapter(BaseSourceAdapter):
    adapter_key = 'country_portal'
    label = 'Official Government / Country Education Directory Adapter'


class SouthKoreaUniversityAdapter(BaseSourceAdapter):
    """Bilingual English/Korean adapter respecting Korean- vs English-taught tracks and semester KRW tuition."""

    adapter_key = 'kr_university'
    label = 'South Korea Official University & Study in Korea Adapter'

    def parse_program_response(self, fetch_result):
        extracted, skip_reason, warnings = super().parse_program_response(fetch_result)
        body = fetch_result.body or ''
        if extracted is None:
            return None, skip_reason, warnings

        # Preserve authentic Korean vs English medium distinction without guessing
        has_explicit_english_track = bool(
            re.search(
                r'\b(?:english[\s-]taught|100%\s*english|english\s+track|medium\s+of\s+instruction\s*:\s*english|taught\s+entirely\s+in\s+english|english\s*(?:and|&|/)\s*korean\s+tracks?)\b|영어트랙|영어강의\s*100%',
                body,
                re.I,
            )
        )
        has_korean_track = bool(re.search(r'TOPIK|한국어트랙|국문|한국어\s*강의', body, re.I))
        if has_explicit_english_track and not has_korean_track:
            extracted['teaching_language'] = 'English'
        elif has_korean_track and not has_explicit_english_track:
            extracted['teaching_language'] = 'Korean'
        elif has_korean_track and has_explicit_english_track:
            extracted['teaching_language'] = 'English and Korean'

        # Extract per-semester KRW tuition without assuming annual
        if extracted.get('tuition_fee') is None:
            m_krw = re.search(
                r'(?:tuition|등록금|수업료)[^\n]{0,60}?([1-9][0-9,]{5,8})\s*(?:KRW|원|₩)',
                body,
                re.I,
            )
            if m_krw:
                try:
                    amt = Decimal(m_krw.group(1).replace(',', '')).quantize(Decimal('0.01'))
                    if Decimal('500000') <= amt <= Decimal('40000000'):
                        extracted['semester_tuition_fee'] = amt
                        extracted['tuition_fee'] = amt
                        extracted['currency'] = 'KRW'
                        extracted['tuition_fee_period'] = 'per semester'
                except InvalidOperation:
                    pass

        m_topik = re.search(r'TOPIK\s*(?:Level|급)?\s*([1-6])', body, re.I)
        if m_topik:
            topik_note = f'TOPIK Level {m_topik.group(1)}'
            prev_add = extracted.get('additional_requirements') or ''
            if topik_note not in prev_add:
                extracted['additional_requirements'] = f'{prev_add}; {topik_note}'.strip('; ')

        if not extracted.get('intake') and re.search(r'spring|march|fall|september|봄학기|가을학기|3월|9월', body, re.I):
            intakes = []
            if re.search(r'spring|march|봄학기|3월', body, re.I):
                intakes.append('Spring (March)')
            if re.search(r'fall|autumn|september|가을학기|9월', body, re.I):
                intakes.append('Fall (September)')
            if intakes:
                extracted['intake'] = ' / '.join(intakes)

        return extracted, skip_reason, warnings


SOURCE_ADAPTERS = {
    BaseSourceAdapter.adapter_key: BaseSourceAdapter(),
    StructuredFeedAdapter.adapter_key: StructuredFeedAdapter(),
    AustralianCricosAdapter.adapter_key: AustralianCricosAdapter(),
    UkUcasAdapter.adapter_key: UkUcasAdapter(),
    CountryPortalAdapter.adapter_key: CountryPortalAdapter(),
    SouthKoreaUniversityAdapter.adapter_key: SouthKoreaUniversityAdapter(),
}


def get_source_adapter(adapter_key):
    return SOURCE_ADAPTERS.get((adapter_key or '').strip(), SOURCE_ADAPTERS['generic_official'])


def _same_official_domain(url_a, url_b):
    from .course_discovery import registrable_domain
    reg_a = registrable_domain(url_a)
    reg_b = registrable_domain(url_b)
    return bool(reg_a and reg_b and reg_a == reg_b)


def extract_university_metadata_from_html(html_text, base_url):
    """
    Extract verified logo_url and official admission/navigation URLs from an official
    university page, ensuring every URL stays within the university's official domain.
    """
    from .course_discovery import _SimplePageParser, _normalize_url

    parser = _SimplePageParser()
    parser.feed(html_text or '')
    parser.close()

    metadata = {}
    for link in parser.links:
        href = (link.get('href') or '').strip()
        abs_url = _normalize_url(urljoin(base_url, href))
        if not abs_url or not _same_official_domain(abs_url, base_url):
            continue
        low = abs_url.lower()
        txt = (link.get('text') or '').lower()

        if 'admission_website' not in metadata and (
            any(k in low for k in ('/admission', '/admissions', '/apply', '/study/apply'))
            or ('admission' in txt and 'how to' not in txt)
        ):
            metadata['admission_website'] = abs_url
        if 'international_page_url' not in metadata and (
            '/international' in low or 'international student' in txt
        ):
            metadata['international_page_url'] = abs_url
        if 'undergrad_catalogue_url' not in metadata and (
            'undergraduate' in low or 'undergraduate' in txt or 'bachelor' in low
        ) and any(k in low or k in txt for k in ('course', 'program', 'degree', 'study')):
            metadata['undergrad_catalogue_url'] = abs_url
        if 'postgrad_catalogue_url' not in metadata and (
            'postgraduate' in low or 'postgraduate' in txt or 'master' in low or 'graduate' in low
        ) and any(k in low or k in txt for k in ('course', 'program', 'degree', 'study')):
            metadata['postgrad_catalogue_url'] = abs_url
        if 'tuition_page_url' not in metadata and (
            any(k in low for k in ('/tuition', '/fees', 'fee-schedule'))
            or any(k in txt for k in ('tuition', 'fees and costs', 'international fees'))
        ):
            metadata['tuition_page_url'] = abs_url
        if 'scholarship_page_url' not in metadata and (
            '/scholarship' in low or 'scholarship' in txt
        ):
            metadata['scholarship_page_url'] = abs_url
        if 'english_page_url' not in metadata and (
            'english' in low or 'ielts' in txt or 'english language requirement' in txt
        ):
            metadata['english_page_url'] = abs_url
        if 'bangladesh_requirements_url' not in metadata and 'bangladesh' in (low + ' ' + txt):
            metadata['bangladesh_requirements_url'] = abs_url
        if 'academic_calendar_url' not in metadata and (
            'calendar' in low or 'important-dates' in low or 'academic calendar' in txt
        ):
            metadata['academic_calendar_url'] = abs_url
        if 'application_portal_url' not in metadata and (
            '/apply' in low or 'how-to-apply' in low or 'apply now' in txt
        ):
            metadata['application_portal_url'] = abs_url
        if 'admission_contact_email' not in metadata and href.lower().startswith('mailto:'):
            cand_mail = href[7:].split('?')[0].strip().lower()
            if '@' in cand_mail and any(k in cand_mail for k in ('admis', 'intl', 'international', 'enquir', 'info', 'study', 'global')):
                metadata['admission_contact_email'] = cand_mail[:254]

    if html_text:
        m_est = re.search(
            r'\b(?:established|founded)(?:\s+in)?\s+(1[0-9]{3}|20[0-2][0-9])\b',
            html_text,
            re.I,
        )
        if m_est:
            try:
                yr = int(m_est.group(1))
                if 1000 <= yr <= date.today().year:
                    metadata['established_year'] = yr
            except ValueError:
                pass

    # Safe same-domain logo detection from JSON-LD
    for raw_ld in parser.json_ld_blocks:
        try:
            data = json.loads(raw_ld)
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else data.get('@graph', [data]) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get('logo'):
                logo = item['logo']
                logo_str = logo.get('url') if isinstance(logo, dict) else str(logo)
                abs_logo = _normalize_url(urljoin(base_url, logo_str))
                if abs_logo and _same_official_domain(abs_logo, base_url):
                    metadata['logo_url'] = abs_logo
                    break

    # Safe logo detection from any official image/header/SVG or verified CDN link in page
    if 'logo_url' not in metadata and html_text:
        for img_match in re.finditer(
            r'<img\b([^>]{0,500})>',
            html_text,
            re.I,
        ):
            attrs = img_match.group(1)
            src_m = re.search(r'\b(?:src|data-src)=["\']([^"\']+)["\']', attrs, re.I)
            if not src_m:
                continue
            src = src_m.group(1).strip()
            if src.lower().startswith('data:'):
                continue
            alt_m = re.search(r'\balt=["\']([^"\']*)["\']', attrs, re.I)
            cls_m = re.search(r'\bclass=["\']([^"\']*)["\']', attrs, re.I)
            id_m = re.search(r'\bid=["\']([^"\']*)["\']', attrs, re.I)
            hint = f"{src} {(alt_m.group(1) if alt_m else '')} {(cls_m.group(1) if cls_m else '')} {(id_m.group(1) if id_m else '')}".lower()
            if any(k in hint for k in ('logo', 'crest', 'wordmark', 'brand-mark', 'navbar-brand', 'emblem', 'header-brand', 'site-logo')):
                abs_logo = _normalize_url(urljoin(base_url, src))
                if abs_logo and _same_official_domain(abs_logo, base_url):
                    metadata['logo_url'] = abs_logo
                    break

    if 'logo_url' not in metadata and html_text:
        for meta_pat in (
            r'<meta[^>]+property=["\']og:logo["\'][^>]+content=["\']([^"\']+)["\']',
            r'<link[^>]+rel=["\']apple-touch-icon(?:-precomposed)?["\'][^>]+href=["\']([^"\']+)["\']',
            r'<meta[^>]+name=["\']msapplication-TileImage["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            mm = re.search(meta_pat, html_text, re.I)
            if mm:
                cand_logo = _normalize_url(urljoin(base_url, mm.group(1).strip()))
                if cand_logo and _same_official_domain(cand_logo, base_url):
                    metadata['logo_url'] = cand_logo
                    break

    return metadata


def discover_universities_from_official_feed(country, feed_url, fetcher=None):
    """
    Discover or update universities for a target Country from an official government /
    education JSON directory feed without creating duplicate University rows.
    """
    from .course_discovery import default_http_fetcher, validate_public_https_url

    if fetcher is None:
        fetcher = default_http_fetcher

    try:
        safe_feed_url = validate_public_https_url(feed_url, resolve_dns=False)
    except ValidationError as exc:
        return {'created': 0, 'updated': 0, 'skipped': 0, 'error': exc.messages[0]}

    res = fetcher(safe_feed_url)
    if res.status != 200 or not res.body:
        return {'created': 0, 'updated': 0, 'skipped': 0, 'error': res.error or f'HTTP {res.status}'}

    try:
        payload = json.loads(res.body)
    except json.JSONDecodeError:
        return {'created': 0, 'updated': 0, 'skipped': 0, 'error': 'Official feed did not return valid JSON.'}

    records = payload if isinstance(payload, list) else payload.get('universities', [])
    created = 0
    updated = 0
    skipped = 0
    today = date.today()

    with transaction.atomic():
        for entry in records:
            if not isinstance(entry, dict):
                skipped += 1
                continue
            name = str(entry.get('name') or '').strip()
            website = str(entry.get('official_website') or '').strip()
            if not name:
                skipped += 1
                continue
            if website:
                try:
                    website = validate_public_https_url(website, resolve_dns=False)
                except ValidationError:
                    website = ''

            qs_rank = entry.get('qs_ranking')
            qs_year = entry.get('qs_ranking_year')
            try:
                qs_rank = int(qs_rank) if qs_rank not in (None, '') else None
            except (TypeError, ValueError):
                qs_rank = None
            try:
                qs_year = int(qs_year) if qs_year not in (None, '') else None
            except (TypeError, ValueError):
                qs_year = None

            uni, was_created = University.objects.get_or_create(
                country=country,
                name=name,
                defaults={
                    'campus_location': str(entry.get('campus_location') or entry.get('city') or '')[:255],
                    'city': str(entry.get('city') or '')[:120],
                    'state_province': str(entry.get('state_province') or '')[:120],
                    'logo_url': str(entry.get('logo_url') or '')[:500],
                    'official_website': website,
                    'admission_website': str(entry.get('admission_website') or '')[:500],
                    'course_catalogue_url': str(entry.get('course_catalogue_url') or ''),
                    'qs_ranking': qs_rank,
                    'qs_ranking_year': qs_year,
                    'qs_source_url': str(entry.get('qs_source_url') or '')[:500],
                    'last_verified_date': today if website else None,
                    'recognition_status': (
                        University.RECOGNITION_RECOGNIZED if website else University.RECOGNITION_INCOMPLETE
                    ),
                    'is_demo': False,
                    'is_active': True,
                },
            )
            if was_created:
                created += 1
                continue

            changed_fields = []
            updates = {
                'city': str(entry.get('city') or '')[:120],
                'state_province': str(entry.get('state_province') or '')[:120],
                'campus_location': str(entry.get('campus_location') or '')[:255],
                'official_website': website,
                'admission_website': str(entry.get('admission_website') or '')[:500],
                'course_catalogue_url': str(entry.get('course_catalogue_url') or ''),
                'logo_url': str(entry.get('logo_url') or '')[:500],
                'qs_source_url': str(entry.get('qs_source_url') or '')[:500],
            }
            for fname, val in updates.items():
                if val and getattr(uni, fname) != val:
                    setattr(uni, fname, val)
                    changed_fields.append(fname)
            if qs_rank is not None and uni.qs_ranking != qs_rank:
                uni.qs_ranking = qs_rank
                changed_fields.append('qs_ranking')
            if qs_year is not None and uni.qs_ranking_year != qs_year:
                uni.qs_ranking_year = qs_year
                changed_fields.append('qs_ranking_year')
            if changed_fields:
                uni.last_verified_date = today
                uni.is_demo = False
                uni.save()
                updated += 1
            else:
                skipped += 1

    authoritative_total = payload.get('authoritative_total') if isinstance(payload, dict) else len(records)
    source_name = payload.get('source_name', '') if isinstance(payload, dict) else ''
    reconcile_country_university_coverage(
        country=country,
        authoritative_institution_count=authoritative_total,
        authoritative_source_name=str(source_name)[:255],
        authoritative_source_url=safe_feed_url[:500],
    )

    return {'created': created, 'updated': updated, 'skipped': skipped, 'error': ''}


def reconcile_country_university_coverage(
    country,
    authoritative_institution_count=None,
    authoritative_source_name='',
    authoritative_source_url='',
):
    """
    Compute country-wise discovery completeness, ranked vs unranked counts,
    incomplete records, and unresolved retry queue statistics.
    """
    qs = University.objects.filter(country=country, is_active=True)
    unis = list(qs)
    discovered_count = len(unis)
    verified_domain_count = sum(1 for u in unis if u.official_domain or u.official_website)
    ranked_count = sum(1 for u in unis if u.qs_ranking is not None)
    unranked_count = discovered_count - ranked_count
    incomplete_count = sum(
        1 for u in unis if not u.official_website or not (u.campus_location or u.city)
    )
    unresolved_count = sum(
        1 for u in unis if u.last_sync_status in ('failed', 'blocked', 'partial')
    )

    from django.db.models import Q

    courses_qs = Course.objects.filter(university__country=country, is_active=True, is_approved=True)
    universities_with_courses = (
        qs.filter(courses__is_active=True, courses__is_approved=True).distinct().count()
    )
    universities_with_reqs = (
        qs.filter(
            courses__is_active=True,
            courses__is_approved=True,
        )
        .filter(
            Q(courses__min_ssc_gpa__isnull=False)
            | Q(courses__min_hsc_gpa__isnull=False)
            | Q(courses__min_bachelor_cgpa__isnull=False)
            | Q(courses__min_gpa_cgpa__isnull=False)
        )
        .distinct()
        .count()
    )
    universities_with_eng = (
        qs.filter(
            courses__is_active=True,
            courses__is_approved=True,
        )
        .filter(
            Q(courses__min_ielts_overall__isnull=False) | Q(courses__min_pte_overall__isnull=False)
        )
        .distinct()
        .count()
    )
    verified_unis = sum(
        1
        for u in unis
        if u.verification_status in (University.VERIF_DOMAIN_VERIFIED, University.VERIF_VERIFIED, University.VERIF_PARTIAL)
        or bool(u.official_domain)
    )
    undergrad_catalogues_count = sum(1 for u in unis if u.undergrad_catalogue_url)
    postgrad_catalogues_count = sum(1 for u in unis if u.postgrad_catalogue_url)
    verified_logos_count = sum(1 for u in unis if u.logo_url)
    qs_matched_count = sum(1 for u in unis if u.qs_ranking is not None)
    pending_verif = sum(1 for u in unis if not u.official_domain)
    failed_count = sum(1 for u in unis if u.last_sync_status in ('failed', 'blocked'))

    bachelors_unis_ids = set(
        courses_qs.filter(degree_level=Course.DEGREE_BACHELORS).values_list('university_id', flat=True).distinct()
    )
    masters_unis_ids = set(
        courses_qs.filter(degree_level=Course.DEGREE_MASTERS).values_list('university_id', flat=True).distinct()
    )
    both_levels_universities_count = len(bachelors_unis_ids & masters_unis_ids)

    courses_total = courses_qs.count()
    bachelors_courses_count = courses_qs.filter(degree_level=Course.DEGREE_BACHELORS).count()
    masters_courses_count = courses_qs.filter(degree_level=Course.DEGREE_MASTERS).count()
    courses_with_reqs = courses_qs.filter(
        Q(min_ssc_gpa__isnull=False)
        | Q(min_hsc_gpa__isnull=False)
        | Q(min_bachelor_cgpa__isnull=False)
        | Q(min_gpa_cgpa__isnull=False)
        | Q(min_ielts_overall__isnull=False)
        | Q(min_pte_overall__isnull=False)
    ).count()
    courses_with_ielts_count = courses_qs.filter(min_ielts_overall__isnull=False).count()
    courses_with_pte_count = courses_qs.filter(min_pte_overall__isnull=False).count()
    courses_with_moi_count = courses_qs.exclude(moi_policy__in=('', Course.MOI_UNAVAILABLE)).count()
    courses_with_schol = courses_qs.filter(
        ~Q(scholarship_details='') | Q(scholarships__is_active=True)
    ).distinct().count()
    courses_with_tuition = courses_qs.filter(tuition_fee__isnull=False).count()
    courses_with_intake_count = courses_qs.filter(~Q(intake='') | Q(intakes__isnull=False)).distinct().count()
    courses_with_sources_count = courses_qs.exclude(official_source_url='').count()

    defaults = {
        'discovered_university_count': discovered_count,
        'verified_universities_count': verified_unis,
        'verified_domain_count': verified_domain_count,
        'undergrad_catalogues_count': undergrad_catalogues_count,
        'postgrad_catalogues_count': postgrad_catalogues_count,
        'bachelors_universities_count': len(bachelors_unis_ids),
        'masters_universities_count': len(masters_unis_ids),
        'both_levels_universities_count': both_levels_universities_count,
        'universities_with_courses_count': universities_with_courses,
        'universities_with_requirements_count': universities_with_reqs,
        'universities_with_english_count': universities_with_eng,
        'verified_logos_count': verified_logos_count,
        'qs_matched_count': qs_matched_count,
        'bachelors_courses_count': bachelors_courses_count,
        'masters_courses_count': masters_courses_count,
        'courses_total_count': courses_total,
        'courses_with_requirements_count': courses_with_reqs,
        'courses_with_ielts_count': courses_with_ielts_count,
        'courses_with_pte_count': courses_with_pte_count,
        'courses_with_moi_count': courses_with_moi_count,
        'courses_with_scholarships_count': courses_with_schol,
        'courses_with_tuition_count': courses_with_tuition,
        'courses_with_intake_count': courses_with_intake_count,
        'courses_with_sources_count': courses_with_sources_count,
        'ranked_university_count': ranked_count,
        'unranked_university_count': unranked_count,
        'incomplete_record_count': incomplete_count,
        'unresolved_retry_queue_count': unresolved_count,
        'pending_verification_count': pending_verif,
        'failed_collection_count': failed_count,
        'last_reconciled_at': timezone.now(),
    }
    if authoritative_institution_count is not None:
        defaults['authoritative_institution_count'] = int(authoritative_institution_count)
    if authoritative_source_name:
        defaults['authoritative_source_name'] = authoritative_source_name
    if authoritative_source_url:
        defaults['authoritative_source_url'] = authoritative_source_url

    coverage, _ = CountryDiscoveryCoverage.objects.update_or_create(
        country=country,
        defaults=defaults,
    )
    return coverage


def generate_full_database_quality_audit():
    """
    Generate a read-only 6-country database quality coverage audit across all destinations,
    distinguishing missing information from not-applicable fields and quarantined/outdated records.
    """
    from datetime import timedelta
    from django.db.models import Count, Q
    from .models import AcademicRequirement, Campus, CourseSyncDraft, Scholarship

    stale_cutoff = timezone.now().date() - timedelta(days=180)
    report = []
    for c in Country.objects.filter(is_active=True).order_by('display_order', 'name'):
        cov = CountryDiscoveryCoverage.objects.filter(country=c).first()
        unis = University.objects.filter(country=c)
        active_unis = unis.filter(is_active=True)
        recognized = active_unis.filter(recognition_status=University.RECOGNITION_RECOGNIZED).count()
        verified_domains = active_unis.exclude(official_domain='').count()
        unis_without_courses = (
            active_unis.annotate(
                ac=Count(
                    'courses',
                    filter=Q(courses__is_active=True, courses__is_approved=True, courses__is_duplicate_merged=False),
                )
            )
            .filter(ac=0)
            .count()
        )
        missing_logos = active_unis.filter(logo_url='').exclude(logo_status=University.LOGO_VERIFIED_LOCAL).count()
        missing_campus_uni_ids = set(
            active_unis.filter(campus_location='', city='', state_province='')
            .exclude(campuses__isnull=False)
            .values_list('id', flat=True)
        )

        courses = Course.objects.filter(
            university__country=c, is_active=True, is_approved=True, is_duplicate_merged=False
        )
        b_cnt = courses.filter(degree_level=Course.DEGREE_BACHELORS).count()
        m_cnt = courses.filter(degree_level=Course.DEGREE_MASTERS).count()
        total_c = courses.count()

        missing_tuition = courses.filter(
            tuition_fee__isnull=True,
            total_program_fee__isnull=True,
            semester_tuition_fee__isnull=True,
        ).count()
        missing_eng = courses.filter(min_ielts_overall__isnull=True, min_pte_overall__isnull=True).count()
        with_acad_ids = set(
            AcademicRequirement.objects.filter(
                course__university__country=c, course__is_active=True, course__is_approved=True
            ).values_list('course_id', flat=True)
        )
        missing_academic = courses.exclude(
            Q(id__in=with_acad_ids)
            | ~Q(academic_background_requirements='')
            | Q(min_hsc_gpa__isnull=False)
            | Q(min_bachelor_cgpa__isnull=False)
            | Q(min_gpa_cgpa__isnull=False)
        ).count()
        bd_rule_course_ids = set(
            AcademicRequirement.objects.filter(
                course__university__country=c,
                course__is_active=True,
                course__is_approved=True,
                course__is_duplicate_merged=False,
                applicant_country__iexact='Bangladesh',
            ).values_list('course_id', flat=True)
        )
        bd_direct_ids = set(
            courses.filter(
                Q(min_ssc_gpa__isnull=False)
                | Q(min_hsc_gpa__isnull=False)
                | Q(min_bachelor_cgpa__isnull=False)
            ).values_list('id', flat=True)
        )
        explicit_bd_ids = bd_rule_course_ids | bd_direct_ids
        equiv_rule_ids = set(
            AcademicRequirement.objects.filter(
                course__university__country=c,
                course__is_active=True,
                course__is_approved=True,
                course__is_duplicate_merged=False,
            )
            .filter(~Q(equivalent_grade='') | (Q(minimum_gpa__isnull=False) & Q(maximum_gpa_scale__isnull=False)))
            .values_list('course_id', flat=True)
        ) | set(courses.exclude(grading_scale='').values_list('id', flat=True))
        equiv_only_ids = equiv_rule_ids - explicit_bd_ids
        generic_acad_ids = (
            with_acad_ids
            | set(
                courses.filter(~Q(academic_background_requirements='') | Q(min_gpa_cgpa__isnull=False)).values_list('id', flat=True)
            )
        ) - explicit_bd_ids - equiv_only_ids

        bd_covered_cnt = len(explicit_bd_ids)
        official_equivalency_cnt = len(equiv_only_ids)
        generic_academic_cnt = len(generic_acad_ids)
        missing_bd = max(0, total_c - bd_covered_cnt)
        missing_intakes = courses.filter(intake='').count()
        missing_campus_courses = courses.filter(campus='', university_id__in=missing_campus_uni_ids).count()
        missing_sources = courses.filter(official_source_url='').count()

        active_schol_uni_ids = set(
            Scholarship.objects.filter(university__country=c, is_active=True).values_list('university_id', flat=True)
        )
        missing_scholarships_unis = active_unis.exclude(id__in=active_schol_uni_ids).exclude(
            scholarship_page_url__startswith='http'
        ).count()

        duplicates_merged = Course.objects.filter(university__country=c, is_duplicate_merged=True).count()
        outdated = courses.filter(
            Q(verification_date__isnull=True)
            | Q(verification_date__lt=stale_cutoff)
            | Q(verification_status=Course.VERIF_OUTDATED)
        ).count()
        pending_drafts_only = CourseSyncDraft.objects.filter(
            university__country=c, status=CourseSyncDraft.STATUS_PENDING
        ).count()
        unapproved_courses = Course.objects.filter(
            university__country=c, is_active=True, is_approved=False
        ).count()
        pending_verif = pending_drafts_only + unapproved_courses
        verified_logos_cnt = active_unis.filter(
            Q(logo_status=University.LOGO_VERIFIED_LOCAL) | ~Q(logo_url='')
        ).count()
        qs_ranked_cnt = active_unis.filter(qs_ranking__isnull=False).count()
        restricted_unis_cnt = active_unis.filter(
            Q(last_sync_status='blocked') | Q(verification_status=University.VERIF_RESTRICTED)
        ).count()
        failed_unis_cnt = active_unis.filter(last_sync_status='failed').count()

        filled_slots = (
            max(0, total_c - missing_tuition)
            + max(0, total_c - missing_eng)
            + max(0, total_c - missing_academic)
            + max(0, total_c - missing_sources)
        )
        completion_pct = round((filled_slots / (total_c * 4)) * 100.0, 1) if total_c else 0.0

        report.append({
            'country': c.name,
            'country_id': c.pk,
            'auto_sync_enabled': c.auto_sync_enabled,
            'authoritative_scope': cov.authoritative_institution_count if cov else None,
            'total_recognized': recognized,
            'verified_domains': verified_domains,
            'active_universities': active_unis.count(),
            'universities_without_courses': unis_without_courses,
            'bachelors_courses': b_cnt,
            'masters_courses': m_cnt,
            'total_active_courses': total_c,
            'verified_logos': verified_logos_cnt,
            'missing_logos': missing_logos,
            'qs_ranked': qs_ranked_cnt,
            'missing_tuition': missing_tuition,
            'missing_scholarships_unis': missing_scholarships_unis,
            'missing_english': missing_eng,
            'missing_academic': missing_academic,
            'bd_rules_covered': bd_covered_cnt,
            'explicit_bd_specific': bd_covered_cnt,
            'official_equivalency_rules': official_equivalency_cnt,
            'generic_academic_requirements': generic_academic_cnt,
            'missing_bangladesh_requirements': missing_bd,
            'missing_intakes': missing_intakes,
            'missing_campus_courses': missing_campus_courses,
            'missing_source_urls': missing_sources,
            'duplicate_records_merged': duplicates_merged,
            'outdated_records': outdated,
            'restricted_websites': restricted_unis_cnt,
            'failed_websites': failed_unis_cnt,
            'pending_drafts_only': pending_drafts_only,
            'unapproved_courses': unapproved_courses,
            'pending_verification_records': pending_verif,
            'last_reconciled_at': cov.last_reconciled_at if cov else None,
            'completion_percent': completion_pct,
        })
    return report
